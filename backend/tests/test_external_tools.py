"""外部の LLM(MCP)向けのツール: 定義、読み書き、イベントと章のまとめ、制作中の排他(docs/design/mcp.md)。"""
import asyncio

import httpx
import pytest

import db
import embed
import external_events
import external_tools
import llm
import production_agent as production
import snapshots
from store import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "available", lambda: False)
    monkeypatch.setattr(embed, "is_ready", lambda: False)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    monkeypatch.setattr(external_tools, "_revision", {"story": 0, "library": 0})
    external_tools._changes.clear()
    monkeypatch.setattr(external_tools, "_activity", {"seq": 0, "target": None, "tool": None, "at": 0.0, "root": ""})

    async def no_snapshot(*args, **kwargs):
        pass

    async def no_llm(*args, **kwargs):
        raise AssertionError("外部の LLM の経路はローカル LLM を呼ばない")

    monkeypatch.setattr(snapshots, "auto", no_snapshot)
    monkeypatch.setattr(llm, "chat_json", no_llm)
    root = tmp_path / "港の話"
    root.mkdir()
    s = Store(db.connect(root / "story-graph.db"), root=str(root))
    s.create_character({"id": "aya", "name": "アヤ", "profile": "測量士"})
    s.create_character({"id": "ken", "name": "ケン", "profile": "漁師"})
    s.create_place({"id": "port", "name": "港", "description": "古い港"})
    s.append_node({"id": "first", "title": "出発", "beat": "アヤは夜明け前に港を出る。", "cast": ["aya", "ken"], "location": "port"})
    s.append_node({"id": "last", "title": "帰港", "beat": "アヤは港へ戻る。", "cast": ["aya"]})
    yield s
    s.conn.close()


def call(store, tool, /, **args):
    return asyncio.run(external_tools.call(store, tool, args))


def ok(store, tool, /, **args):
    result = call(store, tool, **args)
    assert result["ok"], result.get("error")
    return result["result"]


EVENTS = [
    {"type": "memory", "who": "aya", "text": "戻る日を言わずに港を出た", "importance": 0.7},
    {"type": "memory", "who": "ケン", "text": "アヤを見送った"},  # 名前でも受ける
    {"type": "relation", "who": "ken", "toward": "aya", "change": -0.2, "label": "置いていかれた"},
    {"type": "fact", "world": True, "key": "季節", "value": "冬"},
]


def test_definitions_keep_production_tools_and_mark_read_only():
    tools = {t["name"]: t for t in external_tools.definitions()}
    for name in ("get_beats", "get_state", "search_memories", "read_library", "read_chapters", "insert_scene", "patch_scene",
                 "create_character", "create_setting_document", "create_chapter", "get_events", "set_scene_events",
                 "set_chapter_digest", "list_pending"):
        assert name in tools
    # ローカル LLM のための制御と、段階 2 の画像は出さない
    assert not {"use_tools", "update_work_memory", "generate_images"} & set(tools)
    assert tools["get_beats"]["annotations"]["readOnlyHint"] is True
    assert tools["insert_scene"]["annotations"]["readOnlyHint"] is False
    assert tools["delete_scene"]["annotations"]["destructiveHint"] is True
    assert tools["update_scene"]["annotations"]["destructiveHint"] is False
    insert = tools["insert_scene"]["inputSchema"]
    assert {"location", "elapsed_unit", "reason"} <= set(insert["required"])
    assert {"events", "emotional_core"} <= set(insert["properties"])
    assert "beat" not in tools["update_scene"]["inputSchema"]["required"]
    # 制作チャットの定義は書き替えない
    local = {t["function"]["name"]: t["function"] for t in production.tools(True)}
    assert "events" not in local["insert_scene"]["parameters"]["properties"]
    assert "beat" in local["update_scene"]["parameters"]["required"]


def test_reads_cover_whole_story_and_report_library(store):
    result = call(store, "get_beats")
    assert result["ok"] and result["library"]["name"] == "港の話"
    assert [b["node_id"] for b in result["result"]["beats"]] == ["first", "last"]
    assert ok(store, "read_library", kind="character")["items"][0]["id"] == "aya"
    assert ok(store, "read_chapters") == {"chapters": []}
    failed = call(store, "get_beats", node_ids=["missing"])
    assert not failed["ok"] and "missing" in failed["error"]
    assert not call(store, "no_such_tool")["ok"]
    assert external_tools.status(store)["story"] == 0  # 読み取りは番号を進めない


