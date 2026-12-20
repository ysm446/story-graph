import asyncio
import json

import pytest

import chat_agent
import db
import embed
import llm as llm_mod
from store import Store


STATE_MEMORY_SAMPLE = 20  # 記憶の絞り込みを確かめるために足す件数(上限より多くする)


@pytest.fixture
def store(monkeypatch):
    monkeypatch.setattr(embed, "available", lambda: False)
    monkeypatch.setattr(embed, "is_ready", lambda: False)
    s = Store(db.connect(":memory:"))
    s.create_character({"name": "アヤ", "id": "aya"})
    s.create_character({"name": "ケン", "id": "ken"})
    s.append_node({"beat": "出会い", "cast": ["aya", "ken"], "title": "第一話"}, [
        {"type": "char_introduce", "payload": {"char": "aya"}},
        {"type": "char_introduce", "payload": {"char": "ken"}},
        {"type": "memory_add", "payload": {"char": "aya", "content": "石橋でケンの裏切りを知った", "importance": 0.9}},
    ])
    s.append_node({"beat": "対峙", "cast": ["aya", "ken"], "title": "第二話"})
    s.append_node({"beat": "決着", "cast": ["aya", "ken"], "title": "第三話"})
    return s


def collect_sse(agen):
    async def run():
        return [json.loads(chunk.removeprefix("data: ").strip()) async for chunk in agen]

    return asyncio.run(run())


def _tool_call(name, args, call_id="tc1"):
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": json.dumps(args)}}


def _fake_stream(results):
    """chat_stream_tools のモック。呼び出しごとに results を順に消費し、
    content をデルタとして流してから done を返す async generator を作る。"""
    calls = {"n": 0}

    def fake(messages, **kwargs):
        result = results[min(calls["n"], len(results) - 1)]
        calls["n"] += 1

        async def gen():
            if result.get("content"):
                yield ("content", result["content"])
            yield ("done", result)

        return gen()

    return fake


def test_scope_upto_limits_beats(store):
    anchor = store.canon_path()[1]  # 第二話まで
    path = chat_agent._visible_path(store, anchor, "upto")
    result = chat_agent._tool_get_beats(store, path, {})
    assert result["total"] == 2
    assert [b["title"] for b in result["beats"]] == ["第一話", "第二話"]
    # all なら全件
    all_path = chat_agent._visible_path(store, anchor, "all")
    assert chat_agent._tool_get_beats(store, all_path, {})["total"] == 3


def test_get_state_resolves_names_and_memory_contents(store):
    """state の ID(キャラ / 記憶)を名前と本文に解決してから返す。"""
    result = chat_agent._tool_get_state(store, store.canon_path(), {})
    aya = result["chars"]["aya"]
    assert aya["name"] == "アヤ"
    assert aya["memories"]["total"] == 1
    assert [m["content"] for m in aya["memories"]["recent"]] == ["石橋でケンの裏切りを知った"]
    # char_id 指定でも同じ形(記憶は絞らない)
    single = chat_agent._tool_get_state(store, store.canon_path(), {"char_id": "aya"})
    assert single["char"] == "aya"
    assert single["state"]["memories"]["recent"][0]["content"] == "石橋でケンの裏切りを知った"


def test_all_scope_includes_branches_islands_and_connections(store):
    canon = store.canon_path()
    branch = store.append_node({"beat": "別の道", "title": "枝の話"}, parent_id=canon[0])
    island = store.append_node({"beat": "独立した草案", "title": "島の話"}, detached=True)
    path = chat_agent._visible_path(store, canon[0], "all")
    result = chat_agent.dispatch_tool(store, "get_beats", {}, path, "all")
    assert {b["node_id"] for b in result["beats"]} == set(canon + [branch["id"], island["id"]])
    graph = chat_agent._story_graph(store)
    assert {"from_node": canon[0], "to_node": branch["id"]} in graph["edges"]
    assert not any(island["id"] in e.values() for e in graph["edges"])
    assert graph["canon_path"] == canon
    assert len(graph["nodes"]) == store.conn.execute("SELECT COUNT(*) FROM nodes").fetchone()[0]
    system = chat_agent.build_system(store, path, "all")
    assert json.dumps(graph, ensure_ascii=False) in system
    selected = chat_agent.dispatch_tool(store, "get_beats", {"node_ids": [island["id"]]}, path, "all")
    assert [b["node_id"] for b in selected["beats"]] == [island["id"]]
    limited = chat_agent._visible_path(store, canon[0], "upto")
    assert branch["id"] not in chat_agent.build_system(store, limited, "upto")
    assert "error" in chat_agent.dispatch_tool(store, "get_beats", {"node_ids": [branch["id"]]}, limited, "upto")


def test_all_scope_beats_follow_the_flow_not_creation_order(store):
    """後から途中へ挿入したシーンも、流れの位置に並べて前後を添える。"""
    canon = store.canon_path()
    inserted = store.insert_node_after(canon[0], {"beat": "間の出来事", "title": "第一話半"})
    branch = store.append_node({"beat": "別の道", "title": "枝の話"}, parent_id=canon[0])
    island = store.append_node({"beat": "独立した草案", "title": "島の話"}, detached=True)
    group = store.create_group("序章", [canon[0], inserted["id"]])
    result = chat_agent.dispatch_tool(store, "get_beats", {}, canon, "all")
    beats = {b["node_id"]: b for b in result["beats"]}
    # 正史 → 枝 → 未接続。作成順(第一話半が末尾側)にはならない
    assert [b["node_id"] for b in result["beats"]] == [canon[0], inserted["id"], canon[1], canon[2], branch["id"], island["id"]]
    assert beats[inserted["id"]]["prev"]["node_id"] == canon[0]
    assert {n["node_id"] for n in beats[canon[0]]["next"]} == {inserted["id"], branch["id"]}
    # 章の出口・入口マーカーは飛ばして、シーン同士の前後を返す
    assert beats[canon[1]]["prev"] == {"node_id": inserted["id"], "title": "第一話半"}
    assert [n["node_id"] for n in beats[inserted["id"]]["next"]] == [canon[1]]
    assert beats[island["id"]]["prev"] is None and beats[island["id"]]["next"] == []
    # node_ids を逆順で指定しても、流れの順で返す
    picked = chat_agent.dispatch_tool(store, "get_beats", {"node_ids": [inserted["id"], canon[0]]}, canon, "all")
    assert [b["node_id"] for b in picked["beats"]] == [canon[0], inserted["id"]]
    import production_chapters
    chapter = next(c for c in production_chapters.read(store)["chapters"] if c["id"] == group["id"])
    assert [(s["id"], s["on_route"], s["prev_id"]) for s in chapter["scenes"]] == [
        (canon[0], True, None), (inserted["id"], True, canon[0])]


def test_get_beats_skips_markers_and_names_unknown_ids(store):
    """章の入口・出口が混ざっても本文は返す。存在しないIDは、どれが問題かを添えて断る。"""
    canon = store.canon_path()
    group = store.create_group("序章", [canon[0]])
    result = chat_agent.dispatch_tool(
        store, "get_beats", {"node_ids": [group["in_id"], canon[0], group["out_id"]]}, canon, "all")
    assert [b["node_id"] for b in result["beats"]] == [canon[0]]
    assert [(s["node_id"], s["kind"]) for s in result["skipped"]] == [
        (group["in_id"], "chapter_in"), (group["out_id"], "chapter_out")]
    assert "章の入口" in result["skipped"][0]["reason"]
    assert "skipped" not in chat_agent.dispatch_tool(store, "get_beats", {"node_ids": [canon[0]]}, canon, "all")
    missing = chat_agent.dispatch_tool(store, "get_beats", {"node_ids": [canon[0], "missing"]}, canon, "all")
    assert "missing" in missing["error"] and canon[0] not in missing["error"]
    assert "error" in chat_agent.dispatch_tool(store, "get_beats", {"node_ids": "x"}, canon, "all")


