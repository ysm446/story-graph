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
