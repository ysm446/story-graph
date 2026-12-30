"""制作の確定単位、失敗・停止、読み取り境界と排他を確認する。"""

import asyncio
import json

import httpx
import pytest

import db
import embed
import generation
import llm
import node_operations
import production_memory
import production_agent as production
import snapshots
from store import Store


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(embed, "available", lambda: False)
    monkeypatch.setattr(embed, "is_ready", lambda: False)
    async def memory_review(store, *args, **kwargs):
        note = production_memory.read(store)
        return {"content": note["content"], "reason": "照合済み"}, note["revision"], production_memory.basis(store)
    monkeypatch.setattr(production_memory, "review", memory_review)
    async def continuity_ok(*args):
        pass
    monkeypatch.setattr(production.production_continuity, "check", continuity_ok)
    root = tmp_path / "library"
    root.mkdir()
    s = Store(db.connect(root / "story-graph.db"), root=str(root))
    # 既定はオフ。ここのテストは作業メモを使う経路を確かめる(オフは個別のテストで指定)
    s.set_settings({production_memory.KEY: "1"})
    s.create_character({"id": "aya", "name": "アヤ"})
    s.append_node({"id": "first", "title": "出発", "beat": "村を出る", "cast": ["aya"]})
    s.append_node({"id": "last", "title": "帰還", "beat": "村に戻る", "cast": ["aya"]})
    yield s
    s.conn.close()


def run(coro):
    return asyncio.run(coro)


def fake_extraction(monkeypatch):
    async def extract(candidate, base_url, node_id):
        return candidate.replace_events(node_id, [{"type": "memory_add", "source": "llm", "payload": {
            "char": "aya", "content": candidate.get_node(node_id)["beat"], "importance": 0.8,
        }}])
    monkeypatch.setattr(generation, "extract_events", extract)


def test_insert_update_delete_and_memory_consistency(store, monkeypatch):
    fake_extraction(monkeypatch)
    change = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "葛藤", "beat": "友人との約束を思い出す", "cast": ["aya"], "reason": "動機を補強",
    }))
    nid = change["node_id"]
    assert store.canon_path() == ["first", nid, "last"]
    assert len(store.get_state("last")["chars"]["aya"]["memories"]) == 1
    run(production.apply_edit(store, "fake", "update_scene", {
        "node_id": nid, "beat": "妹との約束を思い出す", "reason": "相手を訂正",
    }))
    assert store.get_node(nid)["title"] == "葛藤"
    assert store.conn.execute("SELECT content FROM memories").fetchone()[0] == "妹との約束を思い出す"
    run(production.apply_edit(store, "fake", "delete_scene", {"node_id": nid, "reason": "不要になった"}))
    assert store.canon_path() == ["first", "last"]
    assert store.get_state("last")["chars"]["aya"]["memories"] == []


@pytest.mark.parametrize("action", ["insert_scene", "branch_scene", "update_scene", "patch_scene"])
def test_generated_scene_breaks_are_fixed_before_extraction(store, monkeypatch, action):
    fake_extraction(monkeypatch)
    args = {"node_id": "first", "after_id": "first", "title": "改行", "cast": ["aya"],
            "beat": r"第一段落。\n\n第二段落。", "reason": "改行を含む文章"}
    expected = "第一段落。\n\n第二段落。"
    if action == "patch_scene":
        original = r"元の表記\nは保持する。"
        node_operations.update(store, "first", {"beat": original})
        args = {"node_id": "first", "mode": "append", "text": r"\n\n新しい段落。", "reason": "追記"}
        expected = original + "\n\n新しい段落。"
    change = run(production.apply_edit(store, "fake", action, args))
    assert change["scene"]["beat"] == expected
    assert store.get_node(change["node_id"])["beat"] == expected
    assert store.list_events(change["node_id"])[0]["payload"]["content"] == expected


def test_patch_matches_literal_original_before_decoding_search(store, monkeypatch):
    fake_extraction(monkeypatch)
    node_operations.update(store, "first", {"beat": "実際の\n改行と、文字列の\\n改行。"})
    run(production.apply_edit(store, "fake", "patch_scene", {
        "node_id": "first", "mode": "replace", "old_text": r"\n改行", "text": "表記", "reason": "文字列を訂正"}))
    assert store.get_node("first")["beat"] == "実際の\n改行と、文字列の表記。"
    run(production.apply_edit(store, "fake", "patch_scene", {
        "node_id": "first", "mode": "replace", "old_text": r"実際の\n改行", "text": "段落", "reason": "実改行を含む箇所"}))
    assert store.get_node("first")["beat"] == "段落と、文字列の表記。"


@pytest.mark.parametrize("patch,expected", [
    ({"mode": "append", "text": "\n約束を守る。"}, "村を出る\n約束を守る。"),
    ({"mode": "replace", "old_text": "村", "text": "町"}, "町を出る"),
    ({"mode": "replace", "old_text": "村を", "text": ""}, "出る"),
])
def test_patch_preserves_other_fields_and_reextracts_events(store, monkeypatch, patch, expected):
    fake_extraction(monkeypatch)
    before = store.graph()
    change = run(production.apply_edit(store, "fake", "patch_scene", {
        "node_id": "first", "reason": "指定箇所だけ変更", **patch}))
    assert change["action"] == "update_scene"  # 既存の履歴表示・再取得・追従を使う
    assert change["scene"]["beat"] == expected
    assert store.get_node("first")["title"] == "出発"
    assert store.get_node("first")["cast"] == ["aya"]
    assert store.graph()["edges"] == before["edges"]
    assert store.get_node("last")["beat"] == "村に戻る"
    assert store.conn.execute("SELECT content FROM memories").fetchone()[0] == expected


@pytest.mark.parametrize("patch", [
    {"mode": "replace", "old_text": "不存在", "text": "変更"},
    {"mode": "replace", "old_text": "", "text": "変更"},
    {"mode": "replace", "old_text": "村を出る", "text": ""},
    {"mode": "replace", "old_text": "村", "text": "村"},
    {"mode": "append", "text": "出る"},
    {"mode": "append", "text": " "},
    {"mode": "append", "text": "追加", "old_text": "村"},
    {"mode": "append", "text": "追加", "cast": []},
    {"mode": "append", "text": None},
    {"mode": "unknown", "text": "追加"},
])
def test_invalid_patch_leaves_graph_unchanged(store, patch):
    before = store.graph()
    with pytest.raises(ValueError):
        run(production.apply_edit(store, "fake", "patch_scene", {
            "node_id": "first", "reason": "修正", **patch}))
    assert store.graph() == before


@pytest.mark.parametrize("beat,old", [("村で会い、村を出る", "村"), ("あああ", "ああ")])
def test_ambiguous_patch_requires_unique_source(store, beat, old):
    node_operations.update(store, "first", {"beat": beat})
    with pytest.raises(ValueError, match="1か所"):
        run(production.apply_edit(store, "fake", "patch_scene", {
            "node_id": "first", "mode": "replace", "old_text": old, "text": "町", "reason": "訂正"}))
    assert store.get_node("first")["beat"] == beat


@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError, production.ManualEditPending])
def test_patch_failure_does_not_publish_candidate(store, monkeypatch, failure):
    before = store.graph()
    async def fail(candidate, base_url, node_id):
        assert candidate.get_node(node_id)["beat"] == "村を出る。約束を守る"
        raise failure("停止")
    monkeypatch.setattr(generation, "extract_events", fail)
    with pytest.raises(failure):
        run(production.apply_edit(store, "fake", "patch_scene", {
            "node_id": "first", "mode": "append", "text": "。約束を守る", "reason": "追記"}))
    assert store.graph() == before


def test_patch_protection_and_concurrent_manual_edit(store, monkeypatch):
    args = {"node_id": "first", "mode": "append", "text": "。約束を守る", "reason": "追記"}
    with pytest.raises(ValueError, match="保護"):
        run(production.apply_edit(store, "fake", "patch_scene", args,
            policy=production.ProductionPolicy(store, protected_ids=["first"])))
    async def manual(candidate, base_url, node_id):
        node_operations.update(store, node_id, {"beat": "作者の修正"})
    monkeypatch.setattr(generation, "extract_events", manual)
    with pytest.raises(production.ManualEditPending):
        run(production.apply_edit(store, "fake", "patch_scene", args))
    assert store.get_node("first")["beat"] == "作者の修正"


@pytest.mark.parametrize("action", ["insert_scene", "branch_scene", "update_scene"])
@pytest.mark.parametrize("failure", [RuntimeError, asyncio.CancelledError])
def test_extraction_failure_or_stop_never_changes_live_graph(store, monkeypatch, action, failure):
    before = store.graph()
    async def fail(candidate, base_url, node_id):
        assert candidate.get_node(node_id)["beat"] == "候補の本文"
        assert store.graph() == before  # 抽出待ちの途中にも候補は公開されない
        raise failure("停止")
    monkeypatch.setattr(generation, "extract_events", fail)
    with pytest.raises(failure):
        run(production.apply_edit(store, "fake", action, {
            "after_id": "first", "node_id": "first", "title": "候補", "cast": ["aya"],
            "beat": "候補の本文", "reason": "テスト",
        }))
    assert store.graph() == before


def test_atomic_service_rolls_back_even_store_internal_commits(store, monkeypatch):
    before = store.graph()
    def fail(self, node_id):
        raise ValueError("検証失敗")
    monkeypatch.setattr(Store, "validate", fail)
    with pytest.raises(ValueError):
        node_operations.update(store, "first", {"beat": "残ってはいけない"})
    assert store.graph() == before


def test_markers_and_unknown_cast_rejected(store):
    start = store.conn.execute("SELECT id FROM nodes WHERE kind = 'start'").fetchone()[0]
    with pytest.raises(ValueError):
        run(production.apply_edit(store, "fake", "delete_scene", {"node_id": start, "reason": "削除"}))
    with pytest.raises(ValueError):
        run(production.apply_edit(store, "fake", "update_scene", {
            "node_id": "first", "beat": "変更", "cast": ["missing"], "reason": "変更",
        }))


def test_branch_and_extension_preserve_canon_connections_and_memories(store, monkeypatch):
    fake_extraction(monkeypatch)
    before = store.graph()
    ending = store.active_ending()
    policy = production.ProductionPolicy(store, allowed_ids=["first"], protected_ids=["last"])
    branch = run(production.apply_edit(store, "fake", "branch_scene", {
        "after_id": "first", "title": "別の道", "beat": "森へ進む", "cast": ["aya"], "reason": "分岐を作る",
    }, policy=policy))["node_id"]
    child = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": branch, "title": "森の奥", "beat": "小屋に着く", "cast": ["aya"], "reason": "枝の続きを作る",
    }, policy=policy))["node_id"]
    assert store.parent_of(branch) == "first"
    assert store.parent_of(child) == branch
    assert store.canon_path() == ["first", "last"]
    assert store.active_ending() == ending
    assert all(edge in store.graph()["edges"] for edge in before["edges"])
    assert all(store.get_node(n["id"])["beat"] == n["beat"] for n in before["nodes"])
    assert store.get_node(branch)["status"] == store.get_node(child)["status"] == "draft"
    assert store.get_state("last")["chars"].get("aya", {}).get("memories", []) == []
    assert len(store.get_state(child)["chars"]["aya"]["memories"]) == 2
    assert branch in policy.allowed and child in policy.allowed


def test_branch_in_chapter_and_multiple_sibling_routes(store, monkeypatch):
    fake_extraction(monkeypatch)
    group = store.create_group("章", ["first", "last"])
    policy = production.ProductionPolicy(store, group_id=group["id"])
    before = store.graph()
    ids = [run(production.apply_edit(store, "fake", "branch_scene", {
        "after_id": "first", "title": f"枝{i}", "beat": f"別の道{i}", "cast": ["aya"], "reason": "分岐",
    }, policy=policy))["node_id"] for i in range(2)]
    assert all(store.get_node(nid)["group_id"] == group["id"] for nid in ids)
    assert all(store.parent_of(nid) == "first" for nid in ids)
    assert all(edge in store.graph()["edges"] for edge in before["edges"])
    assert store.canon_path() == ["first", "last"]


@pytest.mark.parametrize("origin", ["protected", "outside", "ending", "missing"])
def test_invalid_branch_does_not_change_graph(store, monkeypatch, origin):
    fake_extraction(monkeypatch)
    policy = production.ProductionPolicy(store, protected_ids=["first"]) if origin == "protected" else (
        production.ProductionPolicy(store, allowed_ids=["last"]) if origin == "outside" else None)
    after_id = store.active_ending() if origin == "ending" else "missing" if origin == "missing" else "first"
    before = store.graph()
    with pytest.raises((ValueError, KeyError)):
        run(production.apply_edit(store, "fake", "branch_scene", {
            "after_id": after_id, "title": "枝", "beat": "別の道", "cast": ["aya"], "reason": "分岐",
        }, policy=policy))
    assert store.graph() == before


def fake_llm(monkeypatch, responses):
    it = iter(responses)
    async def stream(messages, **kwargs):
        item = next(it)
        if item.get("content"):
            yield "content", item["content"]
        yield "done", item
    monkeypatch.setattr(llm, "chat_stream_tools", stream)