def test_recent_reads_keep_the_chapter_structure():
    import production_agent
    chapters = {"tool": "read_chapters", "result": {"chapters": []}}
    beats = [{"tool": "get_beats", "result": {"beats": [i]}} for i in range(4)]
    assert production_agent.recent_reads([chapters, *beats]) == [chapters, *beats[1:]]
    assert production_agent.recent_reads(beats) == beats[1:]


def test_branch_state_and_memory_origins_stay_separate(store):
    canon = store.canon_path()
    branch = store.append_node({"beat": "枝だけの秘密", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "枝だけの秘密を聞いた", "importance": 0.9}},
    ], parent_id=canon[0])
    path = chat_agent._visible_path(store, canon[0], "all")
    state = chat_agent.dispatch_tool(store, "get_state", {"node_id": branch["id"], "char_id": "aya"}, path, "all")
    assert state["node_id"] == branch["id"]
    assert state["state"]["memories"]["total"] == 2
    default = chat_agent.dispatch_tool(store, "get_state", {"char_id": "aya"}, path, "all")
    assert default["node_id"] == canon[-1]
    assert default["state"]["memories"]["total"] == 1
    assert "error" in chat_agent.dispatch_tool(store, "get_state", {"node_id": branch["id"]}, canon, "upto")
    assert "error" in chat_agent.dispatch_tool(store, "get_state", {"node_id": "missing"}, path, "all")
    hits = chat_agent.dispatch_tool(store, "search_memories", {"query": "枝だけの秘密"}, path, "all")
    assert any(m["node_id"] == branch["id"] for m in hits["memories"])
    limited = chat_agent.dispatch_tool(store, "search_memories", {"query": "枝だけの秘密"}, canon, "upto")
    assert all(m["node_id"] != branch["id"] for m in limited["memories"])


def test_get_state_relationship_target_has_name_and_no_event_ids(store):
    store.append_node({"beat": "和解", "cast": ["aya", "ken"], "title": "第四話"}, [
        {"type": "relationship_update",
         "payload": {"char": "aya", "target": "ken", "delta": 0.5, "label": "許した"}},
    ])
    rel = chat_agent._tool_get_state(store, store.canon_path(), {})["chars"]["aya"]["relationships"]["ken"]
    assert rel["name"] == "ケン"
    assert rel["label"] == "許した"
    assert rel["updates"] == 1
    assert "reasons" not in rel  # event_id は LLM から引けないので載せない


def test_get_state_overview_limits_memories_per_char(store):
    for i in range(STATE_MEMORY_SAMPLE):
        store.append_node({"beat": f"追加{i}", "cast": ["aya"], "title": f"追加{i}"}, [
            {"type": "memory_add", "payload": {"char": "aya", "content": f"出来事{i}", "importance": 0.1}},
        ])
    aya = chat_agent._tool_get_state(store, store.canon_path(), {})["chars"]["aya"]["memories"]
    shown = len(aya.get("important") or []) + len(aya["recent"])
    assert shown <= chat_agent.STATE_OVERVIEW_MEMORIES * 2
    assert aya["total"] == STATE_MEMORY_SAMPLE + 1
    assert aya["omitted"] == aya["total"] - shown
    # char_id 指定なら絞らない(キャラモードと同じ上限まで載る)
    full = chat_agent._tool_get_state(store, store.canon_path(), {"char_id": "aya"})["state"]["memories"]
    assert len(full.get("important") or []) + len(full["recent"]) == chat_agent.CHARACTER_MEMORY_LIMIT


def test_tool_loop_and_persistence(store, monkeypatch):
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([
            {
                "content": "",
                "tool_calls": [_tool_call("get_beats", {"from_index": 1, "to_index": 2})],
                "message": {"role": "assistant", "content": None,
                            "tool_calls": [_tool_call("get_beats", {"from_index": 1, "to_index": 2})]},
            },
            {"content": "第二話まで確認しました。", "tool_calls": None,
             "message": {"role": "assistant", "content": "第二話まで確認しました。"}},
        ]),
    )
    anchor = store.canon_path()[1]
    events = collect_sse(chat_agent.chat_stream(store, "http://fake", None, anchor, "upto", "状況を教えて"))
    assert any("tool_call" in e for e in events)
    # 回答はデルタとしてもストリームされる
    assert "".join(e["delta"] for e in events if "delta" in e) == "第二話まで確認しました。"
    final = events[-1]
    assert final["answer"] == "第二話まで確認しました。"
    # 永続化: 履歴に user / assistant(tool_calls) / tool / assistant が残る
    chat = store.get_chat(final["chat_id"])
    roles = [m["role"] for m in chat["messages"]]
    assert roles == ["user", "assistant", "tool", "assistant"]
    assert chat["anchor_node"] == anchor
    assert chat["scope"] == "upto"


def test_broken_tool_args_return_an_error_instead_of_running_with_no_args(store, monkeypatch):
    # 引数の JSON が壊れていたら、空の引数で get_beats(全件)を実行せず、エラーとしてモデルへ返す
    broken = {"id": "tc1", "type": "function", "function": {"name": "get_beats", "arguments": '{"node_ids": ["a'}}
    monkeypatch.setattr(llm_mod, "chat_stream_tools", _fake_stream([
        {"content": "", "tool_calls": [broken], "stats": {"finish_reason": "length"},
         "message": {"role": "assistant", "content": None, "tool_calls": [broken]}},
        {"content": "読み直します", "tool_calls": None, "message": {"role": "assistant", "content": "読み直します"}},
    ]))
    events = collect_sse(chat_agent.chat_stream(store, "http://fake", None, None, "all", "全体を見て"))
    assert [e["tool_result"]["is_error"] for e in events if "tool_result" in e] == [True]
    tool = next(m for m in store.get_chat(events[-1]["chat_id"])["messages"] if m["role"] == "tool")
    payload = json.loads(tool["content"])
    assert "beats" not in payload and "長さ上限で途切れました" in payload["error"]


def test_get_beats_stops_at_the_char_budget_and_points_to_the_rest(store, monkeypatch):
    monkeypatch.setattr(chat_agent, "GET_BEATS_CHAR_BUDGET", 2)
    path = store.canon_path()
    result = chat_agent._tool_get_beats(store, path, {})
    # 「出会い」(3 文字)で上限(2 文字)に届くので 1 件で止め、続きの位置を返す。少なくとも 1 件は返す
    assert [b["title"] for b in result["beats"]] == ["第一話"]
    assert result["truncated"]["next_from_index"] == 2 and result["truncated"]["remaining"] == 2
    rest = chat_agent._tool_get_beats(store, path, {"from_index": 2})
    assert [b["title"] for b in rest["beats"]] == ["第二話"] and rest["truncated"]["next_from_index"] == 3
    # 上限に届かなければ truncated は付かない
    monkeypatch.setattr(chat_agent, "GET_BEATS_CHAR_BUDGET", 6000)
    assert "truncated" not in chat_agent._tool_get_beats(store, path, {})


