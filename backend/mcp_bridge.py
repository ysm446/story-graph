"""MCP の橋 — 外部の LLM(Claude Code など)と、起動中の story-graph をつなぐ(docs/design/mcp.md §4)。

クライアントが stdio で起動する小さなプロセス。中身を持たない。

- ツールの定義は external_tools.py から直接読む(アプリが起動していなくても一覧を返せる。
  クライアントを先に立ち上げても、ツールが空にならない)
- 呼び出しは、起動中の sidecar の `/external/call` へ転送する

登録するコマンド: `<リポジトリ>/.venv/Scripts/python.exe <リポジトリ>/backend/mcp_bridge.py`

環境変数(どちらも省略できる。story-graph が同時に 2 つ以上動いているときに、相手を固定する):

- `STORY_GRAPH_MCP_PORT`    — この番号のポートの sidecar にだけ繋ぐ
- `STORY_GRAPH_MCP_LIBRARY` — このフォルダのライブラリを開いている sidecar にだけ繋ぐ
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx
import mcp.types as types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server

sys.path.insert(0, str(Path(__file__).resolve().parent))
import external_tools  # noqa: E402

# Electron が sidecar を起動するときに探すのと同じ範囲(src/main/index.ts)
PORT_START = 8765
PORT_COUNT = 20
# 探すとき: 待ち受けていないポートへの接続は、Windows では断られるまで 2 秒ほど掛かる。待ち受けていれば
# 接続そのものは一瞬で済むので、接続だけ短く切る(sidecar が忙しくて返事が遅いぶんは 1 秒まで待つ)
PROBE_TIMEOUT = httpx.Timeout(1.0, connect=0.25)
# 呼び出し: 最初の書き込みはスナップショットを取るので長めに待つ。接続は、相手が消えていたらすぐ探し直す
CALL_TIMEOUT = httpx.Timeout(180.0, connect=2.0)

NOT_RUNNING = "story-graph が起動していません。アプリを起動してから、もう一度呼んでください。"


class BridgeError(RuntimeError):
    pass


async def _probe(client: httpx.AsyncClient, port: int) -> dict[str, Any] | None:
    try:
        response = await client.get(f"http://127.0.0.1:{port}/health", timeout=PROBE_TIMEOUT)
        health = response.json()
    except (httpx.HTTPError, ValueError):
        return None
    if not isinstance(health, dict) or health.get("status") != "ok" or health.get("service") != "story-graph":
        return None
    return {"port": port, "library": health.get("library") or ""}


async def find_sidecar(client: httpx.AsyncClient, env: dict[str, str] | None = None) -> str:
    """繋ぐ sidecar の URL を決める。決められないときは、理由と直し方を BridgeError で返す。"""
    env = os.environ if env is None else env
    pinned_port = (env.get("STORY_GRAPH_MCP_PORT") or "").strip()
    pinned_library = (env.get("STORY_GRAPH_MCP_LIBRARY") or "").strip()
    if pinned_port:
        if not pinned_port.isdigit():
            raise BridgeError(f"STORY_GRAPH_MCP_PORT は数字で指定してください: {pinned_port}")
        ports = [int(pinned_port)]
    else:
        ports = list(range(PORT_START, PORT_START + PORT_COUNT))
    found = [item for item in await asyncio.gather(*(_probe(client, port) for port in ports)) if item]
    if pinned_library:
        found = [item for item in found if external_tools.same_folder(item["library"], pinned_library)]
        if not found:
            raise BridgeError(f"ライブラリ「{pinned_library}」を開いている story-graph が見つかりません。"
                              "アプリでそのライブラリを開いてください(固定は STORY_GRAPH_MCP_LIBRARY)。")
    if not found:
        raise BridgeError(NOT_RUNNING + (f"(ポート {pinned_port} を指定しています)" if pinned_port else ""))
    if len(found) > 1:
        listing = " / ".join(f"ポート {item['port']}: {item['library']}" for item in found)
        raise BridgeError("story-graph が複数動いていて、どれに書くか決められません(" + listing + ")。"
                          "MCP の登録に環境変数 STORY_GRAPH_MCP_PORT(ポート番号)か STORY_GRAPH_MCP_LIBRARY(ライブラリのフォルダ)を足して、"
                          "相手を固定してください。")
    return f"http://127.0.0.1:{found[0]['port']}"


class Bridge:
    def __init__(self) -> None:
        # 相手は 127.0.0.1 だけ。プロキシの環境変数は見ない
        self.client = httpx.AsyncClient(trust_env=False)
        self.base_url: str | None = None
        # ライブラリで固定しているときは、呼び出しのたびに相手にも確かめさせる(繋いだ後にアプリがライブラリを切り替えることがある)
        self.library = (os.environ.get("STORY_GRAPH_MCP_LIBRARY") or "").strip()

    async def call(self, name: str, arguments: dict[str, Any] | None) -> dict[str, Any]:
        """ツールを転送する。相手が消えていたら(アプリの再起動でポートが変わるなど)、探し直して 1 回だけやり直す。"""
        body = {"name": name, "arguments": arguments or {}, **({"library": self.library} if self.library else {})}
        for attempt in range(2):
            if self.base_url is None:
                self.base_url = await find_sidecar(self.client)
            try:
                response = await self.client.post(f"{self.base_url}/external/call", json=body, timeout=CALL_TIMEOUT)
            except (httpx.ConnectError, httpx.ConnectTimeout):
                self.base_url = None  # 届く前に失敗したので、やり直しても二重に書かない
                if attempt:
                    raise BridgeError(NOT_RUNNING)
                continue
            except httpx.HTTPError as error:
                # 届いた後の失敗(タイムアウトなど)は、書けたかどうか分からない。やり直さずに知らせる
                raise BridgeError(f"story-graph からの返事を受け取れませんでした({type(error).__name__})。"
                                  "書き込みは反映されているかもしれません。読み直して確かめてください。")
            if response.status_code == 404:
                raise BridgeError("起動中の story-graph が古く、外部の LLM の口がありません。アプリを再起動してください。")
            if response.status_code >= 400:
                raise BridgeError(f"story-graph がエラーを返しました(HTTP {response.status_code}): {response.text[:500]}")
            try:
                answer = response.json()
            except ValueError:
                answer = None
            if not isinstance(answer, dict):
                raise BridgeError("story-graph からの返事を読めませんでした。書き込みは反映されているかもしれません。読み直して確かめてください。")
            if answer.get("mismatch") and not attempt:
                self.base_url = None  # 相手は読み書きの前に断っている。固定したライブラリを開いている相手を探し直す
                continue
            return answer
        raise BridgeError(NOT_RUNNING)


def _result(text: str, is_error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=is_error)


def build_server(bridge: Bridge) -> Server:
    tools = [types.Tool(name=t["name"], description=t["description"], input_schema=t["inputSchema"],
                        annotations=types.ToolAnnotations(
                            read_only_hint=t["annotations"]["readOnlyHint"],
                            destructive_hint=t["annotations"]["destructiveHint"],
                            idempotent_hint=t["annotations"]["idempotentHint"],
                            open_world_hint=t["annotations"]["openWorldHint"]))
             for t in external_tools.definitions()]

    async def list_tools(ctx, params) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tools)

    async def call_tool(ctx, params) -> types.CallToolResult:
        try:
            answer = await bridge.call(params.name, params.arguments)
        except BridgeError as error:
            return _result(str(error), is_error=True)
        library = (answer.get("library") or {}).get("name") or ""
        if not answer.get("ok"):
            return _result(json.dumps({"library": library, "error": answer.get("error")}, ensure_ascii=False), is_error=True)
        return _result(json.dumps({"library": library, "result": answer.get("result")}, ensure_ascii=False))

    return Server("story-graph", version="1", instructions=external_tools.INSTRUCTIONS,
                  on_list_tools=list_tools, on_call_tool=call_tool)


async def main() -> None:
    bridge = Bridge()
    server = build_server(bridge)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await bridge.client.aclose()


if __name__ == "__main__":
    asyncio.run(main())