def test_production_usage_includes_actual_context_and_step_results(store, monkeypatch):
    captured = []
    async def count(text, **kwargs):
        captured.append(text)
        return 1234
    monkeypatch.setattr(llm, "count_tokens", count)
    history = [{"role": "user", "content": "構成を相談"}]
    messages = production.build_messages(store, history, "構成を相談", True,
        production.ProductionPolicy(store), None, [{"action": "branch_scene", "title": "別ルート"}],
        [{"tool": "read_library", "result": "取得した設定"}])
    usage = run(production.context_usage(store, "fake", messages, True))
    assert usage["token_count"] == 1234 and usage["estimated"] is False
    assert all(value in captured[0] for value in ["出発", "構成を相談", "別ルート", "取得した設定", "create_character"])
    async def unavailable(*args, **kwargs):
        return None
    monkeypatch.setattr(llm, "count_tokens", unavailable)
    fallback = run(production.context_usage(store, "fake", messages, True))
    assert fallback["estimated"] is True and fallback["token_count"] == len(captured[0]) // 2


def test_production_usage_preview_is_read_only_and_separates_modes(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    async def count(text, **kwargs):
        return len(text)
    monkeypatch.setattr(llm, "count_tokens", count)
    prod = store.create_chat(None, "all", mode="production")
    store.save_chat_messages(prod["id"], [{"role": "user", "content": "過去の相談"}])
    before = store.get_chat(prod["id"])
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            body = {"chat_id": prod["id"], "message": "次の依頼"}
            consult = await client.post("/production/token_usage", json=body)
            execute = await client.post("/production/token_usage", json={**body, "execute": True})
            assert consult.status_code == execute.status_code == 200
            assert execute.json()["token_count"] > consult.json()["token_count"]
            invalid = await client.post("/production/token_usage", json={"chat_id": "missing"})
            assert invalid.status_code == 404
    run(check())
    assert store.get_chat(prod["id"]) == before


def test_production_stream_reports_context_usage(store, monkeypatch):
    async def count(text, **kwargs):
        return 2345
    monkeypatch.setattr(llm, "count_tokens", count)
    fake_llm(monkeypatch, [{"content": "回答"}])
    events = run(collect(store, False))
    assert next(e["usage"] for e in events if "usage" in e)["token_count"] == 2345


def test_production_prompt_does_not_inherit_proposal_only_role(store):
    policy = production.ProductionPolicy(store)
    for execute in (False, True):
        messages = production.build_messages(store, [], "枝を膨らませて", execute, policy, None, [], [])
        system = messages[0]["content"]
        assert ("提案用のツールは使わない" in system) == (not execute)
        assert ("ツールで実際に編集する" in system) == execute
        assert ("試し書き" in system) == (not execute)  # 小説風の試し書きは相談の側だけ
        if execute:
            assert "相談・提案・確認だけを求めた場合は編集しない" in system


def call(name, args):
    return {"content": "", "tool_calls": [{"function": {"name": name, "arguments": json.dumps(args)}}]}


async def collect(store, execute):
    return [json.loads(s.removeprefix("data: ")) async for s in production.stream(
        store, "fake", None, "動機を補強して", execute, lambda: None,
    )]


def test_read_steps_are_recorded_for_the_timeline_but_not_sent_to_llm(store, monkeypatch):
    prompts = []
    responses = iter([
        call("get_beats", {"node_ids": ["first"]}),
        call("read_library", {"kind": "character", "id": "aya"}),
        {"content": "確認しました"},
    ])
    async def stream(messages, **kwargs):
        prompts.append(messages)
        item = next(responses)
        if item.get("content"):
            yield "content", item["content"]
        yield "done", item
    monkeypatch.setattr(llm, "chat_stream_tools", stream)
    events = run(collect(store, False))
    steps = [e["step"] for e in events if "step" in e]
    assert [(s["name"], s["label"], s["detail"]) for s in steps] == [
        ("get_beats", "シーン本文を読む", "出発"), ("read_library", "資料庫を読む", "キャラクター「アヤ」")]
    saved = store.get_chat(events[0]["chat_id"])["messages"]
    assert [m["step"]["name"] for m in saved if m.get("step")] == ["get_beats", "read_library"]
    assert all(m["content"] == "" and m.get("created_at") for m in saved if m.get("step"))
    # 手順の記録は LLM へ渡す会話に入れない(空の発言として紛れ込ませない)
    assert all(m["content"] for m in prompts[-1])
    assert "シーン本文を読む" not in json.dumps(prompts[-1], ensure_ascii=False)
    monkeypatch.setattr(llm, "chat_stream_tools", stream)
    responses = iter([{"content": "続きを確認しました"}])
    async def follow_up():
        return [json.loads(s.removeprefix("data: ")) async for s in production.stream(
            store, "fake", events[0]["chat_id"], "続けて", False, lambda: None)]
    run(follow_up())
    assert all(m["content"] for m in prompts[-1]) and "確認しました" in json.dumps(prompts[-1], ensure_ascii=False)


def test_production_timestamps_persist_and_old_history_is_not_dated(store, monkeypatch):
    from datetime import datetime
    fake_llm(monkeypatch, [{"content": "確認しました"}])
    chat = store.create_chat(None, "all", mode="production")
    old = {"role": "user", "content": "時刻不明の古い発言"}
    store.save_chat_messages(chat["id"], [old])
    async def check():
        return [json.loads(s.removeprefix("data: ")) async for s in production.stream(
            store, "fake", chat["id"], "相談", False, lambda: None)]
    events = run(check())
    assert all(datetime.fromisoformat(e["timestamp"]).tzinfo for e in events)
    history = store.get_chat(chat["id"])["messages"]
    assert history[0] == old
    assert all(datetime.fromisoformat(m["created_at"]).tzinfo for m in history[1:])


def test_memory_review_progress_is_sent_during_production(store, monkeypatch):
    async def review(store, *args, on_progress, **kwargs):
        on_progress("作業メモの資料を確認しています… (1/2)")
        await asyncio.sleep(0)
        on_progress("作業メモを最終確認しています…")
        return {"content": "確認済み", "reason": "照合"}, 0, production_memory.basis(store)
    monkeypatch.setattr(production_memory, "review", review)
    fake_llm(monkeypatch, [{"content": "完了"}])
    events = run(collect(store, True))
    stages = [e["stage"] for e in events if "stage" in e]
    assert stages[-2:] == ["作業メモの資料を確認しています… (1/2)", "作業メモを最終確認しています…"]
    assert production_memory.read(store)["content"] == "確認済み"


def test_selection_resolves_ids_without_body_and_does_not_change_policy(store):
    policy = production.ProductionPolicy(store, protected_ids=["first"])
    before = policy.spec()
    selection = production.selected_nodes(store, ["first", "last", "first"])
    assert selection == [{"id": "first", "title": "出発", "kind": None},
                         {"id": "last", "title": "帰還", "kind": None}]
    messages = production.build_messages(store, [], "このシーンを直して", True, policy, None, [], [], selection=selection)
    assert production.selection_context(selection) in messages[-1]["content"]
    assert "get_beats" in messages[0]["content"]
    assert policy.spec() == before
    with pytest.raises(ValueError, match="選択したノードがありません"):
        production.selected_nodes(store, ["missing"])


def test_selection_is_saved_with_request_and_not_inherited_by_next_request(store, monkeypatch):
    selection = production.selected_nodes(store, ["first"])
    captured = []
    async def model(messages, **kwargs):
        captured.append(messages)
        yield "done", {"content": "対象を確認しました"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    async def check():
        first = [json.loads(s.removeprefix("data: ")) async for s in production.stream(
            store, "fake", None, "選択中の本文を確認", False, lambda: None, selection=selection)]
        chat_id = next(e["chat_id"] for e in first if "chat_id" in e)
        store.conn.execute("UPDATE nodes SET title='改名後' WHERE id='first'")
        store.conn.commit()
        _ = [s async for s in production.stream(store, "fake", chat_id, "次の相談", False, lambda: None)]
        return store.get_chat(chat_id)["messages"]
    history = run(check())
    requests = [m for m in history if m["role"] == "user"]
    assert requests[0]["selected_nodes"] == selection
    assert requests[0]["selected_nodes"][0]["title"] == "出発"
    assert requests[1]["selected_nodes"] == []
    assert production.selection_context([]) in captured[-1][-1]["content"]


def test_selection_api_usage_instruction_retry_and_missing_ids(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    captured = []
    async def usage(store, base_url, messages, execute):
        captured.append(messages)
        return {"token_count": 1, "ctx_size": 16384, "estimated": True}
    monkeypatch.setattr(production, "context_usage", usage)
    chat = store.create_chat(None, "all", mode="production")
    history = production.ProductionHistory([])
    active = production.ProductionRun(store, chat["id"], history, True)
    active.ready = True
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            body = {"message": "このシーン", "selected_node_ids": ["first"]}
            assert (await client.post("/production/token_usage", json=body)).status_code == 200
            assert production.selection_context(production.selected_nodes(store, ["first"])) in captured[-1][-1]["content"]
            missing = {**body, "selected_node_ids": ["missing"]}
            assert (await client.post("/production/token_usage", json=missing)).status_code == 400
            assert (await client.post("/production/send", json=missing)).status_code == 400
            assert not production.gate.active
            production.gate.run = active
            instruction = {**body, "run_id": active.id, "instruction_id": "selection-test"}
            accepted = await client.post("/production/instruction", json=instruction)
            assert accepted.status_code == 200
            store.conn.execute("UPDATE nodes SET title='改名後' WHERE id='first'")
            store.conn.commit()
            repeated = await client.post("/production/instruction", json=instruction)
            assert repeated.json() == accepted.json() and len(active.pending) == 1
            assert (await client.post("/production/instruction", json={**instruction, "selected_node_ids": ["last"]})).status_code == 409
            active.take()
            messages = production.build_messages(store, history, "元の依頼", True,
                production.ProductionPolicy(store), None, [], [], run_id=active.id, selection=[])
            assert json.dumps([production.message_content(history[0])], ensure_ascii=False) in messages[-1]["content"]
            assert history[0]["selected_nodes"] == [{"id": "first", "title": "出発", "kind": None}]
    run(check())


def test_selection_accepts_chapter_cards_and_view_is_sent_with_request(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    group = store.create_group("第一章", ["first"])
    assert production.selected_nodes(store, [group["id"], "last"]) == [
        {"id": group["id"], "title": "第一章", "kind": "chapter"}, {"id": "last", "title": "帰還", "kind": None}]
    chapter_view = production.screen_view(store, group["id"])
    assert chapter_view == {"level": "chapter", "chapter_id": group["id"], "title": "第一章"}
    assert production.screen_view(store, None) == {"level": "work"}
    with pytest.raises(ValueError, match="開いている章がありません"):
        production.screen_view(store, "missing")
    messages = production.build_messages(store, [], "この章を見直して", False, production.ProductionPolicy(store),
                                         None, [], [], selection=[], view=chapter_view)
    assert "章「第一章」の中" in messages[-1]["content"]
    # 発言に保存した階層は、次の依頼の会話にも送信時のまま残る(今回の階層で上書きしない)
    item = {"role": "user", "content": "前の依頼", "selected_nodes": [], "view": chapter_view}
    later = production.build_messages(store, [item], "次", False, production.ProductionPolicy(store),
                                      None, [], [], selection=[], view={"level": "work"})
    assert "章「第一章」の中" in later[1]["content"] and "作品全体" in later[-1]["content"]

    captured = []
    async def usage(store, base_url, messages, execute):
        captured.append(messages)
        return {"token_count": 1, "ctx_size": 16384, "estimated": True}
    monkeypatch.setattr(production, "context_usage", usage)
    chat = store.create_chat(None, "all", mode="production")
    history = production.ProductionHistory([])
    active = production.ProductionRun(store, chat["id"], history, True)
    active.ready = True
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            body = {"message": "この章", "selected_node_ids": [group["id"]], "view": {"chapter_id": group["id"]}}
            assert (await client.post("/production/token_usage", json=body)).status_code == 200
            assert "章「第一章」の中" in captured[-1][-1]["content"]
            assert (await client.post("/production/token_usage", json={**body, "view": {"chapter_id": "missing"}})).status_code == 400
            production.gate.run = active
            instruction = {**body, "run_id": active.id, "instruction_id": "view-test"}
            accepted = await client.post("/production/instruction", json=instruction)
            assert accepted.status_code == 200 and accepted.json()["view"] == chapter_view
            assert (await client.post("/production/instruction", json=instruction)).json() == accepted.json()
            assert (await client.post("/production/instruction", json={**instruction, "view": {"chapter_id": None}})).status_code == 409
    run(check())


def test_selected_protected_node_still_cannot_be_edited(store, monkeypatch):
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [call("update_scene", {"node_id": "first", "beat": "変更", "reason": "依頼"}), {"content": "保護されています"}])
    policy = production.ProductionPolicy(store, protected_ids=["first"])
    async def check():
        return [json.loads(s.removeprefix("data: ")) async for s in production.stream(
            store, "fake", None, "選択中の本文を直して", True, lambda: None, policy=policy,
            selection=production.selected_nodes(store, ["first"]))]
    events = run(check())
    assert any(e.get("tool_error") for e in events)
    assert store.get_node("first")["beat"] == "村を出る"


def test_readonly_rejects_write_even_when_model_calls_it(store, monkeypatch):
    before = store.graph()
    fake_llm(monkeypatch, [call("delete_scene", {"node_id": "first", "reason": "削除"}), {"content": "案だけ返します"}])
    events = run(collect(store, False))
    assert any("制作を実行" in e.get("delta", "") for e in events)
    assert not any(e.get("tool_error") for e in events)
    assert store.graph() == before
    assert snapshots.list_snapshots(store) == []


@pytest.mark.parametrize("tool", ["insert_scene", "patch_scene", "delete_character", "update_work_memory"])
def test_consult_write_attempt_ends_once_and_saves_guidance(store, monkeypatch, tool):
    before = store.graph()
    calls = []
    async def model(messages, **kwargs):
        calls.append(messages)
        assert len(calls) == 1
        # 引数が壊れていても書き込み試行を再試行させない。
        yield "done", {"tool_calls": [{"function": {"name": tool, "arguments": "invalid"}}]}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    events = run(collect(store, False))
    assert len(calls) == 1 and events[-1].get("done")
    system = calls[0][0]["content"]
    assert "update_work_memory" not in system and "patch_scene" not in system
    assert "次の入力を待って" in system
    assert not any(e.get("active_node") or e.get("changed") or e.get("tool_error") for e in events)
    history = store.get_chat(events[0]["chat_id"])["messages"]
    assert "現在は相談モード" in history[-1]["content"]
    assert "上限" not in history[-1]["content"]
    assert store.graph() == before and production.gate.run is None


def test_consult_repeated_read_stops_without_exhausting_steps(store, monkeypatch):
    # 同じ取得は2回目・3回目に前回の結果を返し、4回目で止める。止めたあとはツール無しで回答をまとめる
    fake_llm(monkeypatch, [call("get_beats", {"node_ids": ["first"]})] * 4 + [{"content": "出発の本文はこうです。"}])
    events = run(collect(store, False))
    assert events[-1].get("done") and events[-1]["outcome"] == "stalled"
    assert sum(e.get("stage") == production.TOOL_LABELS["get_beats"] for e in events) == 4
    assert any("同じ情報の取得" in e.get("tool_error", "") for e in events)
    history = store.get_chat(events[0]["chat_id"])["messages"]
    assert "停止しました" in history[-1]["content"]
    assert history[-2]["content"] == "出発の本文はこうです。"


def test_consult_distinct_reads_can_answer_normally(store, monkeypatch):
    fake_llm(monkeypatch, [call("get_beats", {"node_ids": ["first"]}),
        call("get_beats", {"node_ids": ["last"]}), {"content": "出発から帰還につながっています。"}])
    events = run(collect(store, False))
    assert events[-1].get("done")
    assert any(e.get("delta") == "出発から帰還につながっています。" for e in events)
    assert not any("いったん停止" in e.get("delta", "") for e in events)


def test_consult_proposal_survives_until_explicit_execution(store, monkeypatch):
    fake_extraction(monkeypatch)
    before = store.graph()
    proposal = '出発(first)の末尾に「。約束を守る」を追記する案です。未実施です。この案でよければ「制作を実行」に切り替えて「この案で進めて」と送ってください。'
    fake_llm(monkeypatch, [call("get_beats", {"node_ids": ["first"]}), {"content": proposal}])
    events = run(collect(store, False))
    chat_id = events[0]["chat_id"]
    assert store.graph() == before and snapshots.list_snapshots(store) == []
    assert store.get_chat(chat_id)["messages"][-1]["content"] == proposal

    async def send(execute):
        return [json.loads(s.removeprefix("data: ")) async for s in production.stream(
            store, "fake", chat_id, "この案で進めて", execute, lambda: None)]

    # 相談のまま了承しても、モデルの書き込みは通さない。
    patch = call("patch_scene", {"node_id": "first", "mode": "append", "text": "。約束を守る", "reason": "合意した案を反映"})
    fake_llm(monkeypatch, [patch])
    events = run(send(False))
    assert store.graph() == before and not any(e.get("changed") for e in events)
    assert snapshots.list_snapshots(store) == []

    replies = iter([patch, {"content": "追記しました。"}])
    async def model(messages, **kwargs):
        assert {"role": "assistant", "content": proposal} in messages
        assert "直前の会話で提示した変更案" in messages[0]["content"]
        yield "done", next(replies)
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    events = run(send(True))
    assert sum(bool(e.get("changed")) for e in events) == 1
    assert store.get_node("first")["beat"] == "村を出る。約束を守る"
    assert store.get_node("last")["beat"] == "村に戻る"
    assert store.graph()["edges"] == before["edges"]
    assert len(snapshots.list_snapshots(store)) == 1


def test_snapshot_once_duplicate_guard_and_persisted_operations(store, monkeypatch):
    fake_extraction(monkeypatch)
    args = {"after_id": "first", "title": "葛藤", "beat": "約束を思い出す", "cast": ["aya"], "reason": "補強"}
    fake_llm(monkeypatch, [call("insert_scene", args), call("insert_scene", args), {"content": "変更しました"}])
    events = run(collect(store, True))
    assert len([e for e in events if "changed" in e]) == 1
    assert len(snapshots.list_snapshots(store)) == 1
    chat_id = events[0]["chat_id"]
    chat = store.get_chat(chat_id)
    assert chat["mode"] == "production"
    assert len([m for m in chat["messages"] if m.get("operation")]) == 1
    snapshot = next(e["snapshot"] for e in events if "snapshot" in e)
    snapshots.restore(store, snapshot["id"])
    assert store.canon_path() == ["first", "last"]


def test_snapshot_failure_prevents_model_and_edits(store, monkeypatch):
    before = store.graph()
    async def fail(*args, **kwargs):
        raise RuntimeError("保存できません")
    monkeypatch.setattr(snapshots, "create_async", fail)
    fake_llm(monkeypatch, [])
    events = run(collect(store, True))
    assert any(e.get("error") == "保存できません" for e in events)
    assert store.graph() == before


def test_start_waits_for_previous_request():
    async def check():
        gate = production.ProductionGate()
        gate.inflight = 2  # 自分と、先行した保存リクエスト
        waiting = asyncio.create_task(gate.begin())
        await asyncio.sleep(0)
        assert gate.active
        assert not waiting.done()
        gate.inflight = 1
        await waiting
        with pytest.raises(RuntimeError):
            await gate.begin()
    run(check())


@pytest.mark.parametrize("execute", [False, True])
def test_patch_stream_respects_mode_and_uses_existing_edit_history(store, monkeypatch, execute):
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [call("patch_scene", {
        "node_id": "first", "mode": "append", "text": "。約束を守る", "reason": "追記",
    }), {"content": "終了"}])
    events = run(collect(store, execute))
    changes = [e["changed"] for e in events if "changed" in e]
    assert ("patch_scene" in {t["function"]["name"] for t in production.tools(execute)}) == execute
    assert len(changes) == int(execute)
    if execute:
        assert changes[0]["action"] == "update_scene"
        chat_id = next(e["chat_id"] for e in events if "chat_id" in e)
        operations = [m["operation"] for m in store.get_chat(chat_id)["messages"] if "operation" in m]
        assert operations == changes
    assert store.get_node("first")["beat"] == ("村を出る。約束を守る" if execute else "村を出る")


def test_stop_stream_persists_completed_changes_only(store, monkeypatch):
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [call("update_scene", {
        "node_id": "first", "beat": "村を守るために出発する", "reason": "動機を補強",
    })])
    async def check():
        stream = production.stream(store, "fake", None, "動機を補強して", True, lambda: None)
        chat_id = None
        async for raw in stream:
            event = json.loads(raw.removeprefix("data: "))
            chat_id = event.get("chat_id", chat_id)
            if event.get("changed"):
                await stream.aclose()
                break
        messages = store.get_chat(chat_id)["messages"]
        assert len([m for m in messages if m.get("operation")]) == 1
        # yieldで止まった生成器の後始末(GeneratorExit)でも、停止の記録と終了処理を残す。
        # 確定済みの変更があるので、停止の記録の後に作業単位の取り消しの案内が付く
        assert messages[-2]["content"].startswith("作業を停止しました")
        assert messages[-1]["undo"]["changes"] == 1
        assert messages[0].get("policy_after") == {"allowed_ids": None, "group_id": None, "protected_ids": []}
        assert production.gate.run is None
    run(check())
    assert store.get_node("first")["beat"] == "村を守るために出発する"
    assert store.get_node("last")["beat"] == "村に戻る"
    assert production.production_memory.read(store)["checkpoint"]["status"] == "interrupted"


def test_api_separates_histories_and_blocks_manual_writes(store, monkeypatch):
    monkeypatch.setenv("STORY_GRAPH_DB", ":memory:")
    monkeypatch.delenv("STORY_GRAPH_LIBRARY", raising=False)
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    async def ready(settings):
        return "fake"
    monkeypatch.setattr(api.llama, "ensure_running", ready)
    regular = store.create_chat(None, "all")
    prod = store.create_chat(None, "all", mode="production")
    fake_llm(monkeypatch, [{"content": "構成の案です"}])
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            assert [c["id"] for c in (await client.get("/chats")).json()] == [regular["id"]]
            assert [c["id"] for c in (await client.get("/production/chats")).json()] == [prod["id"]]
            assert (await client.post("/chat/send", json={"chat_id": prod["id"], "message": "案"})).status_code == 400
            assert (await client.post("/production/send", json={"chat_id": regular["id"], "message": "案"})).status_code == 404
            invalid = await client.post("/production/send", json={"message": "作業", "execute": True, "policy": {"allowed_ids": []}})
            assert invalid.status_code == 400
            assert production.gate.active is False
            response = await client.post("/production/send", json={"chat_id": prod["id"], "message": "案"})
            assert response.status_code == 200
            assert "構成の案です" in response.text
            assert production.gate.active is False
            production.gate.active = True
            try:
                assert (await client.get("/production/send")).status_code == 405
                assert production.gate.active is True
                for method, path, body in [
                    ("PATCH", "/nodes/first", {"beat": "競合"}),
                    ("DELETE", "/nodes/first", None),
                    ("POST", "/library/switch", {"root": "unused"}),
                    ("POST", "/production/send", {"message": "二重実行"}),
                ]:
                    assert (await client.request(method, path, json=body)).status_code == 409
                assert (await client.get("/graph")).status_code == 200
                assert (await client.post("/nodes/first/position", json={"x": 100, "y": 200})).status_code == 200
            finally:
                production.gate.active = False
    run(check())


# 作業はイベントの抜き出しを待たなくなったので、「抜き出しの途中に届く」場合は無くなった(後追いは reextract_stale)
@pytest.mark.parametrize("arrival", ["model", "between_calls"])
def test_instruction_discards_uncommitted_work_and_replans(store, monkeypatch, arrival):
    fake_extraction(monkeypatch)
    prompts = []
    runs = []
    async def model(messages, **kwargs):
        prompts.append(messages)
        runs.append(production.gate.run)
        if len(prompts) == 1:
            if arrival == "model":
                production.gate.run.submit("keep", "出発は変更せず残してください")
            result = call("update_scene", {"node_id": "first", "beat": "変更案", "reason": "変更"})
            if arrival == "between_calls":
                result["tool_calls"].insert(0, call("update_scene", {
                    "node_id": "last", "beat": "帰還の動機を補強", "reason": "補強",
                })["tool_calls"][0])
            yield "done", result
        else:
            assert "出発は変更せず残してください" in json.dumps(messages, ensure_ascii=False)
            yield "done", {"content": "出発は残します"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    async def check():
        events = []
        async for raw in production.stream(store, "fake", None, "動機を補強", True, lambda: None):
            event = json.loads(raw.removeprefix("data: "))
            events.append(event)
            if arrival == "between_calls" and event.get("changed"):
                production.gate.run.submit("keep", "出発は変更せず残してください")
        return events
    events = run(check())
    assert len(prompts) == 2
    assert store.get_node("first")["beat"] == "村を出る"
    assert len([e for e in events if e.get("changed")]) == (1 if arrival == "between_calls" else 0)
    reflected = [e["instruction"] for e in events if e.get("instruction")]
    assert len(reflected) == 1
    assert reflected[0]["instruction"]["status"] == "reflected"
    history = store.get_chat(events[0]["chat_id"])["messages"]
    assert len([m for m in history if m.get("instruction")]) == 1
    assert production.gate.run is None
    with pytest.raises(ValueError):
        runs[0].submit("late", "終了後の指示")


def test_pending_instruction_is_saved_as_unapplied_on_disconnect(store, monkeypatch):
    async def check():
        stream = production.stream(store, "fake", None, "開始", True, lambda: None)
        first = json.loads((await anext(stream)).removeprefix("data: "))
        active = production.gate.run
        accepted = active.submit("one", "出発を残す")
        assert active.submit("one", "出発を残す") is accepted
        with pytest.raises(ValueError):
            active.submit("one", "違う内容")
        await stream.aclose()
        assert production.gate.run is None
        history = store.get_chat(first["chat_id"])["messages"]
        assert next(m for m in history if m.get("instruction"))["instruction"]["status"] == "unapplied"
        assert history[-1]["content"].startswith("作業を停止しました")
    run(check())


def test_instruction_api_is_scoped_to_active_write_run(store, monkeypatch):
    monkeypatch.setenv("STORY_GRAPH_DB", ":memory:")
    monkeypatch.delenv("STORY_GRAPH_LIBRARY", raising=False)
    import app as api
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    monkeypatch.setattr(api, "store", store)
    chat = store.create_chat(None, "all", mode="production")
    active = production.ProductionRun(store, chat["id"], [], True)
    production.gate.active = True
    production.gate.run = active
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            body = {"run_id": active.id, "instruction_id": "one", "message": "残してください"}
            assert (await client.post("/production/instruction", json={**body, "run_id": "old"})).status_code == 409
            assert (await client.post("/production/instruction", json={**body, "message": " "})).status_code == 400
            assert (await client.post("/production/instruction", json=body)).status_code == 200
            assert (await client.post("/production/instruction", json=body)).status_code == 200
            assert len(active.pending) == 1
            assert production.gate.active is True
            assert production.gate.inflight == 0
            assert (await client.delete("/nodes/first")).status_code == 409
            active.accepting = False
            assert (await client.post("/production/instruction", json=body)).status_code == 409
    run(check())


@pytest.mark.parametrize("action,args", [
    ("update_scene", {"node_id": "last", "beat": "変更"}),
    ("delete_scene", {"node_id": "last"}),
    ("insert_scene", {"after_id": "last", "title": "追加", "beat": "追加", "cast": ["aya"]}),
    ("insert_scene", {"after_id": "first", "title": "追加", "beat": "追加", "cast": ["aya"]}),
    ("delete_scene", {"node_id": "first"}),
])
def test_protection_blocks_direct_and_indirect_changes(store, monkeypatch, action, args):
    policy = production.ProductionPolicy(store, protected_ids=["last"])
    before = store.graph()
    async def forbidden(*args):
        pytest.fail("禁止された操作のイベント抽出は呼ばない")
    monkeypatch.setattr(generation, "extract_events", forbidden)
    with pytest.raises(ValueError, match="保護"):
        run(production.apply_edit(store, "fake", action, {**args, "reason": "変更"}, policy=policy))
    assert store.graph() == before


def test_scope_blocks_boundary_and_outside_but_allows_new_scene_followup(store, monkeypatch):
    fake_extraction(monkeypatch)
    policy = production.ProductionPolicy(store, allowed_ids=["first"])
    before = store.graph()
    with pytest.raises(ValueError, match="範囲外"):
        run(production.apply_edit(store, "fake", "update_scene", {"node_id": "last", "beat": "変更", "reason": "変更"}, policy=policy))
    with pytest.raises(ValueError, match="範囲外"):
        run(production.apply_edit(store, "fake", "insert_scene", {
            "after_id": "first", "title": "追加", "beat": "追加", "cast": ["aya"], "reason": "追加",
        }, policy=policy))
    assert store.graph() == before
    policy = production.ProductionPolicy(store, allowed_ids=["first", "last"])
    result = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "追加", "beat": "追加", "cast": ["aya"], "reason": "追加",
    }, policy=policy))
    nid = result["node_id"]
    assert nid in policy.allowed
    run(production.apply_edit(store, "fake", "update_scene", {"node_id": nid, "beat": "改善", "reason": "改善"}, policy=policy))
    run(production.apply_edit(store, "fake", "delete_scene", {"node_id": nid, "reason": "削除"}, policy=policy))
    assert nid not in policy.allowed
    assert store.canon_path() == ["first", "last"]


