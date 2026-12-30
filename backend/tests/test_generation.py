import asyncio
import json

import pytest

import db
import generation
import llm as llm_mod
from store import Store


@pytest.fixture
def store():
    s = Store(db.connect(":memory:"))
    s.create_character({"name": "アヤ", "id": "aya"})
    s.create_character({"name": "ケン", "id": "ken"})
    return s


def collect_sse(agen):
    async def run():
        return [json.loads(chunk.removeprefix("data: ").strip()) async for chunk in agen]

    return asyncio.run(run())


def _valid_result():
    return {
        "title": "出会い",
        "beat": "アヤとケンが市場で出会う。",
        "emotional_core": "好奇心",
        "cast": ["aya", "ken"],
        "location": "市場",
        "events": [
            {"type": "char_introduce", "payload": {"char": "aya"}},
            {"type": "char_introduce", "payload": {"char": "ken"}},
            {"type": "relationship_update", "payload": {"char": "aya", "target": "ken", "delta": 0.2, "reason": "第一印象"}},
        ],
    }


def test_beat_schema_embeds_char_enum():
    schema = generation.beat_schema(["aya", "ken"])
    assert schema["properties"]["cast"]["items"]["enum"] == ["aya", "ken"]
    event_types = [
        s["properties"]["type"]["const"]
        for s in schema["properties"]["events"]["items"]["anyOf"]
    ]
    # LLM が発行できるのは 3 種のみ。登場は cast から導出し、退場は作者が UI で
    # 決めるので char_introduce / char_retire はスキーマに含めない
    assert set(event_types) == {"memory_add", "relationship_update", "fact_set"}


def test_generate_beat_appends_node(store, monkeypatch):
    async def fake_chat_json(messages, **kwargs):
        return _valid_result()

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    events = collect_sse(generation.generate_beat_stream(store, "http://fake", None))
    done = events[-1]
    assert done["done"] is True
    assert done["validation"] == []
    assert store.canon_path() == [done["node"]["id"]]
    assert done["node"]["events"][0]["source"] == "llm"


def test_generate_beat_decodes_overescaped_breaks(store, monkeypatch):
    async def fake_chat_json(messages, **kwargs):
        result = _valid_result()
        result["beat"] = r"アヤとケンが出会う。\n\n二人は話す。"
        return result
    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    done = collect_sse(generation.generate_beat_stream(store, "http://fake", None))[-1]
    expected = "アヤとケンが出会う。\n\n二人は話す。"
    assert done["node"]["beat"] == expected
    assert store.get_node(done["node"]["id"])["beat"] == expected


def test_generate_beat_after_id_inserts_inside_the_chapter(store, monkeypatch):
    """章の中での「次のシーンを生成」は、その章の出口の手前に入る(§9)。

    after_id を渡さないと正史の末尾(= 物語の最後、章の外)にできてしまう。
    """
    async def fake_chat_json(messages, **kwargs):
        return _valid_result()

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    first = store.append_node({"beat": "b1", "cast": ["aya"]})
    later = store.append_node({"beat": "b2", "cast": ["aya"]})
    g = store.create_group("第一章", [first["id"]])  # 章は 1 シーンだけ
    events = collect_sse(
        generation.generate_beat_stream(store, "http://fake", None, after_id=g["route"][-1])
    )
    new_id = events[-1]["node"]["id"]
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [first["id"], new_id]  # 章の中(出口の手前)に入る
    assert store.get_node(new_id)["group_id"] == g["id"]
    assert store.canon_path() == [first["id"], new_id, later["id"]]


def test_next_scene_after_skips_markers(store):
    """補間の「次のシーン」解決(docs/design/interpolation.md §3)。"""
    n1 = store.append_node({"beat": "b1", "cast": ["aya"], "title": "第1話"})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"], "title": "第2話"})
    n3 = store.append_node({"beat": "b3", "cast": ["aya"], "title": "第3話"})
    store.create_group("第一章", [n1["id"], n2["id"]])
    store.create_group("第二章", [n3["id"]])
    # 通常の後続
    assert generation.next_scene_after(store, n1["id"])["id"] == n2["id"]
    # 章末 → 出口・次章の入口を読み飛ばして次章の先頭シーン
    assert generation.next_scene_after(store, n2["id"])["id"] == n3["id"]
    # 最終シーンの先は結末マーカーのみ → 次のシーンは無い
    assert generation.next_scene_after(store, n3["id"]) is None
    # 島の一本道は唯一の子を辿る(canon エッジが無くても補間できる)
    i1 = store.append_node({"beat": "島1", "cast": ["aya"]}, detached=True)
    i2 = store.append_node({"beat": "島2", "cast": ["aya"]}, parent_id=i1["id"])
    assert generation.next_scene_after(store, i1["id"])["id"] == i2["id"]
    # 分岐していてどの間か決められないときは None(従来の末尾追加になる)
    store.append_node({"beat": "島3", "cast": ["aya"]}, parent_id=i1["id"], force_draft=True)
    assert generation.next_scene_after(store, i1["id"]) is None


