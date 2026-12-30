"""llama.cpp (llama-server) クライアント。

httpx の非同期クライアントで通信する(FastAPI のイベントループを塞がないため)。
構造化出力は json_schema response_format(news-picker の llm.py と同方式)。
"""

from __future__ import annotations

import contextlib
import itertools
import json
import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any, AsyncIterator

import httpx

import managed_process

log = logging.getLogger(__name__)

DEFAULT_BASE_URL = "http://127.0.0.1:8080"
DEFAULT_CTX_SIZE = 16384


def resolve_base_url(settings: dict[str, str]) -> str:
    """llama-server の接続先。設定(llm_base_url)が空なら既定の URL。"""
    return settings.get("llm_base_url") or DEFAULT_BASE_URL


def resolve_ctx_size(settings: dict[str, str]) -> int:
    """設定のコンテキスト長(llm_ctx_size)。空・数字でない値は既定に落とす。"""
    try:
        return int(settings.get("llm_ctx_size") or DEFAULT_CTX_SIZE)
    except ValueError:
        return DEFAULT_CTX_SIZE

# 思考モード(reasoning)は常に無効化する。処理時間を抑えるため全呼び出しに付与。
# enable_thinking は Qwen3 等の chat template が参照するキー。参照しない
# テンプレートでは単に無視されるだけなので付けても害はない。
# reasoning_effort は、思考を切れず強さだけ選べるテンプレート向け(Muse Glimmer 1.5 は
# 既定が xhigh で、短い依頼でも思考だけで max_tokens を使い切る)。値は "low" にする
# (同テンプレートは low / medium / high / xhigh 以外を 500 で断るので "minimal" は使えない)。
NO_THINK_TEMPLATE_KWARGS = {"enable_thinking": False, "reasoning_effort": "low"}

# 思考を切れないモデル(Muse Glimmer 1.5 など)は、reasoning_effort が low でも答えの前に数百トークンの思考を出し、
# それも max_tokens に数えられる。上限の短い呼び出し(経過・場所の推測 256、提案 512 など)は思考だけで上限に達し、
# 答えが空のまま失敗していた(2026-12-20。制作ベンチで Muse の推測が 43 回中 31 回上限到達、Gemma は 0 回)。
# 思考が返ってきたサーバーを覚え、以後そのサーバーへの呼び出しは上限に思考のぶんを足す。思考しないモデルの上限は変えない
# (上限を長さの歯止めに使っている呼び出しがあるため)。実測の思考は 1 回 100〜700 トークン。
REASONING_HEADROOM = 1024
_reasoning_models: dict[str, str | None] = {}  # base_url → 思考を返したモデル名


def effective_max_tokens(base_url: str, max_tokens: int) -> int:
    return max_tokens + (REASONING_HEADROOM if base_url in _reasoning_models else 0)


def _note_reasoning(base_url: str, model: str | None, reasoned: bool) -> None:
    """応答に思考があったかを覚える。同じモデルの思考なしの応答では消さない(短い依頼では思考が出ないことがある)。
    モデルが替わって思考が無ければ消す。"""
    if reasoned:
        _reasoning_models[base_url] = model
    elif base_url in _reasoning_models and _reasoning_models[base_url] != model:
        del _reasoning_models[base_url]


# プロンプトデバッグログ(直近 N 件。docs/design/system-prompts.md)
PROMPT_LOG: deque[dict[str, Any]] = deque(maxlen=30)
_log_ids = itertools.count(1)


def _log_prompt(
    label: str, messages: list[dict[str, Any]], temperature: float, max_tokens: int
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "id": next(_log_ids),
        "time": datetime.now(timezone.utc).isoformat(),
        "label": label,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "response": None,
        "finish_reason": None,
        "usage": None,
        "error": None,
    }
    PROMPT_LOG.appendleft(entry)
    return entry


async def health(base_url: str, timeout: float = 2.0) -> bool:
    return await managed_process.http_ok(f"{base_url}/health", timeout)


def sse(data: dict[str, Any]) -> str:
    """SSE の 1 イベント(data: 行 + 空行)。各モジュールの _sse はこれの別名。"""
    return f"data: {json.dumps(data, ensure_ascii=False)}\n\n"