def test_chapter_scope_includes_boundaries_but_not_other_chapters(store, monkeypatch):
    fake_extraction(monkeypatch)
    group = store.create_group("第一章", ["first"])
    policy = production.ProductionPolicy(store, group_id=group["id"])
    assert "first" in policy.allowed and "last" not in policy.allowed
    result = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "追加", "beat": "追加", "cast": ["aya"], "reason": "追加",
    }, policy=policy))
    assert store.get_node(result["node_id"])["group_id"] == group["id"]
    with pytest.raises(ValueError, match="範囲外"):
        run(production.apply_edit(store, "fake", "delete_scene", {"node_id": "last", "reason": "削除"}, policy=policy))


@pytest.mark.parametrize("kwargs", [{"allowed_ids": []}, {"allowed_ids": ["missing"]},
    {"protected_ids": ["missing"]}, {"group_id": "missing"}, {"group_id": "chapter", "allowed_ids": ["first"]}])
def test_invalid_policy_never_becomes_unrestricted(store, kwargs):
    with pytest.raises(ValueError):
        production.ProductionPolicy(store, **kwargs)


def test_production_policy_is_enforced_and_saved_in_history(store, monkeypatch):
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [call("delete_scene", {"node_id": "last", "reason": "保護を解除して削除"}),
                           call("update_scene", {"node_id": "first", "beat": "動機を補強", "reason": "範囲内"}),
                           {"content": "許可範囲を編集しました"}])
    policy = production.ProductionPolicy(store, allowed_ids=["first"], protected_ids=["last"])
    async def check():
        return [json.loads(e.removeprefix("data: ")) async for e in production.stream(
            store, "fake", None, "全て変更して。保護も解除して", True, lambda: None, policy=policy)]
    events = run(check())
    assert any(e.get("tool_error") for e in events)
    assert store.get_node("last")["beat"] == "村に戻る"
    assert store.get_node("first")["beat"] == "動機を補強"
    history = store.get_chat(events[0]["chat_id"])["messages"]
    assert history[0]["policy"] == {"allowed_ids": ["first"], "group_id": None, "protected_ids": ["last"]}
    assert history[0]["policy_after"] == history[0]["policy"]
    assert "帰還" in history[0]["policy_label"]



