"""2026-10-14 のレビューで直した不具合の回帰テスト。

- 結末の先にシーンをつなぐ要求は 400(500 にしない)
- 勢力の名前に明示的な null が来ても NOT NULL 違反にしない
- fold に掛けられないイベントは保存前に断る(以降のノードの状態取得を壊さない)
- 自動バックアップのローテーションは、ライブラリ名にグロブの記号があっても効く
- ツール付きストリームの統計は、choices が空の usage チャンクからも拾う
"""
import asyncio
import json

import httpx
import pytest

import backup
import db
import embed
import llm
from store import Store


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(embed, "available", lambda: False)
    monkeypatch.setattr(embed, "is_ready", lambda: False)
    s = Store(db.connect(":memory:"))
    for name in ["a", "b"]:
        s.append_node({"id": name, "title": name, "beat": name})
    yield s
    s.conn.close()


@pytest.fixture
def client(store, monkeypatch):
    import app as api

    async def snapshot(*args):
        pass

    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api.snapshots, "auto", snapshot)
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test")


def test_append_after_ending_is_400(store, client):
    ending = store.active_ending()

    async def check():
        async with client as c:
            response = await c.post("/nodes", json={"title": "x", "beat": "x", "parent_id": ending})
            assert response.status_code == 400
            assert "結末" in response.json()["detail"]
            response = await c.post(f"/nodes/{ending}/insert_after", json={"title": "x", "beat": "x"})
            assert response.status_code == 400

    asyncio.run(check())


def test_put_events_rejects_payload_fold_cannot_apply(store, client):
    store.create_character({"id": "aya", "name": "綾"})

    async def check():
        async with client as c:
            bad = {"events": [{"type": "memory_compress", "payload": {"char": "aya", "summary": "要約"}}]}
            response = await c.put("/nodes/a/events", json=bad)
            assert response.status_code == 400
            assert "replaces" in response.json()["detail"]
            # scope が world 以外で char が無いものも fold が落ちるので断る
            bad = {"events": [{"type": "fact_set", "payload": {"scope": "global", "key": "k", "value": "v"}}]}
            assert (await c.put("/nodes/a/events", json=bad)).status_code == 400
            # 断られたので下流の状態取得は生きている
            assert (await c.get("/nodes/b/state")).status_code == 200
            good = {"events": [{"type": "memory_add", "payload": {"char": "aya", "content": "覚えた"}}]}
            assert (await c.put("/nodes/a/events", json=good)).status_code == 200

    asyncio.run(check())


def test_rotate_with_glob_characters_in_name(tmp_path):
    dest = tmp_path / "dest"
    dest.mkdir()
    name = "story [v2]"
    for i in range(3):
        (dest / f"{name}{backup.AUTO_MARK}2026080{i}-000000.zip").write_bytes(b"x")
    removed = backup.rotate(str(dest), name, keep=1)
    assert removed == [
        f"{name}{backup.AUTO_MARK}20260801-000000.zip",
        f"{name}{backup.AUTO_MARK}20260800-000000.zip",
    ]


def test_chat_stream_tools_reads_usage_from_empty_choices_chunk(monkeypatch):
    chunks = [
        {"choices": [{"delta": {"content": "こん"}}]},
        {"choices": [{"delta": {"content": "にちは"}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"completion_tokens": 7, "prompt_tokens": 20}, "model": "m"},
    ]
    body = "".join(f"data: {json.dumps(c, ensure_ascii=False)}\n\n" for c in chunks) + "data: [DONE]\n\n"
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=body.encode("utf-8")))
    real = httpx.AsyncClient
    monkeypatch.setattr(llm.httpx, "AsyncClient", lambda **kw: real(transport=transport, **kw))

    async def run():
        done = None
        async for kind, value in llm.chat_stream_tools([{"role": "user", "content": "hi"}], base_url="http://x"):
            if kind == "done":
                done = value
        return done

    result = asyncio.run(run())
    assert result["content"] == "こんにちは"
    assert result["stats"]["tokens"] == 7
    assert result["stats"]["prompt_tokens"] == 20
    assert result["stats"]["finish_reason"] == "stop"
    assert result["stats"]["model"] == "m"