def test_past_turn_tool_results_are_folded_but_kept_in_storage(store, monkeypatch):
    # 以前のターンの長いツール結果は 1 行に畳んで送る。このターンの結果と保存内容はそのまま
    sent = []
    long_beat = "長い本文。" * 200
    store.update_node(store.canon_path()[0], {"beat": long_beat})
    call = _tool_call("get_beats", {"from_index": 1, "to_index": 1}, call_id="")  # id の無いサーバーでも名前を引く
    results = [
        {"content": "", "tool_calls": [call], "message": {"role": "assistant", "content": None, "tool_calls": [call]}},
        {"content": "読みました", "tool_calls": None, "message": {"role": "assistant", "content": "読みました"}},
    ]
    def capture(messages, **kwargs):
        sent.append([dict(m) for m in messages])
        return _fake_stream([results[(len(sent) - 1) % 2]])(messages)
    monkeypatch.setattr(llm_mod, "chat_stream_tools", capture)
    first = collect_sse(chat_agent.chat_stream(store, "http://fake", None, None, "all", "1話を読んで"))
    chat_id = first[-1]["chat_id"]
    # 同じターンの 2 回目の判断には全文が届く
    assert long_beat in json.dumps(sent[1], ensure_ascii=False)
    collect_sse(chat_agent.chat_stream(store, "http://fake", chat_id, None, "all", "続けて"))
    folded = next(m for m in sent[2] if m["role"] == "tool")
    assert long_beat not in folded["content"]
    assert "get_beats" in folded["content"] and "第一話" in folded["content"]
    saved = next(m for m in store.get_chat(chat_id)["messages"] if m["role"] == "tool")
    assert long_beat in saved["content"]
    # 使用量の表示も畳んだ後で数える
    assert long_beat not in chat_agent._usage_text(store, store.get_chat(chat_id), store.canon_path(), "all")


def test_prompt_messages_saved_but_not_sent(store, monkeypatch):
    # 返事には生成時に LLM へ送った内容(system + 履歴)の控えを保存する(UI の閲覧用)。
    # ただし次ターン以降の LLM 送信メッセージには混ぜない
    sent = []

    def capture(messages, **kwargs):
        sent.append([dict(m) for m in messages])

        async def gen():
            yield ("content", "回答")
            yield ("done", {"content": "回答", "tool_calls": None,
                            "message": {"role": "assistant", "content": "回答"}})

        return gen()

    monkeypatch.setattr(llm_mod, "chat_stream_tools", capture)
    anchor = store.canon_path()[1]
    events = collect_sse(chat_agent.chat_stream(store, "http://fake", None, anchor, "upto", "1回目"))
    chat_id = events[-1]["chat_id"]
    saved = store.get_chat(chat_id)["messages"]
    assert saved[-1]["role"] == "assistant"
    # 控えは実際の送信内容と一致する(system が先頭、その後にそれまでの履歴)
    assert saved[-1]["prompt_messages"] == sent[-1]
    assert saved[-1]["prompt_messages"][0]["role"] == "system"
    collect_sse(chat_agent.chat_stream(store, "http://fake", chat_id, None, "upto", "2回目"))
    assert sent[-1][0]["role"] == "system"
    # 控え(と旧形式の system_prompt)は送信から除外され、入れ子にもならない
    assert all("prompt_messages" not in m and "system_prompt" not in m for m in sent[-1])
    saved = store.get_chat(chat_id)["messages"]
    assert all("prompt_messages" not in m for m in saved[-1]["prompt_messages"])


def test_proposals_are_plain_text(store, monkeypatch):
    answer = "決裂: アヤはケンを追放する。\n和解: アヤはケンを赦す。"
    sent_tools = []

    async def respond(messages, **kwargs):
        sent_tools.extend(kwargs["tools"])
        yield ("content", answer)
        yield ("done", {"content": answer, "tool_calls": None,
                        "message": {"role": "assistant", "content": answer}})

    monkeypatch.setattr(llm_mod, "chat_stream_tools", respond)
    before = store.canon_path()
    events = collect_sse(chat_agent.chat_stream(store, "http://fake", None, None, "upto", "この先を2案提案して"))
    assert {tool["function"]["name"] for tool in sent_tools} == {
        "get_beats", "get_state", "search_memories", "search_setting_documents", "read_setting_document"
    }
    assert "".join(e.get("delta", "") for e in events) == answer
    assert not any("proposals" in e for e in events)
    saved = store.get_chat(events[-1]["chat_id"])["messages"]
    assert saved[-1]["content"] == answer
    assert store.canon_path() == before


def test_search_memories_tool_scope(store):
    path = chat_agent._visible_path(store, store.canon_path()[-1], "upto")
    result = chat_agent._tool_search_memories(store, path, "upto", {"query": "裏切り"})
    assert any("裏切り" in m["content"] for m in result["memories"])


def test_force_draft_insertion(store):
    tail = store.canon_path()[-1]
    node = store.append_node(
        {"beat": "提案から挿入", "cast": ["aya"], "title": "if 案"},
        parent_id=tail, force_draft=True,
    )
    assert node["status"] == "draft"
    # 正史は変わらない
    assert store.canon_path()[-1] == tail


def test_usage_text_includes_system_tools_and_history(store):
    path = store.canon_path()
    chat = store.create_chat(path[-1], "upto")
    tc = _tool_call("get_state", {})
    store.save_chat_messages(
        chat["id"],
        [
            {"role": "user", "content": "アヤの状態は?"},
            {"role": "assistant", "content": None, "tool_calls": [tc]},
            {"role": "tool", "tool_call_id": "tc1", "content": '{"chars": {}}'},
            {"role": "assistant", "content": "落ち着いています。"},
        ],
    )
    text = chat_agent._usage_text(store, store.get_chat(chat["id"]), path, "upto")
    assert "あなたは物語作りの相談相手です" in text  # システムプロンプト
    assert "search_memories" in text  # ツール定義
    assert "アヤの状態は?" in text  # ユーザー発言
    assert "get_state({})" in text  # tool_calls
    assert "落ち着いています。" in text  # 回答


def test_token_usage_falls_back_to_estimate_when_server_down(store, monkeypatch):
    async def unavailable(text, *, base_url, timeout=10.0):
        return None

    monkeypatch.setattr(llm_mod, "count_tokens", unavailable)
    usage = asyncio.run(chat_agent.token_usage(store, "http://fake", None, store.canon_path()[-1], "upto"))
    assert usage["estimated"] is True
    assert usage["token_count"] > 0


def test_token_usage_uses_tokenizer_when_available(store, monkeypatch):
    async def counted(text, *, base_url, timeout=10.0):
        return 1234

    monkeypatch.setattr(llm_mod, "count_tokens", counted)
    usage = asyncio.run(chat_agent.token_usage(store, "http://fake", None, store.canon_path()[-1], "upto"))
    assert usage == {"token_count": 1234, "estimated": False}


# ---- キャラクターと話す(キャラモード) --------------------------------

def test_character_system_prompt_contents(store):
    # 関係と facts を積んでからアンカー時点のプロンプトを確認する
    path = store.canon_path()
    store.replace_events(path[0], store.list_events(path[0]) + [
        {"type": "relationship_update", "payload": {"char": "aya", "target": "ken", "delta": -0.5, "reason": "裏切り", "label": "疑念"}},
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "石橋の町"}},
    ])
    text = chat_agent.build_character_system(store, path, "aya", "interview")
    assert "あなたは「アヤ」という人物です" in text
    assert "location: 石橋の町" in text
    assert "ケン" in text and "疑念" in text  # 相手は ID でなく名前で
    assert "石橋でケンの裏切りを知った" in text  # 記憶
    assert "インタビュー" in text  # interview 枠組み
    assert "get_beats" not in text  # シーン一覧は渡さない