def test_generate_between_scenes_uses_next_scene_context(store, monkeypatch):
    """補間生成(after_id に後続がある)は次のシーンを文脈に入れ、間に挿入される。"""
    sent: list[list[dict[str, str]]] = []

    async def fake_chat_json(messages, **kwargs):
        sent.append(messages)
        return _valid_result()

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    n1 = store.append_node({"beat": "アヤが旅立つ", "cast": ["aya"], "title": "旅立ち"})
    n2 = store.append_node({"beat": "アヤが都に着く", "cast": ["aya"], "title": "到着"})
    events = collect_sse(
        generation.generate_beat_stream(store, "http://fake", None, after_id=n1["id"])
    )
    new_id = events[-1]["node"]["id"]
    assert store.canon_path() == [n1["id"], new_id, n2["id"]]  # 間に挟まる
    body = sent[-1][1]["content"]
    next_block = body.split("## 次のシーン(この後に起こること)")[1].split("## 指示")[0]
    assert "アヤが都に着く" in next_block
    assert "先取り" in body  # 橋渡しの制約が指示に付く
    # 末尾への通常の追加には「次のシーン」は入らない
    collect_sse(generation.generate_beat_stream(store, "http://fake", None))
    assert "## 次のシーン" not in sent[-1][1]["content"]


def test_generation_context_excludes_markers(store, monkeypatch):
    """章の入口 / 出口が「直近のビート」に混ざらない(2026-08-02 発見)。

    分岐生成(parent_id)は path_to をそのまま文脈にしていたため、章の境界の
    近くで生成すると 3 件の直近ビートのうち 2 件が beat の空なマーカーで埋まり、
    実質 1 ビートしか見えていなかった。
    """
    sent: list[list[dict[str, str]]] = []

    async def fake_chat_json(messages, **kwargs):
        sent.append(messages)
        return _valid_result()

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    n1 = store.append_node({"beat": "出会う", "cast": ["aya"], "title": "第1話"})
    n2 = store.append_node({"beat": "別れる", "cast": ["aya"], "title": "第2話"})
    n3 = store.append_node({"beat": "再会する", "cast": ["aya"], "title": "第3話"})
    store.create_group("第一章", [n1["id"], n2["id"]])
    store.create_group("第二章", [n3["id"]])

    collect_sse(generation.generate_beat_stream(store, "http://fake", None, parent_id=n3["id"]))
    body = sent[-1][1]["content"]
    recent = body.split("## 直近のビート")[1].split("## 指示")[0]
    assert "入口" not in recent and "出口" not in recent
    assert "第1話" in recent and "第2話" in recent and "第3話" in recent


def test_generate_beat_retries_on_validation_error(store, monkeypatch):
    bad = _valid_result()
    bad["cast"] = ["aya", "nobody"]  # 未登録のキャラ ID が混ざっている
    bad["events"] = []

    calls = {"n": 0}

    async def fake_chat_json(messages, **kwargs):
        calls["n"] += 1
        return bad if calls["n"] == 1 else _valid_result()

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    events = collect_sse(generation.generate_beat_stream(store, "http://fake", None))
    stages = [e.get("stage") for e in events if "stage" in e]
    assert "retry" in stages
    assert calls["n"] == 2
    assert events[-1]["validation"] == []


def test_generate_beat_keeps_earlier_result_when_last_attempt_breaks(store, monkeypatch):
    """検証の警告が残る結果でも、最後の試行の JSON が壊れただけで捨てない(毎回警告が残る場合と同じ扱い)。"""
    flawed = _valid_result()
    flawed["cast"] = ["aya", "nobody"]
    flawed["events"] = []
    replies = [flawed, RuntimeError("JSON が途中で切れました"), RuntimeError("JSON が途中で切れました")]

    async def fake_chat_json(messages, **kwargs):
        reply = replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    done = collect_sse(generation.generate_beat_stream(store, "http://fake", None))[-1]
    assert done["done"] and done["validation"] and done["node"]["beat"] == flawed["beat"]

    replies = [RuntimeError("JSON が途中で切れました")] * 3
    last = collect_sse(generation.generate_beat_stream(store, "http://fake", None))[-1]
    assert "途中で切れました" in last["error"]