def test_state_before_is_parent_state(store, client):
    """詳細欄のイベントで「前 → 後」を出すための、シーンに入る直前の状態"""
    store.create_character({"id": "aya", "name": "綾"})
    store.create_character({"id": "ken", "name": "健"})
    rel = {"type": "relationship_update", "payload": {"char": "aya", "target": "ken", "delta": -0.2, "reason": "r"}}

    async def check():
        async with client as c:
            assert (await c.put("/nodes/a/events", json={"events": [rel]})).status_code == 200
            assert (await c.put("/nodes/b/events", json={"events": [rel]})).status_code == 200
            before = (await c.get("/nodes/b/state_before")).json()
            after = (await c.get("/nodes/b/state")).json()
            assert before["chars"]["aya"]["relationships"]["ken"]["score"] == pytest.approx(-0.2)
            assert after["chars"]["aya"]["relationships"]["ken"]["score"] == pytest.approx(-0.4)
            # 先頭のノードの直前は、はじまりの状態(関係はまだ無い)
            first = (await c.get("/nodes/a/state_before")).json()
            assert "ken" not in first["chars"].get("aya", {}).get("relationships", {})
            assert (await c.get("/nodes/missing/state_before")).status_code == 404

    asyncio.run(check())


def test_fixed_prompts_expand_group_rules(client):
    async def check():
        async with client as c:
            res = await c.get("/prompts/fixed")
            assert res.status_code == 200
            data = res.json()
            assert "{group_rules}" not in data["production_execute"]

    asyncio.run(check())


def test_production_undo_rejects_when_other_write_is_inflight(store, client, monkeypatch):
    import production_agent

    monkeypatch.setattr(production_agent, "gate", production_agent.ProductionGate())
    production_agent.gate.inflight = 1  # ほかに進行中の処理(後追いイベント作り直し等)がある

    async def check():
        async with client as c:
            res = await c.post("/production/undo", json={"chat_id": "c1", "snapshot_id": "s1"})
            assert res.status_code == 409
            assert "ほかの処理" in res.json()["detail"]

    asyncio.run(check())


def test_production_stream_rolls_back_uncommitted_changes_on_error(store, monkeypatch):
    import production_agent
    import production_plan
    import snapshots

    monkeypatch.setattr(production_agent, "gate", production_agent.ProductionGate())

    async def fake_snap(s, label, kind="manual"):
        return {"id": "snap-1", "label": label}

    async def fail_plan(*args, **kwargs):
        # 未コミットの変更を残したまま例外が起きる状況を模擬
        store.conn.execute("UPDATE nodes SET title = '壊れたタイトル' WHERE id = 'a'")
        raise RuntimeError("boom")

    monkeypatch.setattr(snapshots, "create_async", fake_snap)
    monkeypatch.setattr(production_plan, "make", fail_plan)

    async def run():
        events = []
        async for chunk in production_agent.stream(store, "http://x", None, "編集して", True, lambda: None):
            events.append(chunk)
        return events

    before_title = store.get_node("a")["title"]
    asyncio.run(run())
    assert store.get_node("a")["title"] == before_title


@pytest.mark.parametrize("kind", ["character", "place", "scene"])
def test_image_generation_records_the_workflow_it_used(store, client, monkeypatch, tmp_path, kind):
    """組を選んでいない(workflow: null)ときは設定の既定の組で描く。記録も同じ組にする。"""
    import app as api

    async def ready(settings):
        return "http://127.0.0.1:1"

    async def fake_run(base_url, workflow, **kwargs):
        return b"png"

    monkeypatch.setattr(api.comfy_mgr, "ensure_running", ready)
    monkeypatch.setattr(api.comfy, "run_workflow", fake_run)
    monkeypatch.setattr(api, "_assets_dir", lambda: str(tmp_path))
    monkeypatch.setattr(store, "get_settings", lambda: {"comfy_workflow": "krea2"})
    if kind == "character":
        url, item = "/characters/{}/ref_image/generate", store.create_character({"name": "綾"})
    elif kind == "place":
        url, item = "/places/{}/image/generate", store.create_place({"name": "港"})
    else:
        url, item = "/nodes/{}/image/generate", {"id": "a"}

    async def check():
        async with client as c:
            response = await c.post(url.format(item["id"]), json={"prompt": "x", "workflow": None})
            assert response.status_code == 200, response.text
            assert response.json()["workflow"] == "krea2"

    asyncio.run(check())


def test_until_disconnect_cancels_the_work_when_the_client_leaves():
    import app as api

    class Client:
        gone = False

        async def is_disconnected(self):
            return self.gone

    async def check():
        client, state = Client(), []

        async def work():
            state.append("start")
            client.gone = True
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                state.append("cancelled")
                raise

        with pytest.raises(api.HTTPException) as e:
            await api._until_disconnect(client, work())
        assert e.value.status_code == 499 and state == ["start", "cancelled"]

        async def quick():
            return 7

        async def broken():
            raise RuntimeError("x")

        client.gone = False
        assert await api._until_disconnect(client, quick()) == 7
        with pytest.raises(RuntimeError):
            await api._until_disconnect(client, broken())

    asyncio.run(check())