def test_character_system_prompt_shows_others_appearance_not_profile(store):
    """関係の相手が何者か(犬など)を本人が分かるよう外見を添える。内面(profile)は渡さない。"""
    store.create_character({"id": "pochi", "name": "ポチ", "profile": "実は元軍用犬という秘密",
                            "appearance": "柴犬。茶色の毛に赤い首輪"})
    path = store.canon_path()
    store.replace_events(path[0], store.list_events(path[0]) + [
        {"type": "relationship_update", "payload": {"char": "aya", "target": "pochi", "delta": 0.7, "reason": "散歩", "label": "相棒"}},
    ])
    text = chat_agent.build_character_system(store, path, "aya", "interview")
    assert "ポチ(見た目: 柴犬。茶色の毛に赤い首輪)" in text
    assert "元軍用犬" not in text


def test_appearance_hint_is_short():
    hint = chat_agent.appearance_hint({"appearance": "あ" * 200})
    assert hint == "あ" * chat_agent.APPEARANCE_HINT_CHARS + "…"
    assert chat_agent.appearance_hint(None) == ""


def test_character_system_prompt_roleplay_frame(store):
    path = store.canon_path()
    text = chat_agent.build_character_system(store, path, "aya", "roleplay")
    assert "見知らぬ相手" in text
    assert "インタビュー" not in text


def test_character_system_prompt_keeps_recent_memories(store):
    """重要度の低い直近の記憶が、重要度上位に押し出されて消えないこと。

    章のまとめ(digest)のような importance 高めの記憶が溜まると、重要度だけの
    選抜では「少し前の出来事」が本文から落ちて本人が覚えていないことになる。
    """
    path = store.canon_path()
    # 第一話に重要度の高い記憶を大量に積む(15 件枠を埋め尽くす役)
    store.replace_events(path[0], store.list_events(path[0]) + [
        {"type": "memory_add", "payload": {"char": "aya", "content": f"重大な出来事{i}", "importance": 0.9}}
        for i in range(20)
    ])
    # 最新シーンに、重要度は低いが直近の記憶
    store.replace_events(path[-1], store.list_events(path[-1]) + [
        {"type": "memory_add", "payload": {"char": "aya", "content": "昨日ケンと橋で立ち話をした", "importance": 0.2}},
    ])
    text = chat_agent.build_character_system(store, path, "aya", "interview")
    assert "昨日ケンと橋で立ち話をした" in text
    assert "## 最近の出来事" in text
    assert "## 強く残っている記憶" in text
    # 本文に載るのは合計 15 件まで(節見出しと補足行は数えない)
    prefixes = ("- 重大な出来事", "- 昨日", "- 石橋")
    shown = [ln for ln in text.splitlines() if ln.startswith(prefixes)]
    assert len(shown) == chat_agent.CHARACTER_MEMORY_LIMIT
    assert "件ある" in text  # 残りは recall で、の案内


def test_character_system_prompt_single_section_when_all_fit(store):
    """記憶が枠に収まるときは 1 節のまま(節を分けない)。"""
    text = chat_agent.build_character_system(store, store.canon_path(), "aya", "interview")
    assert "## あなたの記憶" in text
    assert "## 最近の出来事" not in text
    assert "件ある" not in text


def test_character_system_prompt_tells_to_recall_first(store):
    """「無ければ知らないと答える」だけだと recall を呼ばずに打ち切る。"""
    text = chat_agent.build_character_system(store, store.canon_path(), "aya", "interview")
    assert "まず recall で思い出そうとする" in text


def test_character_chat_uses_recall_and_saves_char(store, monkeypatch):
    tc = _tool_call("recall", {"query": "裏切り"})
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([
            {"content": "", "tool_calls": [tc],
             "message": {"role": "assistant", "content": None, "tool_calls": [tc]}},
            {"content": "…あの日のことは忘れない。", "tool_calls": None,
             "message": {"role": "assistant", "content": "…あの日のことは忘れない。"}},
        ]),
    )
    events = collect_sse(
        chat_agent.chat_stream(store, "http://fake", None, store.canon_path()[-1], "upto",
                               "彼のことをどう思ってる?", char_id="aya", mode="interview")
    )
    chat_id = next(e["chat_id"] for e in events if "chat_id" in e)
    saved = store.get_chat(chat_id)
    assert saved["char_id"] == "aya"
    assert saved["mode"] == "interview"
    assert saved["scope"] == "upto"
    # recall の結果(tool メッセージ)に該当記憶が入っている
    tool_msg = next(m for m in saved["messages"] if m.get("role") == "tool")
    assert "裏切り" in tool_msg["content"]
    assert any(e.get("answer") for e in events)


def test_character_chat_rejects_other_tools(store, monkeypatch):
    tc = _tool_call("get_beats", {})
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([
            {"content": "", "tool_calls": [tc],
             "message": {"role": "assistant", "content": None, "tool_calls": [tc]}},
            {"content": "分からない。", "tool_calls": None,
             "message": {"role": "assistant", "content": "分からない。"}},
        ]),
    )
    events = collect_sse(
        chat_agent.chat_stream(store, "http://fake", None, store.canon_path()[-1], "upto",
                               "全シーンを教えて", char_id="aya", mode="interview")
    )
    assert any(e.get("tool_result", {}).get("is_error") for e in events if "tool_result" in e)


def test_token_usage_character_mode(store, monkeypatch):
    async def counted(text, *, base_url, timeout=10.0):
        # キャラモードのシステムが数える対象に入っていること
        assert "あなたは「アヤ」という人物です" in text
        assert "recall" in text
        return 500

    monkeypatch.setattr(llm_mod, "count_tokens", counted)
    usage = asyncio.run(chat_agent.token_usage(
        store, "http://fake", None, store.canon_path()[-1], "upto", char_id="aya"
    ))
    assert usage == {"token_count": 500, "estimated": False}


def test_set_chat_title_and_list(store):
    chat = store.create_chat(store.canon_path()[-1], "upto")
    store.save_chat_messages(chat["id"], [{"role": "user", "content": "冒頭の質問"}])
    assert store.get_chat(chat["id"])["title"] is None
    store.set_chat_title(chat["id"], "  裏切りの相談  ")
    assert store.get_chat(chat["id"])["title"] == "裏切りの相談"
    row = next(h for h in store.list_chats() if h["id"] == chat["id"])
    assert row["title"] == "裏切りの相談"
    assert row["snippet"] == "冒頭の質問"  # 見出しが無いときのフォールバック用に残る
    store.set_chat_title(chat["id"], "   ")  # 空にすると NULL に戻る
    assert store.get_chat(chat["id"])["title"] is None


def test_list_chats_backfills_legacy_snippet(store):
    """snippet 列の無かった頃のデータは、一覧を開いたとき一度だけ埋める
    (以後は messages をパースしない)。"""
    chat = store.create_chat(store.canon_path()[-1], "upto")
    store.save_chat_messages(chat["id"], [{"role": "user", "content": "昔の質問"}])
    # 旧データを再現(保存時の snippet を消す)
    store.conn.execute("UPDATE chats SET snippet = NULL WHERE id = ?", (chat["id"],))
    store.conn.commit()
    row = next(h for h in store.list_chats() if h["id"] == chat["id"])
    assert row["snippet"] == "昔の質問"
    # 埋め戻されている(次回からパース不要)
    stored = store.conn.execute(
        "SELECT snippet FROM chats WHERE id = ?", (chat["id"],)
    ).fetchone()
    assert stored["snippet"] == "昔の質問"