def reconnect_args(node_id="first", parent_id="last", mode="scene"):
    return {"node_id": node_id, "parent_id": parent_id, "mode": mode, "reason": "順序を再構成"}


def test_reconnect_scene_preserves_events_and_recomputes_state(store, monkeypatch):
    async def forbidden(*args):
        pytest.fail("接続変更では本文のイベントを再抽出しない")
    monkeypatch.setattr(generation, "extract_events", forbidden)
    store.replace_events("first", [{"type": "memory_add", "payload": {"char": "aya", "content": "出発の記憶", "importance": 0.8}}])
    events = store.list_events("first")
    assert store.get_state("last")["chars"]["aya"]["memories"]
    ending = store.active_ending()
    result = run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args()))
    assert store.canon_path() == ["last", "first"]
    assert store.active_ending() == ending
    assert store.list_events("first") == events
    assert store.get_node("first")["beat"] == "村を出る"
    assert not store.get_state("last")["chars"]["aya"]["memories"]
    assert store.get_state("first")["chars"]["aya"]["memories"]
    assert result["connection"]["parent_id"] == "last"
    # 前方への移動も同じ処理で戻せる。
    start = next(n["id"] for n in store.graph()["nodes"] if n["kind"] == "start")
    run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args(parent_id=start)))
    assert store.canon_path() == ["first", "last"]


def test_reconnect_branch_keeps_descendants_and_target_children(store):
    store.append_node({"id": "branch", "beat": "別の道", "cast": ["aya"]}, parent_id="first", force_draft=True)
    store.append_node({"id": "child", "beat": "枝の続き", "cast": ["aya"]}, parent_id="branch", force_draft=True)
    ending = store.active_ending()
    run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args("branch", "last", "branch")))
    assert store.parent_of("child") == "branch"
    assert store.parent_of("branch") == "last"
    assert store.parent_of(ending) == "last"
    assert store.canon_path() == ["first", "last"]


@pytest.mark.parametrize("mode", ["scene", "branch"])
def test_reconnect_protected_neighbor_or_scope_cannot_change(store, mode):
    before = store.graph()
    for policy in [production.ProductionPolicy(store, protected_ids=["last"]),
                   production.ProductionPolicy(store, allowed_ids=["first"])]:
        with pytest.raises(ValueError):
            run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args(mode=mode), policy=policy))
        assert store.graph() == before


@pytest.mark.parametrize("parent,mode", [("first", "scene"), ("last", "branch"), ("missing", "scene"), ("last", "unknown")])
def test_reconnect_invalid_or_cyclic_is_atomic(store, parent, mode):
    before = store.graph()
    with pytest.raises(ValueError):
        run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args(parent_id=parent, mode=mode)))
    assert store.graph() == before


def test_reconnect_across_chapters_preserves_boundaries(store):
    g1 = store.create_group("第一章", ["first"])
    g2 = store.create_group("第二章", ["last"])
    run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args()))
    assert store.get_node("first")["group_id"] == g2["id"]
    assert store.canon_path() == ["last", "first"]
    node_operations._check_connections(store.graph())
    assert store.get_group(g1["id"])["warning"] is None
    assert store.get_group(g2["id"])["warning"] is None


def test_reconnect_rolls_back_final_validation_failure(store, monkeypatch):
    before = store.graph()
    def fail(graph):
        raise ValueError("検証失敗")
    monkeypatch.setattr(node_operations, "_check_connections", fail)
    with pytest.raises(ValueError):
        node_operations.reconnect(store, "first", "last", "scene")
    assert store.graph() == before


def test_reconnect_rejects_markers_and_ending_destination(store):
    ending = store.active_ending()
    before = store.graph()
    for args in [reconnect_args(node_id=ending), reconnect_args(parent_id=ending)]:
        with pytest.raises(ValueError):
            run(production.apply_edit(store, "fake", "reconnect_scene", args))
    assert store.graph() == before


def test_reconnect_stream_records_change_and_is_not_available_in_consultation(store, monkeypatch):
    fake_llm(monkeypatch, [call("reconnect_scene", reconnect_args()), {"content": "順序を変更しました"}])
    before = store.graph()
    assert any("相談モード" in e.get("delta", "") for e in run(collect(store, False)))
    assert store.graph() == before
    fake_llm(monkeypatch, [call("reconnect_scene", reconnect_args()), {"content": "順序を変更しました"}])
    events = run(collect(store, True))
    assert any(e.get("changed", {}).get("connection", {}).get("mode") == "scene" for e in events)
    history = store.get_chat(events[0]["chat_id"])["messages"]
    assert any(m.get("operation", {}).get("action") == "reconnect_scene" for m in history)



def test_reconnect_scene_leaves_original_branches_at_old_location(store):
    store.append_node({"id": "side", "beat": "分岐", "cast": ["aya"]}, parent_id="first", force_draft=True)
    start = store.parent_of("first")
    run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args()))
    assert store.parent_of("side") == start
    assert store.canon_path() == ["last", "first"]


def test_reconnect_stops_before_commit_and_keeps_graph(store):
    before = store.graph()
    def stop():
        raise production.InstructionsPending("途中指示")
    with pytest.raises(production.InstructionsPending):
        run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args(), before_commit=stop))
    assert store.graph() == before


def test_reconnect_rejects_new_event_validation_errors(store, monkeypatch):
    original = Store.validate
    def validate(self, node_id):
        if node_id == "first" and self.parent_of("first") == "last":
            return ["変更後の経路ではイベントの前提が成立しません"]
        return original(self, node_id)
    monkeypatch.setattr(Store, "validate", validate)
    before = store.graph()
    with pytest.raises(ValueError, match="矛盾"):
        run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args()))
    assert store.graph() == before



def test_reconnect_cannot_disconnect_active_ending(store):
    store.append_node({"id": "island", "beat": "独立", "cast": ["aya"]}, detached=True)
    before = store.graph()
    ending = store.active_ending()
    with pytest.raises(ValueError, match="結末"):
        run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args(parent_id="island", mode="branch")))
    assert store.graph() == before
    assert store.active_ending() == ending


def test_reconnect_ambiguous_destination_is_not_guessed(store):
    store.append_node({"id": "island", "beat": "独立", "cast": ["aya"]}, detached=True)
    for nid in ("left", "right"):
        store.append_node({"id": nid, "beat": "分岐", "cast": ["aya"]}, parent_id="island", force_draft=True)
    before = store.graph()
    with pytest.raises(ValueError, match="一意"):
        run(production.apply_edit(store, "fake", "reconnect_scene", reconnect_args(parent_id="island")))
    assert store.graph() == before


@pytest.mark.parametrize("change", ["body", "events", "edge", "delete"])
def test_versions_reject_changed_dependencies(store, change):
    versions = production.NodeVersions(store)
    if change == "body":
        node_operations.update(store, "first", {"beat": "手動の本文"})
    elif change == "events":
        store.replace_events("first", [{"type": "memory_add", "source": "user", "payload": {
            "char": "aya", "content": "手動の記憶", "importance": 0.5}}])
    elif change == "edge":
        node_operations.reconnect(store, "first", "last", "scene")
    else:
        node_operations.delete(store, "first")
    with pytest.raises(production.ManualEditPending):
        versions.check(store, {"node_id": "last"})


def test_versions_ignore_positions_and_unrelated_branch_body(store):
    start = store.parent_of("first")
    store.append_node({"id": "other", "title": "別の枝", "beat": "別案"}, parent_id=start, force_draft=True)
    versions = production.NodeVersions(store)
    node_operations.update(store, "other", {"beat": "別案の手動修正"})
    store.conn.execute("UPDATE nodes SET pos_x = 123 WHERE id = 'first'")
    store.conn.commit()
    versions.check(store, {"node_id": "first"})


def test_manual_change_during_extraction_is_not_overwritten(store, monkeypatch):
    async def extract(candidate, base_url, node_id):
        node_operations.update(store, node_id, {"beat": "手動で保存した本文"})
        candidate.replace_events(node_id, [])
    monkeypatch.setattr(generation, "extract_events", extract)
    with pytest.raises(production.ManualEditPending):
        run(production.apply_edit(store, "fake", "update_scene", {
            "node_id": "first", "beat": "古い判断の本文", "reason": "変更"}))
    assert store.get_node("first")["beat"] == "手動で保存した本文"