def test_insert_scene_with_events_writes_both_without_local_llm(store):
    result = ok(store, "insert_scene", after_id="first", title="橋の上", beat="アヤは北の橋を測る。ケンのことを思い出す。",
                cast=["aya"], location=None, elapsed_unit="day", elapsed_count=3, emotional_core="迷い",
                events=[EVENTS[0]], reason="旅の途中を足す")
    node = store.get_node(result["node_id"])
    assert node["emotional_core"] == "迷い" and node["elapsed_unit"] == "day" and node["elapsed_count"] == 3
    assert result["events_status"] is None and node["events_status"] is None
    assert [(e["type"], e["source"]) for e in node["events"]] == [("memory_add", "external")]
    assert "beat" not in result and "scene" not in result  # 書いた本文をそのまま返さない
    status = external_tools.status(store)
    assert status["story"] == 1 and status["library"] == 0
    assert status["last"]["title"] == "橋の上" and status["last"]["reason"] == "旅の途中を足す"


def test_insert_scene_requires_setting_and_marks_missing_events(store):
    failed = call(store, "insert_scene", after_id="first", title="橋", beat="アヤは橋を渡る。", cast=["aya"], reason="足す")
    assert not failed["ok"] and "location" in failed["error"]
    result = ok(store, "insert_scene", after_id="first", title="橋", beat="アヤは橋を渡る。", cast=["aya"],
                location=None, elapsed_unit="unset", reason="足す")
    assert result["events_status"] == "missing" and "set_scene_events" in result["note"]
    assert store.get_node(result["node_id"])["elapsed_unit"] is None
    pending = ok(store, "list_pending")
    assert result["node_id"] in [item["id"] for item in pending["events"]]
    # 空のイベントを渡すと「このシーンにイベントは無い」として印が消える
    empty = ok(store, "branch_scene", after_id="first", title="別の朝", beat="誰も居ない港。", cast=[],
               location="port", elapsed_unit="immediate", events=[], reason="分岐を試す")
    assert empty["events_status"] is None


def test_set_scene_events_replaces_keeps_author_events_and_ids(store):
    store.replace_events("first", [{"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "目的", "value": "橋"},
                                    "source": "user"}])
    first = ok(store, "set_scene_events", node_id="first", events=EVENTS, reason="本文に合わせる")
    assert first["events"] == 5 and first["events_status"] is None
    events = store.get_node("first")["events"]
    assert [e["source"] for e in events] == ["external"] * 4 + ["user"]
    assert events[1]["payload"]["char"] == "ken"
    ids = {e["payload"].get("content"): e["id"] for e in events}
    # 同じ内容のイベントは ID を引き継ぐ。変えたものだけが新しくなる
    changed = [dict(EVENTS[0]), {**EVENTS[1], "text": "アヤを黙って見送った"}]
    ok(store, "set_scene_events", node_id="first", events=changed, reason="見直し")
    after = store.get_node("first")["events"]
    assert len(after) == 3 and after[0]["id"] == ids["戻る日を言わずに港を出た"]
    assert after[1]["id"] != ids["アヤを見送った"] and after[2]["source"] == "user"
    read = ok(store, "get_events", node_id="first")
    assert read["events"][0] == {"type": "memory", "who": "aya", "text": "戻る日を言わずに港を出た", "importance": 0.7, "emotion": 0.0}
    assert read["events"][2]["by_author"] is True
    # 読んだ形は、そのまま書ける
    writable = [{k: v for k, v in e.items() if k != "by_author"} for e in read["events"][:2]]
    assert ok(store, "set_scene_events", node_id="first", events=writable, reason="往復")["events"] == 3


def test_event_errors_are_reported_together_and_nothing_is_saved(store):
    before = store.graph()
    failed = call(store, "set_scene_events", node_id="first", reason="試す", events=[
        {"type": "memory", "who": "nobody", "text": "x"},
        {"type": "relation", "who": "aya", "toward": "aya", "change": 2},
        {"type": "fact", "who": "aya", "key": "", "value": None},
        {"type": "memory_add", "payload": {}},
    ])
    assert not failed["ok"]
    for text in ("nobody", "同じ人物", "-1〜1", '"key"', '"type"'):
        assert text in failed["error"]
    assert store.graph() == before and external_tools.status(store)["story"] == 0
    assert not call(store, "set_scene_events", node_id="first", events=[])["ok"]  # reason が無い
    marker = next(n["id"] for n in before["nodes"] if n["kind"] == "start")
    assert not call(store, "set_scene_events", node_id=marker, events=[], reason="x")["ok"]