# ---- メッセージ操作(編集 / 再生成 / 削除) ----------------------------

def _two_turn_chat(store):
    """user / assistant(tool_calls) / tool / assistant / user / assistant の履歴"""
    chat = store.create_chat(store.canon_path()[-1], "upto")
    tc = _tool_call("get_state", {})
    store.save_chat_messages(chat["id"], [
        {"role": "user", "content": "1回目の質問"},
        {"role": "assistant", "content": None, "tool_calls": [tc]},
        {"role": "tool", "tool_call_id": "tc1", "content": "{}"},
        {"role": "assistant", "content": "1回目の回答"},
        {"role": "user", "content": "2回目の質問"},
        {"role": "assistant", "content": "2回目の回答"},
    ])
    return chat["id"]


def test_delete_turn_removes_user_and_responses(store):
    chat_id = _two_turn_chat(store)
    chat = store.delete_chat_turn(chat_id, 0, keep_user=False)
    assert [m.get("content") for m in chat["messages"]] == ["2回目の質問", "2回目の回答"]


def test_delete_answer_keeps_user_message(store):
    chat_id = _two_turn_chat(store)
    chat = store.delete_chat_turn(chat_id, 0, keep_user=True)
    contents = [m.get("content") for m in chat["messages"]]
    assert contents == ["1回目の質問", "2回目の質問", "2回目の回答"]  # ツール行も往復ごと消える


def test_delete_turn_rejects_non_user_index(store):
    chat_id = _two_turn_chat(store)
    assert store.delete_chat_turn(chat_id, 3, keep_user=False) is None  # assistant の位置


def test_set_message_content_keeps_answers(store):
    chat_id = _two_turn_chat(store)
    chat = store.set_chat_message_content(chat_id, 4, "2回目の質問(直した)")
    contents = [m.get("content") for m in chat["messages"]]
    assert contents[4] == "2回目の質問(直した)"
    assert contents[5] == "2回目の回答"  # 返事は残る
    assert len(contents) == 6
    assert store.set_chat_message_content(chat_id, 5, "x") is None  # assistant は書き換えない
    assert store.set_chat_message_content(chat_id, 9, "x") is None


def test_branch_chat_copies_history_up_to_index(store):
    chat_id = _two_turn_chat(store)
    store.set_chat_title(chat_id, "橋の相談")
    branched = store.branch_chat(chat_id, 0)  # user 発言の位置(返事は含めない)
    assert branched["id"] != chat_id
    assert [m.get("content") for m in branched["messages"]] == ["1回目の質問"]
    assert branched["title"] == "橋の相談 (分岐)"
    assert branched["anchor_node"] == store.get_chat(chat_id)["anchor_node"]
    assert len(store.get_chat(chat_id)["messages"]) == 6  # 元の会話は変わらない


def test_branch_chat_whole_turn_includes_tool_rows_and_answer(store):
    chat_id = _two_turn_chat(store)
    branched = store.branch_chat(chat_id, 0, whole_turn=True)
    assert [m.get("content") for m in branched["messages"]] == ["1回目の質問", None, "{}", "1回目の回答"]
    assert branched["title"] == "1回目の質問 (分岐)"  # 見出しが無ければ冒頭の発言
    assert store.branch_chat(chat_id, 6) is None  # 範囲外


def test_tool_limit_marker_is_not_a_turn_start(store):
    chat = store.create_chat(None, "upto")
    store.save_chat_messages(chat["id"], [
        {"role": "user", "content": "質問"},
        {"role": "user", "content": "(これ以上ツールは使えません。まとめてください)"},
        {"role": "assistant", "content": "回答"},
    ])
    result = store.delete_chat_turn(chat["id"], 0, keep_user=False)
    assert result["messages"] == []  # 内部指示ごと 1 往復として消える


def test_replace_from_rewinds_history(store, monkeypatch):
    chat_id = _two_turn_chat(store)
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([{"content": "作り直した回答", "tool_calls": None,
                      "message": {"role": "assistant", "content": "作り直した回答"}}]),
    )
    collect_sse(chat_agent.chat_stream(
        store, "http://fake", chat_id, None, "upto", "2回目の質問(修正)", replace_from=4
    ))
    contents = [m.get("content") for m in store.get_chat(chat_id)["messages"]]
    assert contents[:4] == ["1回目の質問", None, "{}", "1回目の回答"]  # 前半はそのまま
    assert contents[4:] == ["2回目の質問(修正)", "作り直した回答"]


def test_replace_turn_regenerates_only_that_answer(store, monkeypatch):
    """再生成は次の返事だけ差し替え、以降の往復は残す(2026-10-09 ユーザー決定)。"""
    chat_id = _two_turn_chat(store)
    seen: list[list[dict]] = []

    async def fake(messages, **_kw):
        seen.append(messages)
        yield "content", "作り直した回答"
        yield "done", {"content": "作り直した回答", "tool_calls": None,
                       "message": {"role": "assistant", "content": "作り直した回答"}}

    monkeypatch.setattr(llm_mod, "chat_stream_tools", fake)
    collect_sse(chat_agent.chat_stream(
        store, "http://fake", chat_id, None, "upto", "(無視される)", replace_turn=0
    ))
    contents = [m.get("content") for m in store.get_chat(chat_id)["messages"]]
    # 1 往復目のツール行と回答が新しい回答 1 件に置き換わり、2 往復目はそのまま
    assert contents == ["1回目の質問", "作り直した回答", "2回目の質問", "2回目の回答"]
    # 生成に渡した履歴はその発言まで(2 往復目は見せない)
    sent = [m.get("content") for m in seen[0] if m["role"] != "system"]
    assert sent == ["1回目の質問"]


def test_replace_turn_rejects_non_user_index(store, monkeypatch):
    chat_id = _two_turn_chat(store)
    events = collect_sse(chat_agent.chat_stream(
        store, "http://fake", chat_id, None, "upto", "x", replace_turn=1
    ))
    assert any("error" in e for e in events)
    assert len(store.get_chat(chat_id)["messages"]) == 6


def test_all_system_prompts_forbid_math_notation(store):
    """「A $\\to$ B」のような数式記法を 3 つのプロンプトすべてで禁じる(2026-10-09)。"""
    path = store.canon_path()
    for system in (
        chat_agent.build_system(store, path, "upto"),
        chat_agent.build_character_system(store, path, "aya", "interview"),
        chat_agent.build_room_system(store, path, "aya", ["aya", "ken"]),
    ):
        assert chat_agent.NO_MATH_RULE in system


def test_visible_path_falls_back_when_anchor_was_deleted(store):
    """保存済みチャットのアンカーが削除済みシーンを指していても、KeyError にせず
    正史全体を返す(2026-09-06 修正。delete_node は chats.anchor_node を掃除しない)。"""
    path = chat_agent._visible_path(store, "no-such-node", "upto")
    assert path == store.canon_path()
    assert chat_agent._tool_get_beats(store, path, {})["total"] == 3


# ---- キャラ同士の会話室(docs/design/chat.md §7) ------------------------


