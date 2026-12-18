"""MCP の橋: 繋ぐ sidecar の決め方と、ツールの一覧(docs/design/mcp.md §4.1)。"""
import asyncio

import pytest

import external_tools
import mcp_bridge


def find(monkeypatch, running, env):
    """running = {ポート: ライブラリのフォルダ}。そのポートだけが story-graph として応える。"""
    async def probe(client, port):
        return {"port": port, "library": running[port]} if port in running else None

    monkeypatch.setattr(mcp_bridge, "_probe", probe)
    return asyncio.run(mcp_bridge.find_sidecar(None, env))


def test_single_sidecar_is_used(monkeypatch):
    assert find(monkeypatch, {8767: "D:/work/a"}, {}) == "http://127.0.0.1:8767"


def test_not_running_explains(monkeypatch):
    with pytest.raises(mcp_bridge.BridgeError, match="起動していません"):
        find(monkeypatch, {}, {})


def test_two_sidecars_refuse_and_list_both(monkeypatch):
    running = {8765: "D:/work/a", 8766: "D:/GitHub/story-graph/data/test/check"}
    with pytest.raises(mcp_bridge.BridgeError) as error:
        find(monkeypatch, running, {})
    message = str(error.value)
    assert "ポート 8765: D:/work/a" in message and "ポート 8766" in message and "STORY_GRAPH_MCP_LIBRARY" in message


def test_pin_by_library_or_port(monkeypatch):
    running = {8765: "D:\\work\\a", 8766: "D:\\work\\b", 9000: "D:\\work\\c"}
    assert find(monkeypatch, running, {"STORY_GRAPH_MCP_LIBRARY": "d:/work/B/"}) == "http://127.0.0.1:8766"
    assert find(monkeypatch, running, {"STORY_GRAPH_MCP_PORT": "9000"}) == "http://127.0.0.1:9000"  # 探す範囲の外でも繋げる
    with pytest.raises(mcp_bridge.BridgeError, match="見つかりません"):
        find(monkeypatch, running, {"STORY_GRAPH_MCP_LIBRARY": "D:/work/none"})
    with pytest.raises(mcp_bridge.BridgeError, match="数字"):
        find(monkeypatch, running, {"STORY_GRAPH_MCP_PORT": "abc"})


def test_tools_are_listed_without_a_running_app():
    tools = {t["name"] for t in external_tools.definitions()}
    assert {"get_beats", "insert_scene", "set_scene_events", "list_pending"} <= tools
    # 橋の組み立てが、sidecar 無しで通る
    assert mcp_bridge.build_server(mcp_bridge.Bridge()) is not None


def bridge_with(monkeypatch, handler, found, library=""):
    """handler(request) が sidecar の代わりに応える橋。found は、探すたびに順に返す相手の URL。"""
    import httpx
    monkeypatch.setenv("STORY_GRAPH_MCP_LIBRARY", library)
    bridge = mcp_bridge.Bridge()
    bridge.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    urls = iter(found)

    async def find_sidecar(client, env=None):
        url = next(urls)
        if isinstance(url, Exception):
            raise url
        return url

    monkeypatch.setattr(mcp_bridge, "find_sidecar", find_sidecar)
    return bridge


def test_pinned_library_is_sent_and_mismatch_searches_again(monkeypatch):
    import json

    import httpx
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append((request.url.port, body.get("library")))
        if request.url.port == 8765:  # 繋いだ後で、別のライブラリへ切り替わった相手
            return httpx.Response(200, json={"ok": False, "mismatch": True, "error": "違うライブラリ"})
        return httpx.Response(200, json={"ok": True, "result": {}})

    bridge = bridge_with(monkeypatch, handler, ["http://127.0.0.1:8765", "http://127.0.0.1:8766"], library="D:/work/a")
    assert asyncio.run(bridge.call("get_beats", None))["ok"]
    assert seen == [(8765, "D:/work/a"), (8766, "D:/work/a")] and bridge.base_url == "http://127.0.0.1:8766"
    # 固定していなければ library は送らない
    bridge = bridge_with(monkeypatch, handler, ["http://127.0.0.1:8766"])
    asyncio.run(bridge.call("get_beats", {}))
    assert seen[-1] == (8766, None)
    # 探し直しても固定したライブラリが無ければ、その案内を返す
    gone = mcp_bridge.BridgeError("見つかりません")
    bridge = bridge_with(monkeypatch, handler, ["http://127.0.0.1:8765", gone], library="D:/work/a")
    with pytest.raises(mcp_bridge.BridgeError, match="見つかりません"):
        asyncio.run(bridge.call("get_beats", {}))


def test_undelivered_call_retries_once_and_lost_reply_does_not(monkeypatch):
    import httpx
    calls = []

    def handler(request):
        calls.append(request.url.port)
        if request.url.port == 8765:
            raise httpx.ConnectTimeout("届かない", request=request)
        if request.url.port == 8766:
            raise httpx.ReadTimeout("返事が来ない", request=request)
        return httpx.Response(200, text="<html>別のサービス</html>")

    # 届く前の失敗は、探し直して 1 回だけやり直す。届いた後の失敗(書けたか分からない)はやり直さない
    bridge = bridge_with(monkeypatch, handler, ["http://127.0.0.1:8765", "http://127.0.0.1:8766"])
    with pytest.raises(mcp_bridge.BridgeError, match="反映されているかもしれません"):
        asyncio.run(bridge.call("patch_scene", {}))
    assert calls == [8765, 8766]
    bridge = bridge_with(monkeypatch, handler, ["http://127.0.0.1:8767"])
    with pytest.raises(mcp_bridge.BridgeError, match="読めませんでした"):
        asyncio.run(bridge.call("get_beats", {}))