def test_generation_system_prompt_is_editable(store):
    default_prompt = generation.generation_system_prompt(store)
    assert default_prompt.startswith("あなたは物語のビート")
    assert "出力は必ず指定の JSON 形式" in default_prompt  # ルールは常に付く
    store.set_settings({"generation_system_prompt": "あなたはミステリー専門の構成作家です。"})
    custom = generation.generation_system_prompt(store)
    assert custom.startswith("あなたはミステリー専門の構成作家です。")
    assert "出力は必ず指定の JSON 形式" in custom


def test_generate_beat_requires_characters(monkeypatch):
    empty = Store(db.connect(":memory:"))
    events = collect_sse(generation.generate_beat_stream(empty, "http://fake", None))
    assert "error" in events[-1]


def _chat_result(content):
    return {"content": content, "tool_calls": None, "message": {}, "finish_reason": "stop", "usage": {}}


def test_suggest_field(monkeypatch):
    async def fake_chat_json(messages, **kwargs):
        assert "title" in messages[0]["content"]
        assert messages[1]["content"] == "アヤは橋でケンの裏切りを知る。"
        return {"title": "「石橋の告白」", "emotional_core": "静かな失望"}

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    value = asyncio.run(generation.suggest_field("http://fake", "アヤは橋でケンの裏切りを知る。", "title"))
    assert value == "石橋の告白"  # 引用符は後処理で除去
    value = asyncio.run(generation.suggest_field("http://fake", "アヤは橋でケンの裏切りを知る。", "emotional_core"))
    assert value == "静かな失望"
    with pytest.raises(ValueError):
        asyncio.run(generation.suggest_field("http://fake", "x", "nonsense"))


def test_suggest_field_falls_back_to_freetext(monkeypatch):
    async def broken_chat_json(messages, **kwargs):
        raise RuntimeError("構造化出力が max_tokens(512) で打ち切られました。")

    async def fallback_chat(messages, **kwargs):
        return _chat_result("タイトル: 密室のからくり\nこのタイトルは…")

    monkeypatch.setattr(llm_mod, "chat_json", broken_chat_json)
    monkeypatch.setattr(llm_mod, "chat", fallback_chat)
    value = asyncio.run(generation.suggest_field("http://fake", "ビート本文", "title"))
    assert value == "密室のからくり"  # 前置き除去 + 最初の行のみ


def test_proofread_presets_and_custom(store):
    presets = generation.proofread_presets(store)
    assert [p["id"] for p in presets] == ["light", "standard", "aggressive"]
    store.set_settings({"proofread_custom_prompt": "乾いた文体に整えてください。"})
    presets = generation.proofread_presets(store)
    assert presets[-1]["id"] == "custom"

    messages, label = generation._proofread_messages(store, "もとの文章。", "custom", "", "")
    assert "乾いた文体" in messages[0]["content"]
    assert messages[1]["content"] == "もとの文章。"
    assert label == "校正(カスタム)"
    with pytest.raises(ValueError):
        generation._proofread_messages(store, "x", "nonsense", "", "")


def test_proofread_selection_with_context(store):
    messages, _ = generation._proofread_messages(store, "なおす部分。", "standard", "前の文。", "後の文。")
    user = messages[1]["content"]
    assert "## 前の文脈" in user
    assert "前の文。" in user
    assert "## 校正対象" in user
    assert "後の文。" in user


def test_extract_events_replaces(store, monkeypatch):
    node = store.append_node({"beat": "アヤが村を出る", "cast": ["aya"]})

    async def fake_chat_json(messages, **kwargs):
        return {
            "events": [
                {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "街道"}},
            ]
        }

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    events = asyncio.run(generation.extract_events(store, "http://fake", node["id"]))
    assert [e["type"] for e in events] == ["fact_set"]
    state = store.get_state(node["id"])
    assert state["chars"]["aya"]["facts"]["location"] == "街道"