def test_update_scene_without_beat_and_stale_mark(store):
    ok(store, "set_scene_events", node_id="first", events=EVENTS[:1], reason="書く")
    # 本文を変えずに感情の核だけ直す。イベントは最新のまま
    result = ok(store, "update_scene", node_id="first", emotional_core="言えなかった別れ", reason="核を足す")
    assert result["events_status"] is None and store.get_node("first")["emotional_core"] == "言えなかった別れ"
    # 本文だけ直すと、イベント要更新になる
    patched = ok(store, "patch_scene", node_id="first", mode="append", text="ケンは何も聞かなかった。", reason="追記")
    assert patched["events_status"] == "stale"
    assert [item["id"] for item in ok(store, "list_pending")["events"]] == ["first", "last"]
    # 本文とイベントを一緒に直すと消える
    done = ok(store, "update_scene", node_id="first", beat="アヤは夜明け前に港を出る。ケンは黙って見送る。", rewrite=True,
              events=EVENTS[:2], reason="書き直す")
    assert done["events_status"] is None
    # 退場した人物を後のシーンに出すイベントは、検証で断られて何も変わらない
    before = store.graph()
    failed = call(store, "update_scene", node_id="first", events=[{"type": "retire", "who": "aya", "reason": "death"}], reason="試す")
    assert not failed["ok"] and "検証" in failed["error"] and store.graph() == before


def test_library_and_chapter_tools_and_digest(store):
    created = ok(store, "create_character", name="リン", profile="灯台守", reason="新しい人物")
    assert created["entity_id"] in store.known_char_ids()
    status = external_tools.status(store)
    assert status["library"] == 1 and status["story"] == 1
    assert not call(store, "create_character", name="リン", reason="重複")["ok"]
    chapter = ok(store, "create_chapter", title="第一幕", node_ids=["first", "last"], reason="まとめる")
    chapter_id = chapter["entity_id"]
    ok(store, "set_scene_events", node_id="first", events=EVENTS[:2], reason="書く")
    memory_ids = [e["id"] for e in store.get_node("first")["events"] if e["payload"]["char"] == "aya"]
    result = ok(store, "set_chapter_digest", chapter_id=chapter_id, reason="章を閉じる", summaries=[
        {"who": "aya", "text": "戻る日を告げずに港を出て、また戻った。", "importance": 0.8},
        {"who": "ken", "text": "アヤを見送った。"},
    ])
    assert result["summaries"] == 2 and result["digest_stale"] is False
    digest = store.get_group(chapter_id)["digest_events"]
    assert digest[0]["type"] == "memory_compress" and digest[0]["payload"]["replaces"] == memory_ids
    assert digest[1]["payload"]["importance"] == 0.6
    # 章の中身を変えると要更新になり、list_pending に出る
    ok(store, "patch_scene", node_id="last", mode="append", text="港は静かだった。", reason="追記")
    assert [item["id"] for item in ok(store, "list_pending")["digests"]] == [chapter_id]
    assert not call(store, "set_chapter_digest", chapter_id=chapter_id, summaries=[{"who": "x", "text": ""}], reason="試す")["ok"]


def test_writes_refused_while_production_runs_but_reads_pass(store):
    production.gate.active = True
    refused = call(store, "patch_scene", node_id="first", mode="append", text="追記。", reason="試す")
    assert not refused["ok"] and "制作チャット" in refused["error"]
    assert call(store, "get_beats")["ok"]
    assert production.gate.inflight == 0
    production.gate.active = False
    assert call(store, "patch_scene", node_id="first", mode="append", text="追記。", reason="試す")["ok"]
    assert production.gate.inflight == 0


def test_snapshot_is_taken_before_writes_only(store, monkeypatch):
    labels = []

    async def auto(store, label, interval):
        labels.append((label, interval))

    monkeypatch.setattr(snapshots, "auto", auto)
    call(store, "get_beats")
    assert labels == []
    call(store, "patch_scene", node_id="first", mode="append", text="追記。", reason="試す")
    assert labels == [("外部 LLM の編集の前", 600)]