def test_room_system_prompt_replaces_frame_and_keeps_knowledge(store):
    path = store.canon_path()
    system = chat_agent.build_room_system(store, path, "aya", ["aya", "ken"])
    # 知識の節(記憶)はキャラチャットと同じものが載る
    assert "石橋でケンの裏切りを知った" in system
    # 枠組みは会話室用に差し替わる(インタビュー / 見知らぬ相手の文言は残らない)
    assert "ケンと同じ場所で言葉を交わしています" in system
    assert "インタビュー" not in system
    assert "見知らぬ相手" not in system
    assert system.count("## この会話について") == 1
    assert system.count("## 厳守すること") == 1


def test_room_system_prompt_shows_participants_appearance(store):
    """同じ場にいる相手は、関係が無くても見た目が分かる。"""
    store.create_character({"id": "pochi", "name": "ポチ", "appearance": "柴犬"})
    system = chat_agent.build_room_system(store, store.canon_path(), "aya", ["aya", "pochi"])
    assert "- ポチの見た目: 柴犬" in system


def test_room_transcript_is_from_speakers_point_of_view(store):
    history = [
        {"role": "user", "content": "再会の場面。まず挨拶から"},
        {"role": "assistant", "speaker": "aya", "content": "久しぶりね。"},
        {"role": "assistant", "speaker": "ken", "content": "……ああ。"},
        {"role": "user", "content": "アヤは石橋の件を切り出す"},
    ]
    msgs = chat_agent._room_transcript_messages(store, history, "aya")
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert "（演出: 再会の場面。まず挨拶から）" in msgs[0]["content"]
    assert msgs[1]["content"] == "久しぶりね。"
    # 相手の発言と次の指示は 1 つの user にまとまる
    assert "ケン「……ああ。」" in msgs[2]["content"]
    assert "（演出: アヤは石橋の件を切り出す）" in msgs[2]["content"]
    # 口火を切るとき(履歴が空)でも user で終わる
    first = chat_agent._room_transcript_messages(store, [], "ken")
    assert [m["role"] for m in first] == ["user"]


def test_next_room_speaker_round_robin():
    parts = ["aya", "ken", "mio"]
    assert chat_agent.next_room_speaker(parts, []) == "aya"
    assert chat_agent.next_room_speaker(parts, [{"role": "assistant", "speaker": "aya"}]) == "ken"
    assert chat_agent.next_room_speaker(parts, [{"role": "assistant", "speaker": "mio"}]) == "aya"
    # 参加者から外れた話者(削除済みなど)の後は先頭から
    assert chat_agent.next_room_speaker(parts, [{"role": "assistant", "speaker": "zzz"}]) == "aya"


def test_strip_speaker_prefix():
    assert chat_agent._strip_speaker_prefix("アヤ: 久しぶりね。", "アヤ") == "久しぶりね。"
    assert chat_agent._strip_speaker_prefix("アヤ「久しぶりね。」", "アヤ") == "久しぶりね。"
    assert chat_agent._strip_speaker_prefix("久しぶりね。「そう」と言った。", "アヤ") == "久しぶりね。「そう」と言った。"


def test_room_stream_alternates_speakers_and_saves_only_utterances(store, monkeypatch):
    tc = _tool_call("recall", {"query": "石橋"})
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([
            # 1 人目: recall してから話す
            {"content": "", "tool_calls": [tc], "message": {"role": "assistant", "content": None, "tool_calls": [tc]}},
            {"content": "アヤ: 久しぶりね。", "tool_calls": None, "message": {"role": "assistant", "content": "アヤ: 久しぶりね。"},
             "stats": {"tokens": 10, "elapsed_sec": 1.0}},
            # 2 人目
            {"content": "……ああ。", "tool_calls": None, "message": {"role": "assistant", "content": "……ああ。"}},
        ]),
    )
    anchor = store.canon_path()[-1]
    events = collect_sse(
        chat_agent.room_stream(store, "http://fake", None, anchor, ["aya", "ken"], "再会の場面", None, 2)
    )
    chat_id = next(e["chat_id"] for e in events if "chat_id" in e)
    speakers = [e["speaker"] for e in events if "turn" in e]
    assert speakers == ["aya", "ken"]
    utterances = [e["utterance"] for e in events if "utterance" in e]
    assert [u["speaker"] for u in utterances] == ["aya", "ken"]
    assert utterances[0]["text"] == "久しぶりね。"  # 接頭辞が落ちる
    assert events[-1] == {"done": True, "chat_id": chat_id}
    saved = store.get_chat(chat_id)
    assert saved["mode"] == "room"
    assert saved["participants"] == ["aya", "ken"]
    assert saved["scope"] == "upto"
    assert saved["char_id"] is None
    # 履歴は 演出指示 + 発言 2 つ。recall の往復は保存されず、控えに残る
    assert [m["role"] for m in saved["messages"]] == ["user", "assistant", "assistant"]
    assert saved["messages"][1]["speaker"] == "aya"
    assert saved["messages"][1]["tools_used"] == ["recall"]
    assert saved["messages"][1]["meta"]["tokens"] == 10
    assert any(m.get("role") == "tool" for m in saved["messages"][1]["prompt_messages"])
    # 2 人目のプロンプトには 1 人目の発言が「名前「…」」で届いている
    ken_prompt = saved["messages"][2]["prompt_messages"]
    assert any("アヤ「久しぶりね。」" in (m.get("content") or "") for m in ken_prompt)
    assert ken_prompt[0]["content"].startswith("あなたは「ケン」という人物です。")


def test_room_stream_speaker_override_then_round_robin(store, monkeypatch):
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([{"content": "ふむ。", "tool_calls": None, "message": {"role": "assistant", "content": "ふむ。"}}]),
    )
    anchor = store.canon_path()[-1]
    events = collect_sse(chat_agent.room_stream(store, "http://fake", None, anchor, ["aya", "ken"], None, "ken", 3))
    assert [e["speaker"] for e in events if "turn" in e] == ["ken", "aya", "ken"]
    chat_id = next(e["chat_id"] for e in events if "chat_id" in e)
    # 指示なしなので user は無い
    assert [m["role"] for m in store.get_chat(chat_id)["messages"]] == ["assistant"] * 3
    # 続き(既存チャット)は前の話者の次から
    events2 = collect_sse(chat_agent.room_stream(store, "http://fake", chat_id, None, None, None, None, 1))
    assert [e["speaker"] for e in events2 if "turn" in e] == ["aya"]


def test_room_stream_validates_participants(store):
    anchor = store.canon_path()[-1]
    one = collect_sse(chat_agent.room_stream(store, "http://fake", None, anchor, ["aya"], None, None, 1))
    assert "2 人以上" in one[-1]["error"]
    missing = collect_sse(chat_agent.room_stream(store, "http://fake", None, anchor, ["aya", "nobody"], None, None, 1))
    assert "nobody" in missing[-1]["error"]
    assert store.list_chats() == []  # 失敗時はチャットを作らない


def test_room_turns_are_capped(store, monkeypatch):
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([{"content": "…", "tool_calls": None, "message": {"role": "assistant", "content": "…"}}]),
    )
    events = collect_sse(
        chat_agent.room_stream(store, "http://fake", None, store.canon_path()[-1], ["aya", "ken"], None, None, 100)
    )
    assert len([e for e in events if "utterance" in e]) == chat_agent.MAX_ROOM_TURNS