def test_extract_events_ignores_introduce_and_retire(store, monkeypatch):
    """スキーマ外の char_introduce / char_retire が出てきても取り込まない。

    登場は cast から導出、退場は作者が UI で決める(誤って死んだ扱いにされない)。
    """
    node = store.append_node({"beat": "アヤが立ち去る", "cast": ["aya"]})

    async def fake_chat_json(messages, **kwargs):
        return {
            "events": [
                {"type": "char_introduce", "payload": {"char": "aya"}},
                {"type": "char_retire", "payload": {"char": "aya", "reason": "departure"}},
                {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "goal", "value": "旅立ち"}},
            ]
        }

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    events = asyncio.run(generation.extract_events(store, "http://fake", node["id"]))
    assert [e["type"] for e in events] == ["fact_set"]
    state = store.get_state(node["id"])
    assert state["chars"]["aya"]["status"] == "introduced"  # 退場させられていない
    assert store.validate(node["id"]) == []


def test_extract_events_keeps_user_events(store, monkeypatch):
    """再抽出は破壊的なので、手で足したイベントは既定で残す。"""
    node = store.append_node({"beat": "手動編集したシーン", "cast": ["aya"]})
    store.replace_events(node["id"], [
        {"type": "memory_add", "payload": {"char": "aya", "content": "手で足した記憶",
                                           "emotion": 0.0, "importance": 0.5}, "source": "user"},
    ])

    async def fake_chat_json(messages, **kwargs):
        return {"events": [
            {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "goal", "value": "帰郷"}},
        ]}

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    events = asyncio.run(generation.extract_events(store, "http://fake", node["id"]))
    contents = [e["payload"].get("content") for e in events if e["type"] == "memory_add"]
    assert contents == ["手で足した記憶"]  # 残っている

    # keep_user_events=False なら消える
    events = asyncio.run(generation.extract_events(store, "http://fake", node["id"], keep_user_events=False))
    assert not [e for e in events if e["type"] == "memory_add"]


def test_retire_is_authored_not_extracted(store, monkeypatch):
    """退場は作者が手動イベントで設定する。設定すれば以降の cast 入りが警告になる。"""
    first = store.append_node({"beat": "最期の戦い", "cast": ["aya", "ken"]})
    store.replace_events(first["id"], [
        {"type": "char_retire", "payload": {"char": "ken", "reason": "death"}, "source": "user"},
    ])
    assert store.get_state(first["id"])["chars"]["ken"]["status"] == "retired"
    second = store.append_node({"beat": "その後", "cast": ["aya", "ken"]}, parent_id=first["id"])
    assert any("退場済み" in e for e in store.validate(second["id"]))

    # 再抽出しても作者の退場設定(手動イベント)は残る
    async def fake_chat_json(messages, **kwargs):
        return {"events": [
            {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "墓地"}},
        ]}

    monkeypatch.setattr(llm_mod, "chat_json", fake_chat_json)
    events = asyncio.run(generation.extract_events(store, "http://fake", first["id"]))
    assert [e["type"] for e in events] == ["fact_set", "char_retire"]


def test_llm_fact_set_schema_is_char_only():
    """scope="world" は作者の手動イベント専用(2026-07-29 の規約)。
    LLM の抽出スキーマに world 変種があると、秘密が world facts に落ちて
    キャラチャット・POV 清書で「知らないはずのことを知っている」が起きる。"""
    schemas = generation._event_schemas(["aya"])
    fact_sets = [s for s in schemas if s["properties"]["type"]["const"] == "fact_set"]
    assert len(fact_sets) == 1
    assert fact_sets[0]["properties"]["payload"]["properties"]["scope"]["const"] == "char"


def test_generate_rejects_parent_and_after_together(store):
    """parent_id と after_id は文脈と挿入先が食い違うので同時指定を拒む(2026-09-06)。"""
    n = store.append_node({"beat": "b1", "cast": []})
    events = collect_sse(generation.generate_beat_stream(
        store, "http://fake", "続き", parent_id=n["id"], after_id=n["id"]
    ))
    assert any("同時に指定" in str(e.get("error", "")) for e in events)