def _extract_stats(chunk: dict[str, Any], choice: dict[str, Any]) -> dict[str, Any]:
    """ストリーム最終チャンクから生成統計を取り出す(lm-chat と同じ読み方)。

    timings は llama.cpp の拡張フィールド。無いサーバーでは usage で代替し、
    速度が取れない場合は None のままにする(UI 側で省略される)。
    """
    usage = chunk.get("usage") or {}
    timings = chunk.get("timings") or {}
    tokens = timings.get("predicted_n") or usage.get("completion_tokens")
    elapsed_ms = timings.get("predicted_ms")
    per_sec = timings.get("predicted_per_second")
    if per_sec is None and tokens and elapsed_ms:
        per_sec = tokens / (elapsed_ms / 1000.0)
    return {
        "tokens": tokens,
        "prompt_tokens": timings.get("prompt_n") or usage.get("prompt_tokens"),
        "tokens_per_sec": per_sec,
        "elapsed_sec": (elapsed_ms / 1000.0) if elapsed_ms is not None else None,
        "finish_reason": choice.get("finish_reason"),
        # llama-server 起動時の --alias(GGUF の stem)。返事にどのモデルで書いたかを残す。
        # 外部で起動したサーバーはモデルのパスを返すので、名前だけにして保存する
        "model": _model_label(chunk.get("model")),
    }


def _model_label(model: str | None) -> str | None:
    """`D:/models/foo.gguf` のようなパスを `foo` にする。すでに名前ならそのまま"""
    if not model:
        return model
    base = model.replace("\\", "/").rsplit("/", 1)[-1]
    return base[:-5] if base.lower().endswith(".gguf") else base


async def count_tokens(text: str, *, base_url: str, timeout: float = 10.0) -> int | None:
    """llama-server の /tokenize でトークン数を数える(lm-chat と同方式)。
    サーバーが応答しないときは None(呼び出し側で概算に落とす)。"""
    try:
        # サーバーが居ないときに 2 秒待たない(画面のコンテキスト量表示が入力のたびに呼ぶ)
        async with managed_process.http_client(timeout=httpx.Timeout(timeout, connect=0.5)) as client:
            res = await client.post(f"{base_url}/tokenize", json={"content": text})
            res.raise_for_status()
            return len(res.json().get("tokens", []))
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return None


async def server_ctx(base_url: str, timeout: float = 2.0) -> int | None:
    """llama-server が実際に確保しているコンテキスト長(/props)。取れなければ None(呼び出し側で設定値に落とす)。

    設定の既定(16384)と起動中のサーバー(8192 など)がずれると、使用量の表示も溢れの判定も外れる。
    """
    try:
        async with managed_process.http_client(timeout=httpx.Timeout(timeout, connect=0.5)) as client:
            res = await client.get(f"{base_url}/props")
            res.raise_for_status()
            props = res.json()
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return None
    n_ctx = (props.get("default_generation_settings") or {}).get("n_ctx") or props.get("n_ctx")
    return n_ctx if isinstance(n_ctx, int) and n_ctx > 0 else None


async def chat(
    messages: list[dict[str, Any]],
    *,
    base_url: str,
    max_tokens: int = 2048,
    temperature: float = 0.8,
    timeout: float = 600.0,
    response_json_schema: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    label: str = "chat",
    _retried: bool = False,
) -> dict[str, Any]:
    """非ストリームの chat completion。{"content", "usage"} を返す。

    llama.cpp b98xx 系は生成出力がチャットテンプレートの期待形式に
    パースできないと 500 を返すことがある(確率的)。リトライでは
    temperature を 0.2 に倒し、出力上限を広げて引き直す(news-picker の知見)。
    """
    had_headroom = base_url in _reasoning_models
    limit = effective_max_tokens(base_url, max_tokens)
    payload: dict[str, Any] = {
        "messages": messages,
        "max_tokens": limit,
        "temperature": temperature,
        "chat_template_kwargs": NO_THINK_TEMPLATE_KWARGS,
    }
    if response_json_schema is not None:
        payload["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "result", "schema": response_json_schema},
        }
    if tools is not None:
        payload["tools"] = tools

    entry = _log_prompt(label, messages, temperature, limit)
    retries = 2
    try:
        async with managed_process.http_client(timeout=timeout) as client:
            for attempt in range(retries + 1):
                attempt_payload = payload
                if attempt > 0:
                    attempt_payload = {
                        **payload,
                        "temperature": 0.2,
                        "max_tokens": max(limit, 4096),
                    }
                res = await client.post(f"{base_url}/v1/chat/completions", json=attempt_payload)
                if res.status_code == 500 and attempt < retries:
                    body = res.text[:200]
                    if "does not match the expected" in body:
                        log.info("llama-server parse error, retrying (%d): %s", attempt + 1, body)
                        continue
                if res.status_code != 200:
                    raise RuntimeError(f"llama-server {res.status_code}: {res.text[:500]}")
                data = res.json()
                break
    except Exception as e:
        entry["error"] = str(e)
        raise

    try:
        choice = data["choices"][0]
        message = choice["message"]
    except (KeyError, IndexError, TypeError) as e:
        entry["error"] = f"応答形式が不正: {str(data)[:200]}"
        raise RuntimeError(entry["error"]) from e
    content = message.get("content") or ""
    tool_calls = message.get("tool_calls")
    entry["response"] = (
        content[:3000] if content else json.dumps(tool_calls, ensure_ascii=False)[:3000] if tool_calls else ""
    )
    entry["finish_reason"] = choice.get("finish_reason")
    entry["usage"] = data.get("usage", {})
    _note_reasoning(base_url, _model_label(data.get("model")), bool(message.get("reasoning_content")))
    if choice.get("finish_reason") == "length" and message.get("reasoning_content") and not had_headroom and not _retried:
        # このサーバーが思考すると初めて分かった呼び出し。思考のぶんを足して 1 回だけ引き直す
        return await chat(messages, base_url=base_url, max_tokens=max_tokens, temperature=temperature, timeout=timeout,
                          response_json_schema=response_json_schema, tools=tools, label=label, _retried=True)
    return {
        "content": content,
        "tool_calls": tool_calls,
        "message": message,  # tool ループで履歴に積み直す用
        "finish_reason": choice.get("finish_reason"),
        "usage": data.get("usage", {}),
    }