def test_api_endpoints_and_middleware(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(api, "_schedule_audio_gc", lambda: None)

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            health = (await client.get("/health")).json()
            assert health["service"] == "story-graph" and health["library"] == store.root
            listed = (await client.get("/external/tools")).json()
            assert listed["library"]["name"] == "港の話" and "list_pending" in listed["instructions"]
            assert any(t["name"] == "insert_scene" for t in listed["tools"])
            body = {"name": "patch_scene", "arguments": {"node_id": "first", "mode": "append", "text": "追記。", "reason": "試す"}}
            assert (await client.post("/external/call", json=body)).json()["ok"]
            status = (await client.get("/external/status")).json()
            assert status["story"] == 1 and status["last"]["title"] == "出発"
            setup = (await client.get("/external/setup")).json()
            assert setup["args"][0].endswith("mcp_bridge.py") and "claude mcp add --scope user story-graph -- " in setup["claude_code"]
            assert (await client.get("/external/changes")).json()["changes"][0]["reason"] == "試す"
            # 制作中: 読み取りは 200 で通り、書き込みは口の中で断る(409 にはしない)
            production.gate.active = True
            read = await client.post("/external/call", json={"name": "get_beats"})
            assert read.status_code == 200 and read.json()["ok"]
            write = await client.post("/external/call", json=body)
            assert write.status_code == 200 and not write.json()["ok"]
            assert (await client.post("/nodes", json={"beat": "x"})).status_code == 409
            production.gate.active = False

    asyncio.run(check())


def test_external_events_convert_shapes(store):
    events, warnings = external_events.convert(store, [
        {"type": "relation", "who": "aya", "toward": "ken", "value": 0.5, "label": "頼れる人"},
        {"type": "retire", "who": "ken"},
        {"type": "fact", "who": "ken", "key": "舟", "value": "修理中"},
    ], ["aya"])
    assert events[0] == {"type": "relationship_set", "payload": {"char": "aya", "target_type": "char", "target": "ken",
                                                                 "label": "頼れる人", "value": 0.5}}
    assert events[1]["payload"] == {"char": "ken", "reason": "departure"}
    assert events[2]["payload"] == {"scope": "char", "char": "ken", "key": "舟", "value": "修理中"}
    assert len(warnings) == 1 and "ken" in warnings[0]  # retire は cast に居なくても注意しない


def test_active_target_follows_calls_and_expires(store, monkeypatch):
    assert external_tools.status(store)["active"] is None
    ok(store, "get_beats")  # 全体を読むだけでは、対象は決まらない
    first = external_tools.status(store)["active"]
    assert first["tool"] == "get_beats" and first["target"] is None
    ok(store, "get_beats", node_ids=["first"])
    assert external_tools.status(store)["active"]["target"] == {"kind": "scene", "id": "first", "title": "出発"}
    ok(store, "read_chapters")  # 対象の無い読み取りは、前の対象を残す
    kept = external_tools.status(store)["active"]
    assert kept["target"]["id"] == "first" and kept["tool"] == "read_chapters"
    ok(store, "read_library", kind="character", id="ken")
    assert external_tools.status(store)["active"]["target"] == {"kind": "character", "id": "ken", "title": "ケン"}
    # 新しく作ったものは、作ったものを指す。seq は対象かツールが変わるたびに進む
    before = external_tools.status(store)["active"]["seq"]
    created = ok(store, "insert_scene", after_id="first", title="橋の上", beat="アヤは橋を測る。", cast=["aya"],
                 location=None, elapsed_unit="unset", reason="足す")
    current = external_tools.status(store)["active"]
    assert current["target"] == {"kind": "scene", "id": created["node_id"], "title": "橋の上"} and current["seq"] > before
    chapter = ok(store, "create_chapter", title="第一幕", node_ids=["first"], reason="まとめる")
    assert external_tools.status(store)["active"]["target"] == {"kind": "chapter", "id": chapter["entity_id"], "title": "第一幕"}
    made = ok(store, "create_setting_document", title="測量組合", body="本文", reason="資料")
    assert external_tools.status(store)["active"]["target"]["kind"] == "setting_document"
    assert external_tools.status(store)["active"]["target"]["id"] == made["entity_id"]
    # 削除したら対象は無くなる(作業中の印は残る)
    ok(store, "delete_scene", node_id=created["node_id"], reason="消す")
    gone = external_tools.status(store)["active"]
    assert gone["tool"] == "delete_scene" and gone["target"] is None
    # 失敗した呼び出しも「いまそこを触ろうとした」として残る
    call(store, "patch_scene", node_id="last", mode="replace", old_text="無い文", text="x", reason="試す")
    assert external_tools.status(store)["active"]["target"]["id"] == "last"
    # 最後の呼び出しから時間が経つと、作業は終わったとみなす
    monkeypatch.setattr(external_tools.time, "monotonic", lambda: external_tools._activity["at"] + external_tools.ACTIVE_SEC + 1)
    assert external_tools.status(store)["active"] is None


def test_cast_by_name_and_null_fields_are_accepted(store):
    # cast を名前で書いても、ID で書いたイベントに「cast に居ない」の注意を付けない
    result = ok(store, "insert_scene", after_id="first", title="橋の上", beat="アヤは北の橋を測り、ケンに手紙を書く。", cast=["アヤ"],
                location=None, elapsed_unit="unset", reason="足す",
                events=[{"type": "memory", "who": "aya", "text": "橋を測った", "emotion": None, "importance": None}])
    assert "warnings" not in result
    event = store.get_node(result["node_id"])["events"][0]
    assert event["payload"]["emotion"] == 0.0 and event["payload"]["importance"] == 0.5  # null は省略と同じ
    _, warnings = external_events.convert(store, [{"type": "memory", "who": "ken", "text": "x"}], ["アヤ"])
    assert len(warnings) == 1


def test_digest_ids_stay_unique_when_summaries_repeat(store):
    chapter_id = ok(store, "create_chapter", title="第一幕", node_ids=["first"], reason="まとめる")["entity_id"]
    same = [{"who": "aya", "text": "港を出た。"}, {"who": "aya", "text": "港を出た。", "importance": None}]
    ok(store, "set_chapter_digest", chapter_id=chapter_id, summaries=same, reason="書く")
    first = [e["id"] for e in store.get_group(chapter_id)["digest_events"]]
    ok(store, "set_chapter_digest", chapter_id=chapter_id, summaries=same, reason="同じものをもう一度")
    again = [e["id"] for e in store.get_group(chapter_id)["digest_events"]]
    assert len(set(again)) == 2 and again == first  # 同じ中身は ID を引き継ぐが、1 つの ID を 2 回は使わない


def test_pinned_library_is_checked_on_every_call(store):
    def pinned(folder, tool, **args):
        return asyncio.run(external_tools.call(store, tool, args, expect_library=folder))

    assert pinned(store.root.upper() + "/", "get_beats")["ok"]  # 大文字小文字・末尾の区切りの違いは同じフォルダ
    for tool, args in (("get_beats", {}), ("patch_scene", {"node_id": "first", "mode": "append", "text": "追記。", "reason": "試す"})):
        refused = pinned("D:/work/other", tool, **args)
        assert not refused["ok"] and refused["mismatch"] is True and "港の話" in refused["error"]
    assert external_tools.status(store)["story"] == 0 and external_tools.status(store)["active"]["tool"] == "get_beats"


def test_write_is_refused_when_library_switches_during_snapshot(store, monkeypatch):
    original = store.root

    async def switch(target, label, interval):
        target.root = original + "-別の作品"  # スナップショットを待つ間に、アプリがライブラリを切り替えた

    monkeypatch.setattr(snapshots, "auto", switch)
    before = store.get_node("first")["beat"]
    refused = call(store, "patch_scene", node_id="first", mode="append", text="追記。", reason="試す")
    assert not refused["ok"] and "切り替わりました" in refused["error"]
    assert store.get_node("first")["beat"] == before and production.gate.inflight == 0


def test_changes_and_activity_are_shown_per_library(store):
    ok(store, "patch_scene", node_id="first", mode="append", text="追記。", reason="この作品の変更")
    assert [c["reason"] for c in external_tools.recent_changes(store)] == ["この作品の変更"]
    assert "root" not in external_tools.recent_changes(store)[0] and "root" not in external_tools.status(store)["last"]
    original, store.root = store.root, store.root + "-別の作品"
    try:
        status = external_tools.status(store)
        # 番号は進んだまま(画面は切替で読み直す)。別の作品の変更と対象は出さない
        assert status["story"] == 1 and status["last"] is None and status["active"] is None
        assert external_tools.recent_changes(store) == []
        ok(store, "read_chapters")  # 対象の無い読み取りで、前の作品の対象を引き継がない
        assert external_tools.status(store)["active"]["target"] is None
    finally:
        store.root = original


def test_parallel_writes_are_serialized_and_snapshot_once(store, monkeypatch):
    # 並列で届いた MCP 書き込みが _write_lock で直列化され、スナップショットが二重起動しないこと
    monkeypatch.setattr(snapshots, "_last_auto", {})
    monkeypatch.setattr(snapshots, "_auto_inflight", set())
    snap_calls = 0
    active_snaps = 0
    max_concurrent = 0

    async def slow_create(target, label, kind="auto"):
        nonlocal snap_calls, active_snaps, max_concurrent
        snap_calls += 1
        active_snaps += 1
        max_concurrent = max(max_concurrent, active_snaps)
        await asyncio.sleep(0.05)
        active_snaps -= 1
        return {"id": f"snap-{snap_calls}"}

    monkeypatch.setattr(snapshots, "create_async", slow_create)
    # fixture の no_snapshot を戻して本物の snapshots.auto を使う
    import importlib
    monkeypatch.setattr(snapshots, "auto", importlib.reload(snapshots).auto)
    monkeypatch.setattr(snapshots, "create_async", slow_create)
    monkeypatch.setattr(snapshots, "_last_auto", {})
    monkeypatch.setattr(snapshots, "_auto_inflight", set())

    async def run():
        return await asyncio.gather(
            external_tools.call(store, "create_character", {"name": "ミナ", "reason": "追加1"}),
            external_tools.call(store, "create_character", {"name": "ソラ", "reason": "追加2"}),
            external_tools.call(store, "create_character", {"name": "ハル", "reason": "追加3"}),
        )

    results = asyncio.run(run())
    assert all(r["ok"] for r in results)
    assert snap_calls == 1 and max_concurrent == 1


def test_user_events_keep_source_and_id_when_echoed_back(store):
    # get_events で読んだ作者イベント(source="user")をそのまま含めて set_scene_events で返しても、
    # ID と source="user" が乗っ取られずに維持される
    store.replace_events("first", [
        {"type": "fact_set", "payload": {"scope": "world", "key": "天気", "value": "雪"}, "source": "user"},
    ], source="user")
    user_event_id = store.get_node("first")["events"][0]["id"]
    read = ok(store, "get_events", node_id="first")["events"]
    assert read[0]["by_author"] is True
    echoed = [{k: v for k, v in e.items() if k != "by_author"} for e in read] + [
        {"type": "memory", "who": "aya", "text": "雪が降ってきた"}
    ]
    ok(store, "set_scene_events", node_id="first", events=echoed, reason="記憶を足す")
    saved = store.get_node("first")["events"]
    fact = next(e for e in saved if e["type"] == "fact_set")
    assert fact["id"] == user_event_id and fact["source"] == "user"
    mem = next(e for e in saved if e["type"] == "memory_add")
    assert mem["source"] == "external"


def test_empty_beat_scene_allows_metadata_update_and_set_events(store):
    store.append_node({"id": "empty", "title": "仮シーン", "beat": "", "cast": ["aya"]})
    ok(store, "update_scene", node_id="empty", title="改題シーン", reason="タイトルだけ直す")
    assert store.get_node("empty")["title"] == "改題シーン"
    ok(store, "set_scene_events", node_id="empty", events=[{"type": "memory", "who": "aya", "text": "メモ"}], reason="イベントだけ書く")
    assert len(store.get_node("empty")["events"]) == 1


def test_non_finite_numbers_in_events_are_rejected(store):
    bad_fact = call(store, "set_scene_events", node_id="first",
                    events=[{"type": "fact", "world": True, "key": "k", "value": float("nan")}], reason="試す")
    assert not bad_fact["ok"]
    bad_inf = call(store, "set_scene_events", node_id="first",
                   events=[{"type": "memory", "who": "aya", "text": "x", "importance": float("inf")}], reason="試す")
    assert not bad_inf["ok"]