def test_unhandled_error_reaches_the_renderer(monkeypatch):
    """500 にも許可のヘッダーを付ける(無いと画面には理由が届かない)。知らないサイトには付けない。"""
    from fastapi.testclient import TestClient

    import app as api

    def broken():
        raise OSError("ディスクが読めません")

    monkeypatch.setattr(api.store, "list_places", broken)
    client = TestClient(api.app, raise_server_exceptions=False)
    for origin in ("null", "http://localhost:5173"):
        res = client.get("/places", headers={"Origin": origin})
        assert res.status_code == 500 and "ディスクが読めません" in res.json()["detail"]
        assert res.headers["access-control-allow-origin"] == origin
    for headers in ({}, {"Origin": "https://example.com"}):
        assert "access-control-allow-origin" not in client.get("/places", headers=headers).headers


def test_http_ok_is_false_for_a_mistyped_url():
    import managed_process

    assert asyncio.run(managed_process.http_ok("http://127.0.0.1:abc/health")) is False


def test_github_connection_failure_is_explained(monkeypatch):
    import installer_common
    import managed_process

    def offline(request):
        raise httpx.ConnectError("getaddrinfo failed", request=request)

    monkeypatch.setattr(
        managed_process, "http_client",
        lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(offline)),
    )
    with pytest.raises(RuntimeError, match="GitHub に接続できませんでした"):
        asyncio.run(installer_common.fetch_github_releases("https://example.com", lambda r: r, per_page=1, user_agent="t"))


@pytest.mark.parametrize("name", ["llama", "comfy", "tts"])
def test_changed_url_restarts_the_spawned_server(name, monkeypatch):
    """起動したあとに設定の接続先を変えたら、前の URL のサーバーを待ち続けず、新しい URL で起こし直す。
    同じ URL で起動中なら待つ。外部のサーバーに繋がったことで取り違えない。"""
    import comfy
    import comfy_manager
    import llama_manager
    import managed_process
    import tts
    import tts_manager

    manager, key, health_module, start = {
        "llama": (llama_manager.LlamaManager, "llm_base_url", llm, "start"),
        "comfy": (comfy_manager.ComfyManager, "comfy_base_url", comfy, "start"),
        "tts": (tts_manager.TtsManager, "tts_base_url", tts, "_start"),
    }[name]
    old, new, external = (f"http://127.0.0.1:{port}" for port in (59001, 59002, 59003))
    log = []

    class FakeProc:
        def poll(self):
            return None

    async def health(url, *args, **kwargs):
        return url == external

    async def wait(*args, **kwargs):
        log.append("wait")
        return True

    mgr = manager()
    mgr.proc = FakeProc()
    if name == "tts":
        mgr.engine_id, mgr.base_url = tts.resolve_engine_id({}), old
    else:
        mgr.base_url = mgr._proc_url = old

    async def started(*args):
        log.append("start")
        return new

    monkeypatch.setattr(health_module, "health", health)
    monkeypatch.setattr(managed_process, "wait_healthy", wait)
    monkeypatch.setattr(managed_process, "kill_tree", lambda proc: log.append("kill"))
    monkeypatch.setattr(mgr, start, started)

    assert asyncio.run(mgr.ensure_running({key: external})) == external and log == []
    assert asyncio.run(mgr.ensure_running({key: old})) == old and log == ["wait"]
    log.clear()
    assert asyncio.run(mgr.ensure_running({key: new})) == new and log == ["kill", "start"]


def test_digest_boundary_with_and_without_the_exit_marker(store):
    """まとめは章の出口に付く。出口がまだ無い章(移行前のデータ)は読む道の末尾で代用する。"""
    path = store.canon_path()
    first, second = store.create_group("一", [path[0]]), store.create_group("二", [path[1]])
    events = {g["id"]: [{"type": "fact_set", "payload": {"scope": "world", "key": g["title"], "value": "v"}}]
              for g in (first, second)}
    assert store._digest_by_tail() == {}
    for gid, digest in events.items():
        store.save_group_digest(gid, digest)
    got = store._digest_by_tail()
    assert set(got) == {first["out_id"], second["out_id"]}
    assert [e["payload"]["key"] for e in got[second["out_id"]]] == ["二"]

    store.conn.execute("UPDATE nodes SET kind = NULL WHERE id = ?", (second["out_id"],))
    route = next(g["route"] for g in store.list_groups() if g["id"] == second["id"])
    assert set(store._digest_by_tail()) == {first["out_id"], route[-1]}