async def _stream_chunks(
    base_url: str, payload: dict[str, Any], timeout: float
) -> AsyncIterator[tuple[dict[str, Any], dict[str, Any] | None]]:
    """llama-server の SSE を 1 チャンクずつ (obj, choices[0] または None) で返す。[DONE] で終わる。

    呼び出し側は contextlib.aclosing で包む(途中で止めたとき接続をすぐ閉じ、サーバーの生成も止めるため)。"""
    async with managed_process.http_client(timeout=timeout) as client:
        async with client.stream("POST", f"{base_url}/v1/chat/completions", json=payload) as res:
            if res.status_code != 200:
                body = (await res.aread()).decode("utf-8", errors="replace")
                raise RuntimeError(f"llama-server {res.status_code}: {body[:500]}")
            buffer = ""
            async for chunk in res.aiter_text():
                buffer += chunk
                while "\n\n" in buffer:
                    part, buffer = buffer.split("\n\n", 1)
                    line = part.strip()
                    if not line.startswith("data: "):
                        continue
                    data = line[len("data: "):]
                    if data == "[DONE]":
                        return
                    obj = json.loads(data)
                    # ストリーム開始後のエラーは HTTP 200 のまま error オブジェクトで
                    # 届く(ctx 溢れ等)。捨てると途切れた出力が成功扱いになる
                    if obj.get("error"):
                        raise RuntimeError(
                            f"llama-server ストリームエラー: {json.dumps(obj['error'], ensure_ascii=False)[:300]}"
                        )
                    choices = obj.get("choices") or []
                    yield obj, (choices[0] if choices else None)


def _merge_stream_stats(stats: dict[str, Any], obj: dict[str, Any], choice: dict[str, Any] | None) -> None:
    """ストリームの 1 チャンクから生成統計を stats へ取り込む。

    統計は timings / usage を含むチャンクから取る(timings は llama.cpp の拡張。usage は OAI 互換)。
    finish_reason は統計より前のチャンクに乗ることがあり、統計のチャンクは choices が空のことも
    あるので、上書きで消さない"""
    choice = choice or {}
    if choice.get("finish_reason"):
        stats["finish_reason"] = choice["finish_reason"]
    if obj.get("timings") or obj.get("usage"):
        finish = stats.get("finish_reason")
        stats.update(_extract_stats(obj, choice))
        if stats.get("finish_reason") is None:
            stats["finish_reason"] = finish


class _ReasoningSeen:
    """ストリームの中に思考(delta.reasoning_content)があったかを拾う"""

    def __init__(self) -> None:
        self.reasoned = False
        self.model: str | None = None

    def watch(self, obj: dict[str, Any], choice: dict[str, Any] | None) -> None:
        if obj.get("model"):
            self.model = _model_label(obj["model"])
        if ((choice or {}).get("delta") or {}).get("reasoning_content"):
            self.reasoned = True

    def record(self, base_url: str) -> None:
        _note_reasoning(base_url, self.model, self.reasoned)


def _log_stats(entry: dict[str, Any], stats: dict[str, Any]) -> None:
    """ストリームの統計をプロンプトの記録へ写す。"""
    if stats:
        entry["usage"] = {"prompt_tokens": stats.get("prompt_tokens"), "completion_tokens": stats.get("tokens")}
        entry["finish_reason"] = stats.get("finish_reason")