def test_generation_and_extraction_include_relationship_labels(store, monkeypatch):
    """生成とイベント抽出の両方で、関係値だけでなく温度感と言葉のラベルがプロンプトに渡る。"""
    n1 = store.append_node({"beat": "契約", "cast": ["aya", "ken"]}, [
        {"type": "relationship_update", "payload": {
            "char": "aya", "target": "ken", "delta": -0.25, "label": "犯人と疑う", "reason": "証言の矛盾",
        }},
    ])
    n2 = store.append_node({"beat": "尾行", "cast": ["aya", "ken"]})
    sent_prompts: list[str] = []

    async def fake_gen(messages, **kwargs):
        sent_prompts.append(messages[1]["content"])
        return _valid_result()

    monkeypatch.setattr(llm_mod, "chat_json", fake_gen)
    collect_sse(generation.generate_beat_stream(store, "http://fake", None))
    assert "aya → ken: やや警戒「犯人と疑う」(-0.25)" in sent_prompts[-1]

    async def fake_extract(messages, **kwargs):
        sent_prompts.append(messages[1]["content"])
        return {"events": []}

    monkeypatch.setattr(llm_mod, "chat_json", fake_extract)
    asyncio.run(generation.extract_events(store, "http://fake", n2["id"]))
    assert "aya → ken: やや警戒「犯人と疑う」(-0.25)" in sent_prompts[-1]


def test_proofread_limit_follows_the_text_and_truncation_is_an_error(store, monkeypatch):
    """長い文章の校正は出力の上限を文章に合わせ、それでも途切れたら「校正後」として出さない。"""
    import asyncio
    import json

    assert generation.proofread_max_tokens("短い文。") == generation.PROOFREAD_MIN_TOKENS
    assert generation.proofread_max_tokens("あ" * 4000) == 8256
    assert generation.proofread_max_tokens("あ" * 20000) == generation.PROOFREAD_MAX_TOKENS
    limits = []

    def fake(finish):
        async def stream(messages, *, max_tokens, stats_out, **kwargs):
            limits.append(max_tokens)
            stats_out["finish_reason"] = finish
            yield "直した文章"
        return stream

    async def collect():
        return [json.loads(s.removeprefix("data: ")) async for s in
                generation.proofread_stream(store, "http://x", "あ" * 4000, "standard")]

    monkeypatch.setattr(generation.llm, "chat_stream", fake("stop"))
    assert asyncio.run(collect())[-1] == {"done": True, "value": "直した文章"}
    monkeypatch.setattr(generation.llm, "chat_stream", fake("length"))
    last = asyncio.run(collect())[-1]
    assert "途切れました" in last["error"] and "done" not in last
    assert limits == [8256, 8256]


def test_extract_events_respects_edits_made_while_waiting(store, monkeypatch):
    """LLM を待つ間に本文を変え、イベントを手で足した場合: 「要更新」が残り、足したイベントも消えない。"""
    node = store.append_node({"title": "a", "beat": "古い本文", "cast": ["aya"]})
    added = {"type": "memory_add", "payload": {"char": "aya", "content": "待つ間に足した"}, "source": "user"}

    async def fake(*args, **kwargs):
        store.update_node(node["id"], {"beat": "新しい本文"})
        store.replace_events(node["id"], [added])
        return {"events": [{"type": "memory_add", "payload": {"char": "aya", "content": "古い本文の出来事"}}]}

    monkeypatch.setattr(llm_mod, "chat_json", fake)
    events = asyncio.run(generation.extract_events(store, "http://fake", node["id"]))
    assert [e["payload"]["content"] for e in events] == ["古い本文の出来事", "待つ間に足した"]
    assert store.get_node(node["id"])["events_status"] == "stale"


def test_extract_events_of_a_scene_deleted_while_waiting(store, monkeypatch):
    node = store.append_node({"title": "a", "beat": "本文", "cast": ["aya"]})

    async def fake(*args, **kwargs):
        store.delete_node(node["id"])
        return {"events": []}

    monkeypatch.setattr(llm_mod, "chat_json", fake)
    with pytest.raises(KeyError):
        asyncio.run(generation.extract_events(store, "http://fake", node["id"]))


@pytest.mark.parametrize("edited", [False, True])
def test_group_digest_stays_stale_when_the_chapter_changes_while_waiting(store, monkeypatch, edited):
    """まとめの生成中に章のシーンを直したら、古い本文から作ったまとめは「要更新」のまま保存する。"""
    node = store.append_node({"title": "a", "beat": "古い本文", "cast": ["aya"]})
    group = store.create_group("一章", [node["id"]])

    async def fake(*args, **kwargs):
        if edited:
            store.update_node(node["id"], {"beat": "新しい本文"})
        return {"summaries": [{"char": "aya", "summary": "要約", "importance": 0.5}]}

    monkeypatch.setattr(llm_mod, "chat_json", fake)
    saved = asyncio.run(generation.generate_group_digest(store, "http://fake", group["id"]))
    assert saved["digest_events"][0]["payload"]["summary"] == "要約"
    assert bool(saved["digest_stale"]) is edited