def test_room_list_and_delete_message(store):
    chat = store.create_chat(store.canon_path()[-1], "upto", mode="room", participants=["aya", "ken"])
    store.save_chat_messages(chat["id"], [
        {"role": "user", "content": "指示"},
        {"role": "assistant", "speaker": "aya", "content": "a"},
        {"role": "assistant", "speaker": "ken", "content": "k"},
    ])
    listed = store.list_chats()[0]
    assert listed["mode"] == "room"
    assert listed["participants"] == ["aya", "ken"]
    assert listed["participant_names"] == ["アヤ", "ケン"]
    # 1 件だけ消す(往復ではなく)
    after = store.delete_chat_message(chat["id"], 1)
    assert [m.get("speaker", m["role"]) for m in after["messages"]] == ["user", "ken"]
    assert store.delete_chat_message(chat["id"], 5) is None


def test_token_usage_room_uses_longest_participant(store, monkeypatch):
    seen = {}

    async def fake_count(text, base_url):
        seen["text"] = text
        return 123

    monkeypatch.setattr(llm_mod, "count_tokens", fake_count)
    usage = asyncio.run(
        chat_agent.token_usage(store, "http://fake", None, store.canon_path()[-1], "upto", None, "room", ["aya", "ken"])
    )
    assert usage == {"token_count": 123, "estimated": False}
    # アヤは記憶を持つのでシステムプロンプトが長い → アヤ分で数える
    assert "石橋でケンの裏切りを知った" in seen["text"]
    assert "と同じ場所で言葉を交わしています" in seen["text"]


def test_room_replace_from_rewinds_and_recounts_speaker(store, monkeypatch):
    monkeypatch.setattr(
        llm_mod,
        "chat_stream_tools",
        _fake_stream([{"content": "ふむ。", "tool_calls": None, "message": {"role": "assistant", "content": "ふむ。"}}]),
    )
    anchor = store.canon_path()[-1]
    events = collect_sse(chat_agent.room_stream(store, "http://fake", None, anchor, ["aya", "ken"], "挨拶", None, 2))
    chat_id = next(e["chat_id"] for e in events if "chat_id" in e)
    assert [m.get("speaker", m["role"]) for m in store.get_chat(chat_id)["messages"]] == ["user", "aya", "ken"]
    # 作り直し: 指示(index 0)は残し、以降を捨てて進める → 話者は先頭から数え直す
    events = collect_sse(chat_agent.room_stream(store, "http://fake", chat_id, None, None, None, None, 1, replace_from=1))
    assert [e["speaker"] for e in events if "turn" in e] == ["aya"]
    assert [m.get("speaker", m["role"]) for m in store.get_chat(chat_id)["messages"]] == ["user", "aya"]
    # 編集: 指示そのものを置き換える
    events = collect_sse(chat_agent.room_stream(store, "http://fake", chat_id, None, None, "再会", None, 1, replace_from=0))
    saved = store.get_chat(chat_id)["messages"]
    assert [m.get("speaker", m["role"]) for m in saved] == ["user", "aya"]
    assert saved[0]["content"] == "再会"



def test_graph_summary_distinguishes_fork_from_branch_and_counts_scenes(store):
    a, b, c = store.canon_path()
    store.append_node({"id": "branch", "beat": "別案"}, parent_id=a, force_draft=True)
    store.create_group("第一章", [a, b, c, "branch"])
    store.append_node({"id": "island", "beat": "未接続"}, detached=True)
    graph = chat_agent._story_graph(store)
    assert graph["counts"] == {"all_scenes": 5, "canon_scenes": 3, "all_chapters": 1, "canon_chapters": 1}
    assert {"from_node": a, "branch_root": "branch"} in graph["branch_entries"]
    assert "island" in graph["detached_roots"]
    assert graph["nodes"][0]["group_id"] is None  # はじまりは章の外
    assert len(graph["groups"]) == 1
    assert "branch_entries" not in chat_agent.build_system(store, [a], "upto")


def test_graph_summary_counts_chapters_without_counting_markers_as_scenes(store):
    path = store.canon_path()
    for i, nid in enumerate(path):
        store.create_group(f"第{i+1}章", [nid])
    graph = chat_agent._story_graph(store)
    assert graph["counts"]["canon_chapters"] == 3
    assert graph["counts"]["canon_scenes"] == 3
    assert len(graph["nodes"]) > 3
    assert graph["branch_entries"] == []



def test_graph_summary_uses_same_fallback_as_canon_when_ending_is_unrooted(store):
    path = store.canon_path()
    store.create_group("本編", path)
    ending = store.active_ending()
    # 接続を編集している途中の互換状態。Storeの正史取得と集計を一致させる。
    store.conn.execute("DELETE FROM edges WHERE to_node = ?", (ending,))
    store.conn.commit()
    graph = chat_agent._story_graph(store)
    assert graph["canon_path"] == path
    assert graph["counts"]["canon_chapters"] == 1
    assert graph["counts"]["canon_scenes"] == 3
    assert ending in graph["detached_roots"]


def test_author_rules_apply_only_to_production_agent(store):
    import production_agent
    import chat_rules
    rule = "シーン本文は600文字程度。小説ではなく指示書形式で書く。"
    baseline = chat_agent.build_system(store, store.canon_path(), "all")
    store.set_settings({chat_rules.KEY: rule})
    for scope in ("upto", "all"):
        assert rule not in chat_agent.build_system(store, store.canon_path(), scope)
    for execute in (False, True):
        messages = production_agent.build_messages(store, [], "場面を考える", execute,
            production_agent.ProductionPolicy(store), None, [], [])
        assert messages[0]["content"].count(rule) == 1
        assert "相談中の編集禁止、参照範囲、保護条件" in messages[0]["content"]
    assert rule not in chat_agent.build_character_system(store, store.canon_path(), "aya", "interview")
    assert rule not in chat_agent.build_room_system(store, store.canon_path(), "aya", ["aya", "ken"])
    store.set_settings({chat_rules.KEY: ""})
    assert chat_agent.build_system(store, store.canon_path(), "all") == baseline


def test_author_rules_settings_validate_and_preserve_other_settings(store, monkeypatch):
    import app as api
    import httpx
    import production_agent
    monkeypatch.setattr(api, "store", store)
    monkeypatch.setattr(production_agent, "gate", production_agent.ProductionGate())
    store.set_settings({"unrelated": "保持する"})
    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=api.app), base_url="http://test") as client:
            value = "シーン本文は600文字程度"
            response = await client.put("/settings", json={"values": {"author_chat_rules": value}})
            assert response.status_code == 200
            assert response.json()["unrelated"] == "保持する"
            assert (await client.get("/settings")).json()["author_chat_rules"] == value
            response = await client.put("/settings", json={"values": {"author_chat_rules": "あ" * 6001}})
            assert response.status_code == 422
            assert store.get_settings()["author_chat_rules"] == value
            production_agent.gate.active = True
            response = await client.put("/settings", json={"values": {"author_chat_rules": "制作中の変更"}})
            assert response.status_code == 409
            production_agent.gate.active = False
            assert (await client.put("/settings", json={"values": {"author_chat_rules": ""}})).status_code == 200
    asyncio.run(check())


# ---- キャラとの会話・会話室の候補(docs/design/chat.md §6.5) ----


def _capture_chat_json(monkeypatch, questions):
    seen = {"calls": 0}

    async def fake_chat_json(messages, **kwargs):
        seen["calls"] += 1
        seen["prompt"] = messages[0]["content"]
        seen["label"] = kwargs.get("label")
        return {"questions": questions}

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    return seen