async def chat_stream(
    messages: list[dict[str, Any]],
    *,
    base_url: str,
    max_tokens: int = 4096,
    temperature: float = 0.9,
    timeout: float = 600.0,
    label: str = "stream",
    stats_out: dict[str, Any] | None = None,
):
    """ストリーミング chat completion。content の delta 文字列を逐次 yield する。

    stats_out に dict を渡すと、最終チャンクの生成統計(_extract_stats の形)を
    そこへ書き込む(async generator は return で値を返せないため受け口方式)。"""
    limit = effective_max_tokens(base_url, max_tokens)
    payload: dict[str, Any] = {
        "messages": messages,
        "max_tokens": limit,
        "temperature": temperature,
        "stream": True,
        "chat_template_kwargs": NO_THINK_TEMPLATE_KWARGS,
    }
    entry = _log_prompt(label, messages, temperature, limit)
    collected: list[str] = []
    stats = stats_out if stats_out is not None else {}
    seen = _ReasoningSeen()
    try:
        async with contextlib.aclosing(_stream_chunks(base_url, payload, timeout)) as chunks:
            async for obj, choice in chunks:
                _merge_stream_stats(stats, obj, choice)
                seen.watch(obj, choice)
                delta = ((choice or {}).get("delta") or {}).get("content")
                if delta:
                    collected.append(delta)
                    yield delta
        seen.record(base_url)
    except Exception as e:
        entry["error"] = str(e)
        raise
    finally:
        entry["response"] = "".join(collected)[:3000]
        _log_stats(entry, stats)


async def chat_stream_tools(
    messages: list[dict[str, Any]],
    *,
    base_url: str,
    max_tokens: int = 2048,
    temperature: float = 0.8,
    timeout: float = 600.0,
    tools: list[dict[str, Any]] | None = None,
    label: str = "stream",
    emit_tool_progress: bool = False,
):
    """tools 対応のストリーミング chat completion(news-picker の方式を移植)。

    yield するイベント:
      ("content", str) — 本文のデルタ
      ("tool_progress", dict) — opt-in時、組み立て中のツール引数(表示専用)
      ("done", dict)   — 最後に1回。chat() と同じ形の集約結果
    tool_calls はデルタを index ごとに組み立てて done に含める。
    """
    limit = effective_max_tokens(base_url, max_tokens)
    payload: dict[str, Any] = {
        "messages": messages,
        "max_tokens": limit,
        "temperature": temperature,
        "stream": True,
        "chat_template_kwargs": NO_THINK_TEMPLATE_KWARGS,
    }
    if tools is not None:
        payload["tools"] = tools

    entry = _log_prompt(label, messages, temperature, limit)
    content_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    stats: dict[str, Any] = {}
    seen = _ReasoningSeen()
    try:
        async with contextlib.aclosing(_stream_chunks(base_url, payload, timeout)) as chunks:
            async for obj, choice in chunks:
                _merge_stream_stats(stats, obj, choice)
                seen.watch(obj, choice)
                if choice is None:
                    continue
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    content_parts.append(delta["content"])
                    yield ("content", delta["content"])
                for tc in delta.get("tool_calls") or []:
                    index = tc.get("index", 0)
                    slot = tool_calls.setdefault(
                        index,
                        {"id": None, "type": "function", "function": {"name": "", "arguments": ""}},
                    )
                    if tc.get("id"):
                        slot["id"] = tc["id"]
                    function = tc.get("function") or {}
                    if function.get("name"):
                        slot["function"]["name"] += function["name"]
                    if function.get("arguments"):
                        slot["function"]["arguments"] += function["arguments"]
                    if emit_tool_progress:
                        yield ("tool_progress", {"index": index, "function": dict(slot["function"])})
        seen.record(base_url)
    except Exception as e:
        entry["error"] = str(e)
        raise

    calls = [tool_calls[i] for i in sorted(tool_calls)] or None
    content = "".join(content_parts)
    message: dict[str, Any] = {"role": "assistant", "content": content or None}
    if calls:
        message["tool_calls"] = calls
    entry["response"] = (
        content[:3000] if content else json.dumps(calls, ensure_ascii=False)[:3000] if calls else ""
    )
    _log_stats(entry, stats)
    yield (
        "done",
        {
            "content": content,
            "tool_calls": calls,
            "message": message,  # tool ループで履歴に積み直す用
            "stats": stats,  # トークン数 / 速度 / 所要時間 / finish_reason
        },
    )


async def chat_json(
    messages: list[dict[str, Any]],
    *,
    base_url: str,
    schema: dict[str, Any],
    max_tokens: int = 2048,
    temperature: float = 0.8,
    label: str = "json",
) -> dict[str, Any]:
    """構造化出力を要求し、パース済み dict を返す。"""
    result = await chat(
        messages,
        base_url=base_url,
        max_tokens=max_tokens,
        temperature=temperature,
        response_json_schema=schema,
        label=label,
    )
    if result["finish_reason"] == "length":
        raise RuntimeError(
            f"構造化出力が max_tokens({max_tokens}) で打ち切られました。"
            f" 末尾: …{result['content'][-200:]}"
        )
    try:
        return json.loads(result["content"])
    except json.JSONDecodeError as e:
        raise RuntimeError(
            f"構造化出力の JSON パースに失敗(finish={result['finish_reason']}):"
            f" {result['content'][:300]}"
        ) from e