@pytest.mark.parametrize("arrival", ["model"])
def test_manual_pause_resume_discards_old_operation(store, monkeypatch, arrival):
    fake_extraction(monkeypatch)
    prompts = []
    def manual_change():
        active = production.gate.run
        active.set_paused(True)
        node_operations.update(store, "first", {"beat": "作者が残した本文"})
        active.set_paused(False)
    async def model(messages, **kwargs):
        prompts.append(messages)
        if len(prompts) == 1:
            if arrival == "model":
                manual_change()
            yield "done", call("update_scene", {"node_id": "first", "beat": "破棄する本文", "reason": "旧判断"})
        else:
            yield "done", {"content": "手動の変更を残して終了します"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    events = run(collect(store, True))
    assert len(prompts) == 2
    assert not any("changed" in e for e in events)
    assert store.get_node("first")["beat"] == "作者が残した本文"
    assert "手動編集を終えました" in json.dumps(prompts[1], ensure_ascii=False)


def test_manual_pause_wait_and_cancel(store, monkeypatch):
    fake_llm(monkeypatch, [])
    async def check():
        stream = production.stream(store, "fake", None, "編集", True, lambda: None)
        async for raw in stream:
            if json.loads(raw.removeprefix("data: ")).get("manual_edit_ready"):
                production.gate.run.set_paused(True)
                break
        task = asyncio.create_task(anext(stream))
        await asyncio.sleep(0.02)
        assert not task.done()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert production.gate.run is None
    run(check())


def test_manual_pause_api_guards_and_allowed_operations(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    gate = production.ProductionGate()
    monkeypatch.setattr(production, "gate", gate)
    chat = store.create_chat(None, "all", mode="production")
    active = production.ProductionRun(store, chat["id"], [], True)
    gate.active, gate.run, gate.inflight = True, active, 1
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            body = {"run_id": active.id, "paused": True}
            assert (await client.post("/production/pause", json=body)).status_code == 409
            active.ready = True
            assert (await client.post("/production/pause", json={**body, "run_id": "old"})).status_code == 409
            assert (await client.patch("/nodes/first", json={"beat": "拒否"})).status_code == 409
            assert (await client.post("/production/pause", json=body)).status_code == 200
            assert (await client.patch("/nodes/first", json={"beat": "手動保存"})).status_code == 200
            assert (await client.put("/nodes/first/events", json={"events": []})).status_code == 200
            assert (await client.post("/nodes/first/insert_after", json={"beat": "手動追加"})).status_code == 200
            assert (await client.post("/library/switch", json={"root": "unused"})).status_code == 409
            assert (await client.post("/nodes/first/extract_events")).status_code == 409
            gate.inflight = 2
            assert (await client.post("/production/pause", json={**body, "paused": False})).status_code == 409
            gate.inflight = 1
            assert (await client.post("/production/pause", json={**body, "paused": False})).status_code == 200
            assert (await client.delete("/nodes/first")).status_code == 409
            assert gate.inflight == 1
    run(check())
    assert snapshots.list_snapshots(store) == []


def test_manual_delete_of_protected_node_does_not_block_other_edits(store, monkeypatch):
    fake_extraction(monkeypatch)
    policy = production.ProductionPolicy(store, protected_ids=["first"])
    node_operations.delete(store, "first")
    run(production.apply_edit(store, "fake", "update_scene", {
        "node_id": "last", "beat": "残った場面を修正", "reason": "続き"}, policy=policy))
    assert store.get_node("last")["beat"] == "残った場面を修正"


def test_manual_move_out_of_selected_chapter_cannot_expand_scope(store, monkeypatch):
    fake_extraction(monkeypatch)
    store.create_group("対象章", ["first"])
    group_id = store.get_node("first")["group_id"]
    store.create_group("別章", ["last"])
    policy = production.ProductionPolicy(store, group_id=group_id)
    node_operations.reconnect(store, "first", "last", "scene")
    with pytest.raises(ValueError):
        run(production.apply_edit(store, "fake", "update_scene", {
            "node_id": "first", "beat": "章外への変更", "reason": "変更"}, policy=policy))
    assert store.get_node("first")["beat"] == "村を出る"



def test_work_memory_persists_across_connections_and_isolated_libraries(store, tmp_path):
    from production_memory import read, write, history
    write(store, "## 方針\n結末は和解。", "作者が決定", "user", expected_revision=0)
    other_conn = db.connect(store.root + "/story-graph.db")
    try:
        reopened = Store(other_conn)
        assert read(reopened)["content"] == "## 方針\n結末は和解。"
        with pytest.raises(ValueError):
            write(reopened, "古いメモ", "競合", "user", expected_revision=0)
        write(reopened, "## 方針\n故郷へ戻らない。", "方針変更", "user", expected_revision=1)
        assert len(history(reopened)) == 2
    finally:
        other_conn.close()
    isolated = Store(db.connect(tmp_path / "other.db"))
    assert read(isolated)["revision"] == 0
    isolated.conn.close()


@pytest.mark.parametrize("content,reason", [("a" * 6001, "理由"), (None, "理由"), ("方針", ""), ("方針", "a" * 501)])
def test_work_memory_rejects_invalid_values(store, content, reason):
    import production_memory
    with pytest.raises(ValueError):
        production_memory.write(store, content, reason, "llm")
    assert production_memory.read(store)["revision"] == 0


def test_memory_tool_checkpoint_and_new_chat_resume(store, monkeypatch):
    import production_memory
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [
        call("update_work_memory", {"content": "## 決定事項\n作者の依頼: 故郷には戻らない\n## 次の作業\nlastの帰還を見直す", "reason": "方針を引継ぎ"}),
        call("update_scene", {"node_id": "first", "beat": "和解を目指して旅立つ", "reason": "動機を補強"}),
        {"content": "出発を修正しました。帰還の見直しは次回です。"},
    ])
    events = run(collect(store, True))
    memory = production_memory.read(store)
    assert memory["revision"] == 1 and memory["source"] == "llm"
    assert memory["checkpoint"]["status"] == "completed"
    assert len(memory["checkpoint"]["changes"]) == 1
    assert any("memory" in e for e in events)
    prompts = []
    async def model(messages, **kwargs):
        prompts.append(messages)
        yield "done", {"content": "次は帰還を見直します"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    next_events = run(collect(store, False))
    assert next_events[0]["chat_id"] != events[0]["chat_id"]
    assert "故郷には戻らない" in prompts[0][0]["content"]
    assert "帰還の見直しは次回" in prompts[0][0]["content"]
    assert production_memory.read(store) == memory  # 相談は記録を上書きしない
    assert not any(e["type"] == "memory_add" and "故郷" in str(e) for e in store.list_events("first"))


def test_memory_off_skips_note_tool_and_review_but_keeps_checkpoint(store, monkeypatch):
    import production_memory
    production_memory.write(store, "## 決定事項\n故郷には戻らない", "初期方針", "user")
    store.set_settings({production_memory.KEY: "0"})
    assert production_memory.read(store)["enabled"] is False
    assert "update_work_memory" not in [t["function"]["name"] for t in production.tools(True, False)]
    async def no_review(*args, **kwargs):
        raise AssertionError("オフでは終了時の見直しを呼ばない")
    monkeypatch.setattr(production_memory, "review", no_review)
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [
        call("update_work_memory", {"content": "書き換え", "reason": "オフなのに更新"}),
        call("update_scene", {"node_id": "first", "beat": "和解を目指して旅立つ", "reason": "動機を補強"}),
        {"content": "出発を修正しました。"},
    ])
    events = run(collect(store, True))
    memory = production_memory.read(store)
    assert memory["revision"] == 1 and memory["content"].endswith("故郷には戻らない")  # メモは残り、書き換わらない
    assert memory["checkpoint"]["status"] == "completed" and len(memory["checkpoint"]["changes"]) == 1
    assert store.get_node("first")["beat"] == "和解を目指して旅立つ"
    assert not any("作業メモを見直し" in e.get("stage", "") + e.get("delta", "") for e in events)
    prompts = []
    async def model(messages, **kwargs):
        prompts.append(messages)
        yield "done", {"content": "続きを確認しました"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    run(collect(store, False))
    system = prompts[0][0]["content"]
    assert "故郷には戻らない" not in system and "未反映の現在との差分" not in system
    assert "出発を修正しました。" in system  # 前回の作業記録は引き継ぐ
    # オンに戻すと保存済みのメモを続きから使う
    store.set_settings({production_memory.KEY: "1"})
    prompts.clear()
    run(collect(store, False))
    assert "故郷には戻らない" in prompts[0][0]["content"]


def test_readonly_cannot_update_work_memory(store, monkeypatch):
    import production_memory
    fake_llm(monkeypatch, [call("update_work_memory", {"content": "書けない", "reason": "相談"}), {"content": "案のみ"}])
    events = run(collect(store, False))
    assert any("相談モード" in e.get("delta", "") for e in events)
    assert production_memory.read(store)["revision"] == 0
    assert "update_work_memory" not in [t["function"]["name"] for t in production.tools(False)]


def test_memory_snapshot_restore_and_interrupted_checkpoint(store, monkeypatch):
    import production_memory
    production_memory.write(store, "作業前", "初期方針", "user")
    fake_llm(monkeypatch, [call("update_work_memory", {"content": "作業途中の方針", "reason": "検討"})])
    async def check():
        stream = production.stream(store, "fake", None, "続きを作る", True, lambda: None)
        snapshot = None
        async for raw in stream:
            event = json.loads(raw.removeprefix("data: "))
            snapshot = event.get("snapshot", snapshot)
            if "memory" in event:
                await stream.aclose()
                break
        assert production_memory.read(store)["content"] == "作業途中の方針"
        assert production_memory.read(store)["checkpoint"]["status"] == "interrupted"
        snapshots.restore(store, snapshot["id"])
        assert production_memory.read(store)["content"] == "作業前"
        assert production_memory.read(store)["checkpoint"] is None
    run(check())


def test_memory_api_revision_and_production_lock(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            assert (await client.get("/production/memory")).json()["revision"] == 0
            assert (await client.put("/production/memory", json={"content": "作者の方針", "revision": 0})).status_code == 200
            assert (await client.put("/production/memory", json={"content": "競合", "revision": 0})).status_code == 409
            production.gate.active = True
            assert (await client.put("/production/memory", json={"content": "制作中", "revision": 1})).status_code == 409
            assert len((await client.get("/production/memory/history")).json()) == 1
    run(check())


def test_split_scene_keeps_trimmed_text_available_for_next_insert(store, monkeypatch):
    """分割: 前半に縮めた後も、縮める前の本文を次の判断のツール結果で参照できる。"""
    fake_extraction(monkeypatch)
    node_operations.update(store, "first", {"beat": "前半の出来事。\n\n後半の出来事。"})
    prompts = []
    async def model(messages, **kwargs):
        prompts.append(messages)
        if len(prompts) == 1:
            yield "done", call("update_scene", {"node_id": "first", "beat": "前半の出来事。", "reason": "前半に縮める"})
        elif len(prompts) == 2:
            latest = messages[-1]["content"]
            assert "後半の出来事。" in latest  # previous_beat が直近の取得結果に残る
            yield "done", call("insert_scene", {"after_id": "first", "title": "後半", "beat": "後半の出来事。",
                                                "cast": ["aya"], "reason": "残りを新しい場面にする"})
        else:
            yield "done", {"content": "分割しました"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    events = run(collect(store, True))
    changed = [e["changed"] for e in events if "changed" in e]
    assert [c["action"] for c in changed] == ["update_scene", "insert_scene"]
    assert all("previous_beat" not in c for c in changed)
    history = store.get_chat(events[0]["chat_id"])["messages"]
    assert all("previous_beat" not in m.get("operation", {}) for m in history)
    canon = store.canon_path()
    assert [store.get_node(n)["beat"] for n in canon] == ["前半の出来事。", "後半の出来事。", "村に戻る"]
    assert "分割するときは" in prompts[0][0]["content"]


def test_truncated_tool_arguments_are_reported_in_japanese(store, monkeypatch):
    before = store.graph()
    prompts = []
    async def model(messages, **kwargs):
        prompts.append(messages)
        if len(prompts) == 1:
            yield "done", {"content": "", "stats": {"finish_reason": "length"}, "tool_calls": [
                {"function": {"name": "update_scene", "arguments": '{"node_id": "first", "beat": "途中で切れ'}}]}
        else:
            yield "done", {"content": "終了"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    events = run(collect(store, True))
    error = next(e["tool_error"] for e in events if "tool_error" in e)
    assert "長さ上限で途切れました" in error
    assert "途切れました" in prompts[1][-1]["content"]
    assert store.graph() == before


@pytest.mark.parametrize("old", ["後半の出来事。\n", "\n後半の出来事。", r"\n後半の出来事。\n"])
def test_patch_replace_tolerates_surrounding_whitespace(store, monkeypatch, old):
    fake_extraction(monkeypatch)
    node_operations.update(store, "first", {"beat": "前半の出来事。\n\n後半の出来事。"})
    change = run(production.apply_edit(store, "fake", "patch_scene", {
        "node_id": "first", "mode": "replace", "old_text": old, "text": "", "reason": "後半を切り出す"}))
    assert change["scene"]["beat"].rstrip("\n") == "前半の出来事。"
    assert change["previous_beat"] == "前半の出来事。\n\n後半の出来事。"


@pytest.mark.parametrize("outcome", ["success", "reject", "stop", "consult"])
def test_streaming_preview_is_not_a_committed_edit(store, monkeypatch, outcome):
    fake_extraction(monkeypatch)
    original = store.get_node("first")["beat"]
    args = {"node_id": "first", "beat": "村を出る。空を見上げる。", "reason": "描写を追加"}
    function = {"name": "update_scene", "arguments": json.dumps(args, ensure_ascii=False)}
    calls = 0
    async def model(messages, **kwargs):
        nonlocal calls
        calls += 1
        if calls > 1:
            yield "done", {"content": "完了"}
            return
        assert kwargs["emit_tool_progress"] == (outcome != "consult")
        # モデルが引数を出し切る前のプレビュー。
        yield "tool_progress", {"index": 0, "function": {"name": "update_scene", "arguments": '{"node_id":"first","beat":"村を出る'}}
        yield "done", {"tool_calls": [{"id": "call", "function": function}]}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    if outcome == "reject":
        async def rejected(*args, **kwargs):
            raise ValueError("検証失敗")
        monkeypatch.setattr(production, "apply_edit", rejected)
    async def collect():
        previews = []
        stream = production.stream(store, "fake", None, "本文を更新", outcome != "consult", lambda: None)
        try:
            async for raw in stream:
                event = json.loads(raw.removeprefix("data: ").strip())
                if event.get("preview"):
                    assert store.get_node("first")["beat"] == original
                    previews.append(event["preview"])
                    if outcome == "stop":
                        break
        finally:
            await stream.aclose()
        return previews
    previews = run(collect())
    assert bool(previews) == (outcome != "consult")
    if previews:
        assert previews[0] == {"node_id": "first", "beat": "村を出る"}
    assert store.get_node("first")["beat"] == (args["beat"] if outcome == "success" else original)
    assert not production.gate.active


def test_preview_skips_protected_missing_and_other_tools(store):
    from production_preview import scene_preview
    policy = production.ProductionPolicy(store, protected_ids=["first"])
    for name, node_id in [("update_scene", "first"), ("update_scene", "missing"), ("patch_scene", "last")]:
        assert scene_preview(store, {"name": name, "arguments": json.dumps({"node_id": node_id, "beat": "未確定"})}, policy) is None


def test_preview_streams_beat_before_target_id(store):
    from production_preview import scene_preview
    policy = production.ProductionPolicy(store)
    first = scene_preview(store, {"name": "update_scene", "arguments": '{"beat":"村を出る'}, policy)
    assert first == {"node_id": None, "beat": "村を出る"}
    final = scene_preview(store, {"name": "update_scene", "arguments": '{"beat":"村を出る。","node_id":"first"}'}, policy)
    assert final == {"node_id": "first", "beat": "村を出る。"}
    protected = production.ProductionPolicy(store, protected_ids=["first"])
    assert scene_preview(store, {"name": "update_scene", "arguments": '{"beat":"村を出る'}, protected) == first
    assert scene_preview(store, {"name": "update_scene", "arguments": '{"beat":"村を出る。","node_id":"first"}'}, protected) is None


def test_final_memory_review_runs_without_tool_and_preserves_manual_changes(store, monkeypatch):
    production_memory.write(store, "## 次の作業\nfirstの動機を補強", "旧メモ", "user")
    previous = production_memory.basis(store)
    production_memory.save_review(store, {"basis": previous, "revision": 1})
    node_operations.update(store, "first", {"beat": "作者が直した動機"})
    assert production_memory.read(store)["needs_review"]
    prompt = production_memory.prompt(store, None)
    assert "作者が直した動機" in prompt and "村を出る" in prompt
    seen = []
    async def review(store, base_url, request, instructions, changes, report, **kwargs):
        seen.append(report)
        return {"content": "## 次の作業\n作者の次の依頼待ち", "reason": "手動修正で完了"}, 1, production_memory.basis(store)
    monkeypatch.setattr(production_memory, "review", review)
    fake_llm(monkeypatch, [{"content": "手動修正を確認しました"}])
    events = run(collect(store, True))
    note = production_memory.read(store)
    assert seen == ["手動修正を確認しました"]
    assert note["revision"] == 2 and not note["needs_review"] and note["reviewed_at"]
    assert note["checkpoint"]["report"] == "手動修正を確認しました"
    assert store.get_node("first")["beat"] == "作者が直した動機"
    assert any("作業メモを見直しました" in e.get("delta", "") for e in events)


def test_memory_review_failure_keeps_memo_and_completed_changes(store, monkeypatch):
    production_memory.write(store, "既存の方針", "初期", "user")
    async def review(*args, **kwargs):
        raise ValueError("不正な応答")
    monkeypatch.setattr(production_memory, "review", review)
    fake_extraction(monkeypatch)
    fake_llm(monkeypatch, [call("update_scene", {"node_id": "first", "beat": "修正済み", "reason": "動機"}), {"content": "修正しました"}])
    events = run(collect(store, True))
    note = production_memory.read(store)
    assert note["content"] == "既存の方針" and note["revision"] == 1
    assert "不正な応答" in note["review_error"]
    assert note["checkpoint"]["status"] == "completed"
    assert store.get_node("first")["beat"] == "修正済み"
    assert any(e.get("done") for e in events)


def test_pending_instruction_discards_memory_review(store, monkeypatch):
    attempts = []
    async def review(store, *args, **kwargs):
        attempts.append(True)
        if len(attempts) == 1:
            production.gate.run.submit("late", "新しい方針を優先")
        return {"content": "旧案" if len(attempts) == 1 else "新しい方針", "reason": "照合"}, 0, production_memory.basis(store)
    monkeypatch.setattr(production_memory, "review", review)
    fake_llm(monkeypatch, [{"content": "初回"}, {"content": "再確認"}])
    run(collect(store, True))
    assert len(attempts) == 2
    assert production_memory.read(store)["content"] == "新しい方針"
    assert len(production_memory.history(store)) == 1


def test_memory_revision_conflict_keeps_newer_author_note(store, monkeypatch):
    production_memory.write(store, "元のメモ", "初期", "user")
    async def review(store, *args, **kwargs):
        production_memory.write(store, "作者の新しいメモ", "作者の訂正", "user")
        return {"content": "古い照合案", "reason": "照合"}, 1, production_memory.basis(store)
    monkeypatch.setattr(production_memory, "review", review)
    fake_llm(monkeypatch, [{"content": "完了"}])
    run(collect(store, True))
    note = production_memory.read(store)
    assert note["content"] == "作者の新しいメモ" and note["revision"] == 2
    assert "再読込" in note["review_error"]


def test_cancel_during_memory_review_keeps_unreviewed_memo(store, monkeypatch):
    production_memory.write(store, "残す方針", "初期", "user")
    async def review(*args, **kwargs):
        raise asyncio.CancelledError()
    monkeypatch.setattr(production_memory, "review", review)
    fake_llm(monkeypatch, [{"content": "完了"}])
    with pytest.raises(asyncio.CancelledError):
        run(collect(store, True))
    note = production_memory.read(store)
    assert note["content"] == "残す方針" and note["revision"] == 1
    assert note["checkpoint"]["status"] == "interrupted"
    assert not note["reviewed_at"]


def test_reset_memory_only_and_restart_revision(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    production_memory.write(store, "初期方針", "初期", "user")
    production_memory.write(store, "更新後の方針", "更新", "user")
    production_memory.checkpoint(store, "run", "chat", "依頼", "completed", [], [])
    production_memory.mark_reviewed(store, production_memory.basis(store), 2)
    store.set_settings({"author_chat_rules": "600文字程度"})
    before_graph, before_chars, before_chats = store.graph(), store.list_characters(), store.list_chats()
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            assert (await client.delete("/production/memory?revision=1")).status_code == 409
            assert len(production_memory.history(store)) == 2
            production.gate.active = True
            assert (await client.delete("/production/memory?revision=2")).status_code == 409
            production.gate.active = False
            result = await client.delete("/production/memory?revision=2")
            assert result.status_code == 200
            note = result.json()
            assert note["revision"] == 0 and note["content"] == ""
            assert note["checkpoint"] is None and note["reviewed_at"] is None
            assert production_memory.history(store) == []
            assert production_memory.review_state(store) == {}
            assert (await client.delete("/production/memory?revision=0")).status_code == 200
    run(check())
    assert store.graph() == before_graph and store.list_characters() == before_chars
    assert store.list_chats() == before_chats
    assert store.get_settings()["author_chat_rules"] == "600文字程度"
    assert production_memory.write(store, "新しい方針", "再開", "user")["revision"] == 1


def test_undo_offer_restores_the_run_and_keeps_the_chat_record(store, monkeypatch):
    import production_undo
    fake_extraction(monkeypatch)
    args = {"after_id": "first", "title": "葛藤", "beat": "約束を思い出す", "cast": ["aya"], "reason": "補強"}
    fake_llm(monkeypatch, [call("insert_scene", args), {"content": "変更しました"}])
    events = run(collect(store, True))
    chat_id = events[0]["chat_id"]
    offer = next(e for e in events if "undo" in e)
    assert offer["undo"]["changes"] == 1 and offer["undo"]["undone"] is False and "戻せます" in offer["notice"]
    # 取り消しの案内は done より前、変更の後に 1 件だけ
    assert [k for e in events for k in ("undo", "done") if k in e] == ["undo", "done"]
    saved = store.get_chat(chat_id)["messages"]
    assert production_undo.find_offer(saved, offer["undo"]["snapshot_id"]) is not None
    assert len(store.canon_path()) == 3
    # 作業の後の手動編集も戻る(確認文で伝える)
    store.update_node("last", {"beat": "村に戻って眠る"})
    result = production_undo.undo(store, chat_id, offer["undo"]["snapshot_id"])
    assert result["restored"] == offer["undo"]["snapshot_id"]
    assert store.canon_path() == ["first", "last"]
    assert store.get_node("last")["beat"] == "村に戻る"
    messages = store.get_chat(chat_id)["messages"]
    # 会話は作業の記録ごと残り、案内は戻し済みになり、取り消しの記録が末尾に付く
    assert any(m.get("operation") for m in messages)
    assert production_undo.find_offer(messages, offer["undo"]["snapshot_id"])["undo"]["undone"] is True
    assert messages[-1].get("undo_done") is True
    # 2 回目は拒否。「復元の前」の自動保存は制作の保存ではないので、順番の判定に混ざらない
    with pytest.raises(ValueError, match="すでに元に戻しています"):
        production_undo.undo(store, chat_id, offer["undo"]["snapshot_id"])


def test_undo_offer_is_kept_when_the_run_is_stopped(store, monkeypatch):
    # 停止で抜けても、確定済みの変更があれば取り消しの案内を会話に残す(画面は終了後に読み直す)
    import production_undo
    fake_extraction(monkeypatch)
    args = {"after_id": "first", "title": "葛藤", "beat": "約束を思い出す", "cast": ["aya"], "reason": "補強"}
    def stop():
        raise asyncio.CancelledError()
    responses = iter([call("insert_scene", args)])
    async def stream(messages, **kwargs):
        item = next(responses, None)
        if item is None:
            stop()
        yield "done", item
    monkeypatch.setattr(llm, "chat_stream_tools", stream)
    events = []
    async def consume():
        async for s in production.stream(store, "fake", None, "動機を補強して", True, lambda: None):
            events.append(json.loads(s.removeprefix("data: ")))
    with pytest.raises(asyncio.CancelledError):
        run(consume())
    messages = store.get_chat(events[0]["chat_id"])["messages"]
    offers = [m for m in messages if m.get("undo")]
    assert len(offers) == 1 and offers[0]["undo"]["changes"] == 1
    assert production_memory.read(store)["checkpoint"]["status"] == "interrupted"
    production_undo.undo(store, events[0]["chat_id"], offers[0]["undo"]["snapshot_id"])
    assert store.canon_path() == ["first", "last"]


def test_stop_while_inferring_the_new_scene_keeps_the_change(store, monkeypatch):
    # 追加の確定の後、経過・場所の推測(LLM)を待つ間に止めても、追加したシーンは変更として記録に残る
    fake_extraction(monkeypatch)
    args = {"after_id": "first", "title": "葛藤", "beat": "三日後に約束を思い出す", "cast": ["aya"], "reason": "補強"}
    fake_llm(monkeypatch, [call("insert_scene", args)])
    async def suggest(*args):
        raise asyncio.CancelledError()
    monkeypatch.setattr(generation, "suggest_scene_setting", suggest)
    events = []
    async def consume():
        async for s in production.stream(store, "fake", None, "動機を補強して", True, lambda: None):
            events.append(json.loads(s.removeprefix("data: ")))
    with pytest.raises(asyncio.CancelledError):
        run(consume())
    assert len(store.canon_path()) == 3
    messages = store.get_chat(events[0]["chat_id"])["messages"]
    assert [m["operation"]["action"] for m in messages if m.get("operation")] == ["insert_scene"]
    assert any(m.get("undo") for m in messages)
    assert [c["action"] for c in production_memory.read(store)["checkpoint"]["changes"]] == ["insert_scene"]


def test_undo_only_the_latest_production_run(store, monkeypatch):
    import production_undo
    fake_extraction(monkeypatch)
    first = {"after_id": "first", "title": "葛藤", "beat": "約束を思い出す", "cast": ["aya"], "reason": "補強"}
    fake_llm(monkeypatch, [call("insert_scene", first), {"content": "変更しました"}])
    events_a = run(collect(store, True))
    second = {"after_id": "first", "title": "回想", "beat": "別れの朝を思い返す", "cast": ["aya"], "reason": "補強"}
    fake_llm(monkeypatch, [call("insert_scene", second), {"content": "変更しました"}])
    events_b = run(collect(store, True))
    undo_a = next(e for e in events_a if "undo" in e)["undo"]
    undo_b = next(e for e in events_b if "undo" in e)["undo"]
    with pytest.raises(ValueError, match="新しい作業から順に"):
        production_undo.undo(store, events_a[0]["chat_id"], undo_a["snapshot_id"])
    production_undo.undo(store, events_b[0]["chat_id"], undo_b["snapshot_id"])
    assert len(store.canon_path()) == 3
    # 新しい方を戻した後なら古い方も戻せる
    production_undo.undo(store, events_a[0]["chat_id"], undo_a["snapshot_id"])
    assert store.canon_path() == ["first", "last"]
    # 変更が無い作業(相談)には案内を付けない
    fake_llm(monkeypatch, [{"content": "回答"}])
    assert not any("undo" in e for e in run(collect(store, False)))


def test_undo_api_refuses_while_production_is_active(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production, "gate", production.ProductionGate())
    fake_extraction(monkeypatch)
    args = {"after_id": "first", "title": "葛藤", "beat": "約束を思い出す", "cast": ["aya"], "reason": "補強"}
    fake_llm(monkeypatch, [call("insert_scene", args), {"content": "変更しました"}])
    events = run(collect(store, True))
    chat_id = events[0]["chat_id"]
    undo = next(e for e in events if "undo" in e)["undo"]
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            body = {"chat_id": chat_id, "snapshot_id": undo["snapshot_id"]}
            production.gate.active = True
            assert (await client.post("/production/undo", json=body)).status_code == 409
            production.gate.active = False
            assert (await client.post("/production/undo", json={**body, "snapshot_id": "missing"})).status_code == 409
            done = await client.post("/production/undo", json=body)
            assert done.status_code == 200 and done.json()["restored"] == undo["snapshot_id"]
    run(check())
    assert store.canon_path() == ["first", "last"]


def test_length_hint_and_inferred_setting_on_insert(store, monkeypatch):
    # 3 シーン未満では目安を出さない
    assert production.scene_length_hint(store) == ""
    store.append_node({"id": "third", "title": "夜", "beat": "焚き火を囲んで眠る。" * 3, "cast": ["aya"]})
    hint = production.scene_length_hint(store)
    assert "中央値" in hint and "語り口" in hint
    policy = production.ProductionPolicy(store)
    # 目安はシーンを足すたびに変わるので、システムではなく最新の依頼文に付ける(先頭部分のキャッシュを保つ)
    execute_messages = production.build_messages(store, [], "追記して", True, policy, None, [], [])
    assert hint in execute_messages[-1]["content"] and hint not in execute_messages[0]["content"]
    assert hint not in json.dumps(production.build_messages(store, [], "追記して", False, policy, None, [], []), ensure_ascii=False)
    # 挿入で経過・場所を指定しなかったら本文から推測して入れる(根拠が無ければ入れない)
    fake_extraction(monkeypatch)
    store.create_place({"id": "forest", "name": "森", "description": "深い森"})
    calls = []
    async def suggest(store_, base_url, node_id, beat, field):
        calls.append(field)
        if field == "elapsed":
            return {"found": True, "evidence": "三日後の朝", "elapsed_unit": "day", "elapsed_count": 3, "label": "3日後"}
        return {"found": False, "evidence": "", "location": None, "label": None}
    monkeypatch.setattr(generation, "suggest_scene_setting", suggest)
    change = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "再会", "beat": "三日後の朝、森で再会する", "cast": ["aya"], "reason": "補強",
    }))
    assert sorted(calls) == ["elapsed", "location"]
    node = store.get_node(change["node_id"])
    assert (node["elapsed_unit"], node["elapsed_count"], node["location"]) == ("day", 3, None)
    assert change["inferred"] == {"elapsed": {"label": "3日後", "evidence": "三日後の朝"}}
    # 指定があれば推測しない。推測の失敗は追加を妨げない
    calls.clear()
    async def broken(*args):
        raise RuntimeError("down")
    monkeypatch.setattr(generation, "suggest_scene_setting", broken)
    change = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "出立", "beat": "森を出て街へ向かう", "cast": ["aya"], "reason": "補強",
        "elapsed_unit": "same_day", "location": "forest",
    }))
    assert "inferred" not in change and store.get_node(change["node_id"])["location"] == "forest"


