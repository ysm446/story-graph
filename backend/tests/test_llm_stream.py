"""llm のストリーム読み取り(chat_stream / chat_stream_tools が共有する _stream_chunks)"""
import asyncio
import json

import httpx
import pytest

import llm


def _serve(monkeypatch, chunks: list[dict]) -> None:
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body.encode("utf-8")))
    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))


def test_chat_stream_yields_deltas_and_stats(monkeypatch):
    _serve(monkeypatch, [
        {"choices": [{"delta": {"content": "こん"}}]},
        {"choices": [{"delta": None}]},  # delta が null のチャンクで落ちない
        {"choices": [{"delta": {"content": "にちは"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"completion_tokens": 3, "prompt_tokens": 9}},
    ])
    stats: dict = {}

    async def run() -> list[str]:
        return [d async for d in llm.chat_stream([{"role": "user", "content": "hi"}], base_url="http://x", stats_out=stats)]

    assert "".join(asyncio.run(run())) == "こんにちは"
    assert stats["tokens"] == 3
    assert stats["finish_reason"] == "stop"
    # プロンプトの記録にも残る(ツール付きのストリームと同じ)
    entry = llm.PROMPT_LOG[0]
    assert entry["finish_reason"] == "stop"
    assert entry["usage"] == {"prompt_tokens": 9, "completion_tokens": 3}


def test_chat_stream_tools_assembles_tool_call_fragments(monkeypatch):
    _serve(monkeypatch, [
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "c1", "function": {"name": "get_", "arguments": '{"q"'}}]}}]},
        {"choices": [{"delta": {"tool_calls": [{"index": 0, "function": {"name": "beats", "arguments": ': "x"}'}}]}}]},
        {"choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
    ])

    async def run() -> dict:
        async for kind, value in llm.chat_stream_tools([{"role": "user", "content": "hi"}], base_url="http://x"):
            if kind == "done":
                return value
        raise AssertionError("done が来ない")

    done = asyncio.run(run())
    assert done["tool_calls"] == [
        {"id": "c1", "type": "function", "function": {"name": "get_beats", "arguments": '{"q": "x"}'}}
    ]
    assert done["message"]["tool_calls"] == done["tool_calls"]


def test_stream_error_object_raises(monkeypatch):
    _serve(monkeypatch, [{"error": {"message": "context overflow"}}])

    async def run() -> None:
        async for _ in llm.chat_stream([{"role": "user", "content": "hi"}], base_url="http://x"):
            pass

    with pytest.raises(RuntimeError, match="ストリームエラー"):
        asyncio.run(run())


def _serve_json(monkeypatch, responses: list[dict]) -> list[dict]:
    """非ストリームの応答を順に返す。送られた payload を記録して返す"""
    sent: list[dict] = []
    queue = list(responses)

    def handle(request):
        sent.append(json.loads(request.content))
        return httpx.Response(200, json=queue.pop(0))

    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handle), **kw))
    return sent


def _reply(content, finish="stop", reasoning=None, model="muse"):
    message = {"content": content, **({"reasoning_content": reasoning} if reasoning else {})}
    return {"model": model, "choices": [{"message": message, "finish_reason": finish}], "usage": {}}


def test_reasoning_server_gets_headroom_and_one_retry(monkeypatch):
    """思考で上限に達したら 1 回だけ思考のぶんを足して引き直し、以後そのサーバーには最初から足す。"""
    monkeypatch.setattr(llm, "_reasoning_models", {})
    sent = _serve_json(monkeypatch, [
        _reply("", finish="length", reasoning="考え中…"),
        _reply("森"),
        _reply("川"),
        _reply("丘", model="gemma"),
        _reply("谷", model="gemma"),
    ])

    async def ask():
        return (await llm.chat([{"role": "user", "content": "場所は?"}], base_url="http://x", max_tokens=256))["content"]

    assert asyncio.run(ask()) == "森"
    assert [p["max_tokens"] for p in sent] == [256, 256 + llm.REASONING_HEADROOM]
    assert asyncio.run(ask()) == "川"
    assert sent[2]["max_tokens"] == 256 + llm.REASONING_HEADROOM  # 同じモデルは、思考なしの応答でも足したまま
    assert asyncio.run(ask()) == "丘"  # モデルが替わって思考が無ければ、次から足さない
    assert asyncio.run(ask()) == "谷"
    assert sent[4]["max_tokens"] == 256


def test_non_reasoning_server_keeps_its_limit(monkeypatch):
    monkeypatch.setattr(llm, "_reasoning_models", {})
    sent = _serve_json(monkeypatch, [_reply("長い答え", finish="length", model="gemma")])

    async def ask():
        return await llm.chat([{"role": "user", "content": "hi"}], base_url="http://x", max_tokens=128)

    assert asyncio.run(ask())["finish_reason"] == "length"  # 引き直さない
    assert [p["max_tokens"] for p in sent] == [128]


def test_stream_learns_reasoning(monkeypatch):
    monkeypatch.setattr(llm, "_reasoning_models", {})
    _serve(monkeypatch, [
        {"model": "muse", "choices": [{"delta": {"reasoning_content": "考え中"}}]},
        {"model": "muse", "choices": [{"delta": {"content": "答え"}, "finish_reason": "stop"}]},
    ])

    async def run() -> list[str]:
        return [d async for d in llm.chat_stream([{"role": "user", "content": "hi"}], base_url="http://x")]

    assert "".join(asyncio.run(run())) == "答え"
    assert llm.effective_max_tokens("http://x", 512) == 512 + llm.REASONING_HEADROOM