def test_suggest_character_interview_uses_only_the_conversation(store, monkeypatch):
    """インタビューの候補は直近の会話だけから作る(シーン一覧・記憶は渡さない)。"""
    seen = _capture_chat_json(monkeypatch, ["なぜ黙っていたのですか?", " ", "いつ気づきましたか?"])
    anchor = store.canon_path()[-1]
    chat = store.create_chat(anchor, "upto", char_id="aya", mode="interview")
    store.save_chat_messages(chat["id"], [
        {"role": "user", "content": "いま一番気がかりなことは何ですか?"},
        {"role": "assistant", "content": None, "tool_calls": [_tool_call("recall", {"query": "ケン"})]},
        {"role": "tool", "tool_call_id": "tc1", "content": "{\"memories\": []}"},
        {"role": "assistant", "content": "ケンに言えなかったことがある。"},
    ])
    result = asyncio.run(chat_agent.suggest_questions(store, "http://fake", chat["id"], anchor, "upto"))
    assert result == ["なぜ黙っていたのですか?", "いつ気づきましたか?"]
    prompt = seen["prompt"]
    assert "作者が物語の登場人物「アヤ」本人にインタビューしている" in prompt
    assert "作者: いま一番気がかりなことは何ですか?" in prompt
    assert "アヤ: ケンに言えなかったことがある。" in prompt
    # 本人が知らないことを混ぜないよう、物語の材料は渡さない
    assert "第一話" not in prompt and "石橋" not in prompt and "memories" not in prompt


def test_suggest_character_roleplay_asks_for_lines_and_actions(store, monkeypatch):
    seen = _capture_chat_json(monkeypatch, ["（黙って隣に腰を下ろす）"])
    anchor = store.canon_path()[-1]
    chat = store.create_chat(anchor, "upto", char_id="aya", mode="roleplay")
    store.save_chat_messages(chat["id"], [
        {"role": "user", "content": "こんばんは。"},
        {"role": "assistant", "content": "……誰?"},
    ])
    result = asyncio.run(chat_agent.suggest_questions(store, "http://fake", chat["id"], anchor, "upto"))
    assert result == ["（黙って隣に腰を下ろす）"]
    assert "台詞、または取る行動" in seen["prompt"]
    assert "あなた: こんばんは。" in seen["prompt"]
    assert "アヤ: ……誰?" in seen["prompt"]


def test_suggest_room_asks_for_directions(store, monkeypatch):
    seen = _capture_chat_json(monkeypatch, ["アヤに、石橋の件を問い詰めさせて"])
    anchor = store.canon_path()[-1]
    chat = store.create_chat(anchor, "upto", mode="room", participants=["aya", "ken"])
    store.save_chat_messages(chat["id"], [
        {"role": "user", "content": "まず挨拶から。"},
        {"role": "assistant", "speaker": "aya", "content": "久しぶり。"},
        {"role": "assistant", "speaker": "ken", "content": "ああ。"},
    ])
    result = asyncio.run(chat_agent.suggest_questions(store, "http://fake", chat["id"], anchor, "upto"))
    assert result == ["アヤに、石橋の件を問い詰めさせて"]
    prompt = seen["prompt"]
    assert "登場人物どうし(アヤ、ケン)" in prompt
    assert "演出の指示を3つ" in prompt
    assert "（演出: まず挨拶から。）" in prompt
    assert "アヤ「久しぶり。」" in prompt and "ケン「ああ。」" in prompt


def test_suggest_character_and_room_wait_for_the_conversation(store, monkeypatch):
    """会話がまだ無い(返事が無い)うちは LLM を呼ばず、固定の候補のままにする。"""
    seen = _capture_chat_json(monkeypatch, ["出ないはず"])
    anchor = store.canon_path()[-1]
    run = lambda *args, **kwargs: asyncio.run(chat_agent.suggest_questions(store, "http://fake", *args, **kwargs))
    # 新しい会話(chat_id なし)
    assert run(None, anchor, "upto", char_id="aya") == []
    assert run(None, anchor, "upto", mode="room") == []
    # 送ったが返事がまだ無い / 演出指示だけで発言が無い
    asked = store.create_chat(anchor, "upto", char_id="aya", mode="interview")
    store.save_chat_messages(asked["id"], [{"role": "user", "content": "聞こえますか?"}])
    assert run(asked["id"], anchor, "upto") == []
    room = store.create_chat(anchor, "upto", mode="room", participants=["aya", "ken"])
    store.save_chat_messages(room["id"], [{"role": "user", "content": "挨拶から。"}])
    assert run(room["id"], anchor, "upto") == []
    assert seen["calls"] == 0


def test_suggest_consult_still_uses_the_story(store, monkeypatch):
    """相談の質問候補は今までどおりシーン一覧から作る。"""
    seen = _capture_chat_json(monkeypatch, ["アヤはケンを許せるか相談したい"])
    anchor = store.canon_path()[-1]
    result = asyncio.run(chat_agent.suggest_questions(store, "http://fake", None, anchor, "upto"))
    assert result == ["アヤはケンを許せるか相談したい"]
    assert "## シーン一覧" in seen["prompt"] and "第一話" in seen["prompt"]
    assert seen["label"] == "質問候補"


def test_branch_recent_memories_keep_fold_order_after_reextract_and_insert(store):
    """非正史の長い枝で途中のイベントを作り直したり割り込み挿入しても、「最近の出来事」が枝の物語順を保つ。"""
    canon = store.canon_path()
    b1 = store.append_node({"beat": "枝1", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "枝の最初期の記憶", "importance": 0.2}},
    ], parent_id=canon[0], force_draft=True)
    cur = b1
    for i in range(2, 20):
        cur = store.append_node({"beat": f"枝{i}", "cast": ["aya"]}, [
            {"type": "memory_add", "payload": {"char": "aya", "content": f"枝の記憶{i}", "importance": 0.2}},
        ], parent_id=cur["id"], force_draft=True)

    # 枝の先頭付近のイベントを後から置換(rowid が末尾より大きくなる)し、さらに途中に割り込み挿入する
    store.replace_events(b1["id"], [
        {"type": "memory_add", "payload": {"char": "aya", "content": "書き直した枝1の記憶", "importance": 0.2}},
    ])
    store.insert_node_after(b1["id"], {"beat": "枝1.5", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "割り込んだ枝1.5の記憶", "importance": 0.2}},
    ])

    branch_path = chat_agent._visible_path(store, cur["id"], "upto")
    system = chat_agent.build_character_system(store, branch_path, "aya", "interview")
    recent_section = system.split("## 最近の出来事\n")[1].split("\n\n## この会話について")[0]
    # 枝の末尾(15〜19)が時系列順で「最近の出来事」に入り、書き直した序盤の記憶が最新扱いにならない
    assert [f"- 枝の記憶{i}" for i in range(15, 20)] == [
        line for line in recent_section.splitlines() if line.startswith("- ")
    ]
    assert "書き直した枝1の記憶" not in recent_section
    assert "割り込んだ枝1.5の記憶" not in recent_section


def test_beats_budget_for_follows_the_server_ctx():
    assert chat_agent.beats_budget_for(None) == chat_agent.GET_BEATS_CHAR_BUDGET
    assert chat_agent.beats_budget_for(16384) == chat_agent.GET_BEATS_CHAR_BUDGET
    assert chat_agent.beats_budget_for(65536) == 16384