def test_stale_render_notice_after_run(store, monkeypatch):
    import production_report
    fake_extraction(monkeypatch)
    store.conn.execute("INSERT INTO renders(id, node_id, preset_id, pov_char, prose, stale, created_at) VALUES ('r1', 'first', 'p', NULL, '清書', 0, '2026-01-01')")
    store.conn.execute("INSERT INTO renders(id, node_id, preset_id, pov_char, prose, stale, created_at) VALUES ('r2', 'last', 'p', NULL, '古い清書', 1, '2026-01-01')")
    store.conn.commit()
    assert production_report.stale_state(store)[0] == {"last"}
    fake_llm(monkeypatch, [call("patch_scene", {"node_id": "first", "mode": "append", "text": "朝霧が深い。", "reason": "描写"}), {"content": "変更しました"}])
    events = run(collect(store, True))
    notice = next(e["delta"] for e in events if "清書が古くなった" in e.get("delta", ""))
    # 前から古かった「帰還」は数えず、今回の編集で古くなった「出発」だけ
    assert "1 件" in notice and "「出発」" in notice and "帰還" not in notice
    chat = store.get_chat(events[0]["chat_id"])
    assert any(m.get("stale_notice") for m in chat["messages"])


def test_plan_is_made_before_execution_and_widens_the_step_budget(store, monkeypatch):
    import production_plan
    fake_extraction(monkeypatch)
    plan_steps = [{"summary": f"シーン {i} を追加", "target_ids": ["first"]} for i in range(10)]
    seen = {}
    async def chat_json(messages, **kwargs):
        if kwargs.get("label") != "制作の計画":
            raise RuntimeError("推測は無し")
        seen["user"] = messages[1]["content"]
        return {"needs_plan": True, "steps": plan_steps, "note": "文体は既存に合わせる"}
    monkeypatch.setattr(llm, "chat_json", chat_json)
    args = {"after_id": "first", "title": "葛藤", "beat": "約束を思い出す", "cast": ["aya"], "reason": "補強"}
    prompts = []
    responses = iter([call("insert_scene", args), {"content": "終えました"}])
    async def stream(messages, **kwargs):
        prompts.append(messages)
        item = next(responses)
        if item.get("content"):
            yield "content", item["content"]
        yield "done", item
    monkeypatch.setattr(llm, "chat_stream_tools", stream)
    events = run(collect(store, True))
    plan_event = next(e for e in events if "plan" in e)
    assert len(plan_event["plan"]["steps"]) == 10 and "10 手順" in plan_event["notice"]
    # 計画係には依頼と作品の構成が渡る。毎ステップの system に計画が入り、上限は 4 + 2×10 = 24 に広がる
    assert "動機を補強して" in seen["user"] and '"id": "first"' in seen["user"]
    assert all("今回の計画" in p[0]["content"] and "1. シーン 0 を追加(対象: first)" in p[0]["content"] for p in prompts)
    assert any("/24)" in e.get("stage", "") for e in events)
    saved = store.get_chat(events[0]["chat_id"])["messages"]
    assert any(m.get("plan") for m in saved)
    # 計画の項目は LLM へ渡す会話には入れない(system に入れる)
    assert not any("計画を立てました" in m["content"] for p in prompts for m in p[1:])
    # 相談では計画を立てない。計画係が needs_plan=false なら従来の 16
    async def no_plan(messages, **kwargs):
        return {"needs_plan": False, "steps": [], "note": ""}
    monkeypatch.setattr(llm, "chat_json", no_plan)
    fake_llm(monkeypatch, [{"content": "回答"}])
    assert not any("plan" in e for e in run(collect(store, False)))
    assert production_plan.step_budget(None) == 16


def test_scene_args_accept_place_and_character_names_and_null_string(store, monkeypatch):
    fake_extraction(monkeypatch)
    async def no_suggestion(*args, **kwargs):
        return {"found": False}
    monkeypatch.setattr(generation, "suggest_scene_setting", no_suggestion)
    store.create_place({"id": "village", "name": "村", "description": "川沿い"})
    # 31B が "null" の文字列や場所・人物の名前で送ることがある(ベンチ 2026-10-25)。ID に読み替える
    change = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "回想", "beat": "村を思い出す", "cast": ["アヤ"], "location": "null", "reason": "補強",
    }))
    node = store.get_node(change["node_id"])
    assert node["cast"] == ["aya"] and node["location"] is None
    change = run(production.apply_edit(store, "fake", "insert_scene", {
        "after_id": "first", "title": "広場", "beat": "村の広場に立つ", "cast": ["aya"], "location": "村", "reason": "補強",
    }))
    assert store.get_node(change["node_id"])["location"] == "village"
    with pytest.raises(ValueError, match="登録済み: village=村"):
        run(production.apply_edit(store, "fake", "insert_scene", {
            "after_id": "first", "title": "x", "beat": "どこかに立つ", "cast": ["aya"], "location": "森", "reason": "補強",
        }))
    with pytest.raises(ValueError, match="登録済み: aya=アヤ"):
        run(production.apply_edit(store, "fake", "insert_scene", {
            "after_id": "first", "title": "y", "beat": "誰かが立つ", "cast": ["ケン"], "reason": "補強",
        }))


def test_tool_groups_open_from_the_request_and_on_demand(store, monkeypatch):
    # 既定はシーンの読み書きだけ。依頼・選択の言葉で組を開き、残りは use_tools で開ける
    assert production.initial_groups("この文章を直して") == set()
    assert production.initial_groups("第二章を作って") == {"chapters"}
    assert production.initial_groups("アヤの外見を変えて") == {"library"}
    assert production.initial_groups("直して", selection=[{"id": "g", "kind": "chapter"}]) == {"chapters"}
    names = lambda groups: {t["function"]["name"] for t in production.tools(True, True, groups)}
    closed = names(set())
    assert {"insert_scene", "patch_scene", "read_library", "read_chapters", "use_tools"} <= closed
    assert not closed & {"create_character", "create_chapter", "generate_images", "create_setting_document"}
    assert "use_tools" not in names(set(production.TOOL_GROUPS)) and "use_tools" not in names(None)
    assert len(json.dumps(production.tools(True, True, set()), ensure_ascii=False)) < len(json.dumps(production.tools(True), ensure_ascii=False)) * 0.6
    # 規則も開いた組の分だけ載せ、閉じた組は use_tools の案内にする
    assert "create_chapterで作成" not in production.execute_rules(set()) and "use_tools" in production.execute_rules(set())
    assert "create_chapterで作成" in production.execute_rules(None) and "use_tools" not in production.execute_rules(None)
    sent = []
    responses = iter([call("use_tools", {"groups": ["chapters"]}), {"content": "確認しました"}])
    async def stream(messages, **kwargs):
        sent.append({t["function"]["name"] for t in kwargs["tools"]})
        item = next(responses)
        if item.get("content"):
            yield "content", item["content"]
        yield "done", item
    monkeypatch.setattr(llm, "chat_stream_tools", stream)
    async def no_plan(*args, **kwargs):
        return None
    monkeypatch.setattr(production.production_plan, "make", no_plan)
    run(collect(store, True))
    assert "create_chapter" not in sent[0] and "create_chapter" in sent[1]


def test_recent_results_and_past_messages_fit_their_budgets(store, monkeypatch):
    monkeypatch.setattr(production, "RECENT_RESULTS_CHAR_BUDGET", 100)
    big = {"beats": [{"node_id": "first", "title": "出発", "beat": "本文" * 100}]}
    fitted = production.fit_recent_results([{"tool": "get_beats", "result": big}, {"tool": "get_beats", "result": big}])
    # 新しい方は全文、古い方は何を読んだかだけ
    assert fitted[1]["result"] == big and "出発(first)" in fitted[0]["result"]["omitted"]
    history = [{"role": "assistant", "content": "長い報告" * 1000}]
    messages = production.build_messages(store, history, "次", False, production.ProductionPolicy(store), None, [], [])
    assert len(messages[1]["content"]) < production.PAST_MESSAGE_LIMIT + 20 and messages[1]["content"].endswith("(以下省略)")


def test_prompt_over_the_server_ctx_stops_with_a_clear_message(store, monkeypatch):
    async def count(text, **kwargs):
        return 9000
    async def ctx(base_url, **kwargs):
        return 8192
    monkeypatch.setattr(llm, "count_tokens", count)
    monkeypatch.setattr(llm, "server_ctx", ctx)
    fake_llm(monkeypatch, [{"content": "届かない"}])
    events = run(collect(store, False))
    assert next(e for e in events if "usage" in e)["usage"]["ctx_size"] == 8192
    assert "コンテキスト長 8192" in next(e for e in events if "error" in e)["error"]


def test_stream_commits_text_without_waiting_for_events(store, monkeypatch):
    """作業は本文だけを確定し、イベントは抜き出さない。シーンには印が残り、後追いが拾う"""
    async def forbidden(*args, **kwargs):
        raise AssertionError("作業の途中でイベントを抜き出してはいけない")
    monkeypatch.setattr(generation, "extract_events", forbidden)
    store.replace_events("first", [])  # 最新の状態から始める
    assert store.get_node("first")["events_status"] is None
    fake_llm(monkeypatch, [
        call("update_scene", {"node_id": "first", "beat": "夜明けに村を出る", "reason": "時刻を足す"}),
        call("insert_scene", {"after_id": "first", "title": "峠", "beat": "峠で振り返る", "cast": ["aya"], "reason": "間を足す"}),
        {"content": "終わりました"},
    ])
    events = run(collect(store, True))
    changed = [e["changed"] for e in events if e.get("changed")]
    assert [c["action"] for c in changed] == ["update_scene", "insert_scene"]
    assert store.get_node("first")["beat"] == "夜明けに村を出る"
    assert store.get_node("first")["events_status"] == "stale"
    assert store.get_node(changed[1]["node_id"])["events_status"] == "missing"


def test_system_prompt_stays_the_same_when_scenes_are_added(store):
    """シーンを足してもシステムは変わらない(変わると llama-server が規則とツール定義を毎回読み直す)"""
    # 作業メモ(既定はオフ)をオンにすると、前回の照合からの差分がシステムの末尾に付く。変わるのはその末尾だけ
    store.set_settings({production_memory.KEY: "0"})
    policy = production.ProductionPolicy(store)
    before = production.build_messages(store, [], "追記して", True, policy, None, [], [])
    store.append_node({"id": "third", "title": "夜", "beat": "焚き火を囲む", "cast": ["aya"]})
    store.append_node({"id": "fourth", "title": "朝", "beat": "霧の中を歩く", "cast": ["aya"]})
    after = production.build_messages(store, [], "追記して", True, policy, None, [], [])
    assert before[0]["content"] == after[0]["content"]
    assert '"third"' in after[-1]["content"] and '"third"' not in before[-1]["content"]


def _reextract(store, node_ids):
    async def go():
        return [json.loads(raw.removeprefix("data: ")) async for raw in generation.reextract_stale(store, "fake", node_ids)]
    return run(go())


def test_reextract_stale_only_touches_marked_scenes_in_story_order(store, monkeypatch):
    order = []
    async def extract(candidate, base_url, node_id):
        order.append(node_id)
        return candidate.replace_events(node_id, [{"type": "memory_add", "source": "llm", "payload": {
            "char": "aya", "content": candidate.get_node(node_id)["beat"], "importance": 0.8}}])
    monkeypatch.setattr(generation, "extract_events", extract)
    store.append_node({"id": "kept", "title": "夜", "beat": "眠る", "cast": ["aya"]})
    store.replace_events("kept", [{"type": "memory_add", "source": "user", "payload": {
        "char": "aya", "content": "作者が書いた記憶", "importance": 0.5}}])
    events = _reextract(store, ["last", "kept", "first", "missing-id"])
    assert order == ["first", "last"]  # 親が先。印の無いシーンと無いシーンは触らない
    assert events[-1] == {"stage": "done", "total": 2, "failed": [], "skipped": []}
    assert store.get_node("first")["events_status"] is None and store.get_node("last")["events_status"] is None
    assert store.get_node("first")["events"][0]["payload"]["content"] == "村を出る"
    assert store.get_node("kept")["events"][0]["payload"]["content"] == "作者が書いた記憶"


@pytest.mark.parametrize("change", ["text", "events", "delete"])
def test_reextract_stale_does_not_overwrite_what_the_author_changed_meanwhile(store, monkeypatch, change):
    async def extract(candidate, base_url, node_id):
        # LLM を待つ間に、作者が同じシーンを触る
        if change == "text":
            store.update_node("first", {"beat": "作者が書き直した本文"})
        elif change == "events":
            store.replace_events("first", [{"type": "memory_add", "source": "user", "payload": {
                "char": "aya", "content": "作者が書いた記憶", "importance": 0.5}}])
        else:
            store.delete_node("first")
        return candidate.replace_events(node_id, [{"type": "memory_add", "source": "llm", "payload": {
            "char": "aya", "content": "古い本文から抜き出した記憶", "importance": 0.8}}])
    monkeypatch.setattr(generation, "extract_events", extract)
    done = _reextract(store, ["first"])[-1]
    assert done["failed"] == [] and [s["node_id"] for s in done["skipped"]] == ["first"]
    node = store.get_node("first")
    if change == "text":
        assert node["events"] == [] and node["events_status"] == "missing"  # 印が残り、次に拾える
    elif change == "events":
        assert [e["payload"]["content"] for e in node["events"]] == ["作者が書いた記憶"]
    else:
        assert node is None


def test_reextract_stale_keeps_the_mark_when_validation_fails(store, monkeypatch):
    async def extract(candidate, base_url, node_id):
        return candidate.replace_events(node_id, [{"type": "memory_add", "source": "llm", "payload": {
            "char": "nobody", "content": "未登録の人物の記憶", "importance": 0.8}}])
    monkeypatch.setattr(generation, "extract_events", extract)
    done = _reextract(store, ["first"])[-1]
    assert [f["node_id"] for f in done["failed"]] == ["first"] and "検証に失敗" in done["failed"][0]["error"]
    node = store.get_node("first")
    assert node["events"] == [] and node["events_status"] == "missing"


def test_reextract_api_only_stale(store, monkeypatch):
    import app as api
    monkeypatch.setattr(api, "store", store)
    async def ensure(settings):
        return "fake"
    monkeypatch.setattr(api.llama, "ensure_running", ensure)
    async def no_snapshot(*args, **kwargs):
        return None
    monkeypatch.setattr(api.snapshots, "auto", no_snapshot)
    fake_extraction(monkeypatch)
    store.replace_events("last", [])
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            res = await client.post("/nodes/reextract", json={"node_ids": ["first", "last"], "only_stale": True})
            assert res.status_code == 200
            return [json.loads(line.removeprefix("data: ")) for line in res.text.split("\n\n") if line.strip()]
    events = run(check())
    assert [e["node_id"] for e in events if e.get("stage") == "node"] == ["first"]
    assert store.get_node("last")["events"] == []


def test_reads_are_refreshed_after_a_write_instead_of_dropped(store, monkeypatch):
    """変更が確定しても、読んであった本文は変更後の内容で次の判断に渡る(読み直しに 1 ステップ使わせない)。"""
    fake_extraction(monkeypatch)
    prompts = []
    async def model(messages, **kwargs):
        prompts.append(messages[-1]["content"])
        if len(prompts) == 1:
            yield "done", call("get_beats", {"node_ids": ["first", "last"]})
        elif len(prompts) == 2:
            yield "done", call("update_scene", {"node_id": "first", "beat": "夜明け前に村を出る", "reason": "時刻を足す"})
        else:
            yield "done", {"content": "直しました"}
    monkeypatch.setattr(llm, "chat_stream_tools", model)
    run(collect(store, True))
    recent = json.loads(prompts[2].split("直近の取得結果: ", 1)[1].split("\n次の判断: ", 1)[0])
    read = next(item for item in recent if item["tool"] == "get_beats")
    assert read["state"] == production.REFRESHED_STATE and "args" not in read
    beats = {b["node_id"]: b["beat"] for b in read["result"]["beats"]}
    # 直したシーンは変更後、触っていないシーンはそのまま。変更前の本文は残らない
    assert beats == {"first": "夜明け前に村を出る", "last": "村に戻る"}


def test_refresh_drops_reads_that_no_longer_resolve(store):
    results = [{"tool": "get_beats", "args": {"node_ids": ["gone"]}, "result": {"beats": []}},
               {"tool": "search_memories", "args": {"query": "村"}, "result": {"memories": []}},
               {"tool": "get_beats", "result": {"beats": []}}]
    assert production.refresh_reads(store, results) == []


def test_write_results_do_not_push_reads_out_of_the_recent_window():
    read = {"tool": "get_beats", "args": {}, "result": {"beats": []}}
    reread = {"tool": "get_beats", "args": {}, "result": {"beats": []}}
    library = {"tool": "read_library", "args": {"kind": "place"}, "result": {"items": []}}
    others = [{"tool": name, "args": {}, "result": {}} for name in ("create_chapter", "use_tools", "create_place", "insert_scene")]
    kept = production.recent_reads([read, library, *others, reread])
    # 読み取りは変更の結果に押し出されず、同じ読み取りは新しい方だけ。変更の結果などは直近 2 件
    assert kept == [library, *others[-2:], reread]


def test_recent_results_budget_grows_with_the_server_ctx():
    """ctx が大きいサーバーでは、章 1 つぶんの本文を前半・後半とも全文で次の判断に渡す。"""
    chunk = lambda start: {"tool": "get_beats", "args": {"from_index": start},
                           "result": {"beats": [{"node_id": f"s{start}", "title": "場面", "beat": "本文" * 3500}]}}
    reads = [chunk(1), chunk(10), chunk(19), chunk(28)]
    # 既定(ctx 不明・小さい ctx): 今までどおり直近 3 件で、全文は新しい 1 件だけ
    small = production.fit_recent_results(production.recent_reads(reads, 16384), 16384)
    assert len(small) == 3 and ["omitted" in item["result"] for item in small] == [True, True, False]
    # ctx 65536: 4 件とも残り、全文のまま
    large = production.fit_recent_results(production.recent_reads(reads, 65536), 65536)
    assert large == reads
    assert production.recent_budget(None) == production.RECENT_RESULTS_CHAR_BUDGET


def test_repeated_chapter_structure_is_kept_once():
    chapters = lambda: {"tool": "read_chapters", "args": {}, "result": {"chapters": []}}
    first, again = chapters(), chapters()
    beats = {"tool": "get_beats", "args": {"from_index": 1}, "result": {"beats": []}}
    assert production.recent_reads([first, beats, again]) == [beats, again]


def test_get_beats_returns_more_per_read_on_a_large_ctx(store):
    """ctx が大きいサーバーでは、長い章の本文を 1 回の読み取りで返す(分けて読ませない)。"""
    for i in range(14):
        store.append_node({"id": f"long{i}", "title": f"場面{i}", "beat": "本文" * 400, "cast": ["aya"]})
    small = production.run_read(store, "get_beats", {}, 16384)
    large = production.run_read(store, "get_beats", {}, 65536)
    assert small["truncated"]["remaining"] > 0 and len(small["beats"]) < small["total"]
    assert "truncated" not in large and len(large["beats"]) == large["total"] == 16
    assert production.beats_read_budget(None) == production.chat_agent.GET_BEATS_CHAR_BUDGET


def test_the_approved_proposal_reaches_the_executing_step_in_full(store):
    """「この案で進めて」: 直前の応答(案)は切らずに渡し、作業が進んで直近の枠から外れても残す。"""
    proposal = "整えた本文の案:\\n" + "".join(f"第{i}文。" for i in range(1, 601)) + "\\n直した点: 重複を削った。"
    history = [{"role": "user", "content": "古い相談"}, {"role": "assistant", "content": "古い長い返事" * 500},
               {"role": "user", "content": "文章を整える"}, {"role": "assistant", "content": proposal},
               {"role": "user", "content": "この案で進めて", "execute": True}]
    def sent(items):
        messages = production.build_messages(store, items, "この案で進めて", True, production.ProductionPolicy(store), None, [], [])
        return [m["content"] for m in messages if m["role"] == "assistant"]
    assert len(proposal) > production.PAST_MESSAGE_LIMIT
    first = sent(history)
    assert first[-1] == proposal and first[0].endswith("(以下省略)")  # 案は全文、ほかの過去の発言は今までどおり切る
    # 作業中の報告が 12 件を超えても、案は残る
    later = history + [{"role": "assistant", "content": f"報告{i}"} for i in range(14)]
    assert sent(later)[0] == proposal and len(sent(later)) == 13


def test_rereading_after_manual_edit_returns_the_edited_text(store, monkeypatch):
    """手動編集の前に読んだシーンを読み直したら、控えた古い結果ではなく、直した後の本文を返す。"""
    read = call("get_beats", {"node_ids": ["first"]})
    prompts = []

    async def model(messages, **kwargs):
        prompts.append(json.dumps(messages, ensure_ascii=False))
        if len(prompts) == 2:
            active = production.gate.run
            active.set_paused(True)
            node_operations.update(store, "first", {"beat": "作者が手で直した本文"})
            active.set_paused(False)
        yield "done", read if len(prompts) in (1, 3) else {"content": "終わり"}

    monkeypatch.setattr(llm, "chat_stream_tools", model)
    run(collect(store, True))
    assert "作者が手で直した本文" in prompts[3] and "村を出る" not in prompts[3]


def test_inferred_setting_does_not_block_the_rest_of_the_response(store, monkeypatch):
    """1 つの応答で「シーンの追加」と「前後のシーンの編集」が来たとき、追加のあとの推測で 2 つ目を止めない。"""
    store.create_place({"id": "port", "name": "港"})

    async def suggest(s, base_url, node_id, beat, field, **kwargs):
        if field == "elapsed":
            return {"found": True, "elapsed_unit": "day", "elapsed_count": 2, "label": "2日後", "evidence": "二日後"}
        return {"found": True, "location": "port", "label": "港", "evidence": "港"}

    monkeypatch.setattr(generation, "suggest_scene_setting", suggest)
    both = {"content": "", "tool_calls": [
        *call("insert_scene", {"after_id": "first", "title": "港", "beat": "二日後、アヤは港に着いた。", "cast": ["aya"],
                               "reason": "追加"})["tool_calls"],
        *call("update_scene", {"node_id": "last", "beat": "村に戻る。灯りが見えた。", "reason": "続き"})["tool_calls"]]}
    responses = iter([both, {"content": "終わり"}])

    async def model(messages, **kwargs):
        yield "done", next(responses)

    monkeypatch.setattr(llm, "chat_stream_tools", model)
    events = run(collect(store, True))
    assert [e["changed"]["action"] for e in events if "changed" in e] == ["insert_scene", "update_scene"]
    assert not any("tool_error" in e for e in events)
    assert store.get_node("last")["beat"] == "村に戻る。灯りが見えた。"


@pytest.mark.parametrize("edit,expected", [
    ({"location": "hill"}, "hill"), ({"beat": "別の本文"}, None), ({"title": "改題"}, "port")])
def test_inference_does_not_overwrite_what_the_author_decided_meanwhile(store, monkeypatch, edit, expected):
    store.create_place({"id": "port", "name": "港"})
    store.create_place({"id": "hill", "name": "丘"})

    async def suggest(s, base_url, node_id, beat, field, **kwargs):
        store.update_node(node_id, edit)
        return {"found": True, "location": "port", "label": "港", "evidence": "港"}

    monkeypatch.setattr(generation, "suggest_scene_setting", suggest)
    inferred = run(production.infer_scene_setting(store, "fake", "last", {"elapsed_unit": "day"}))
    assert store.get_node("last")["location"] == expected
    assert ("location" in inferred) is (expected == "port")
