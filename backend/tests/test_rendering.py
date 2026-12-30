import asyncio
import json

import pytest

import db
import llm as llm_mod
import rendering
from store import Store


@pytest.fixture
def store():
    s = Store(db.connect(":memory:"))
    s.create_character({"name": "アヤ", "id": "aya", "voice": "一人称は「あたし」"})
    s.create_character({"name": "ケン", "id": "ken"})
    s.append_node({"beat": "出会い", "cast": ["aya", "ken"], "title": "第一話"}, [
        {"type": "char_introduce", "payload": {"char": "aya"}},
        {"type": "char_introduce", "payload": {"char": "ken"}},
    ])
    s.append_node({"beat": "橋での対峙", "cast": ["aya", "ken"], "title": "第二話"})
    return s


def collect_sse(agen):
    async def run():
        return [json.loads(chunk.removeprefix("data: ").strip()) async for chunk in agen]

    return asyncio.run(run())


def test_render_stream_sequential(store, monkeypatch):
    captured_messages = []

    async def fake_stream(messages, **kwargs):
        captured_messages.append(messages)
        yield "むかしむかし、"
        yield "あるところに。"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    path = store.canon_path()
    events = collect_sse(rendering.render_stream(store, "http://fake", path, preset["id"], None))
    assert events[-1] == {"done": True}
    scene_dones = [e for e in events if "scene_done" in e]
    assert len(scene_dones) == 2
    # 各シーンの散文が保存されている
    r1 = store.latest_render(path[0], preset["id"], None)
    assert r1["prose"] == "むかしむかし、あるところに。"
    # 2 シーン目のプロンプトに直前散文の末尾(スライディングウィンドウ)が入る
    second_user = captured_messages[1][1]["content"]
    assert "直前シーンの末尾" in second_user
    assert "むかしむかし" in second_user


def test_render_saves_meta_and_prompt_messages(store, monkeypatch):
    # 清書には生成統計(meta)と、生成時に LLM へ送った messages の控え
    # (prompt_messages)を保存する(UI の閲覧用)
    captured = []

    async def fake_stream(messages, *, stats_out=None, **kwargs):
        captured.append(messages)
        if stats_out is not None:
            stats_out.update({"tokens": 100, "prompt_tokens": 500, "elapsed_sec": 2.5,
                              "tokens_per_sec": 40.0, "finish_reason": "stop"})
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    node_id = store.canon_path()[0]
    events = collect_sse(rendering.render_stream(store, "http://fake", [node_id], preset["id"], None))
    emitted = next(e["render"] for e in events if "scene_done" in e)
    saved = store.latest_render(node_id, preset["id"], None)
    for r in (emitted, saved):
        assert r["meta"] == {"tokens": 100, "elapsed_sec": 2.5, "tokens_per_sec": 40.0, "finish_reason": "stop"}
        assert r["prompt_messages"] == captured[0]


def test_render_meta_is_null_when_stats_unavailable(store, monkeypatch):
    # サーバーが timings / usage を返さないときは meta を残さない(控えは残す)
    async def fake_stream(messages, **kwargs):
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    node_id = store.canon_path()[0]
    collect_sse(rendering.render_stream(store, "http://fake", [node_id], preset["id"], None))
    saved = store.latest_render(node_id, preset["id"], None)
    assert saved["meta"] is None
    assert saved["prompt_messages"] is not None


def test_system_prompt_is_preset_text_plus_constraints(store, monkeypatch):
    captured = []

    async def fake_stream(messages, **kwargs):
        captured.append(messages)
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.upsert_preset({
        "name": "カスタム", "person": "third",
        "tone": "あなたはハードボイルド小説の名手です。乾いた文体で書いてください。",
    })
    node_id = store.canon_path()[0]
    collect_sse(rendering.render_stream(store, "http://fake", [node_id], preset["id"], None))
    system = captured[0][0]["content"]
    # プリセット全文が先頭、制約が末尾に自動追加される
    assert system.startswith("あなたはハードボイルド小説の名手です")
    assert "シーンに書かれている出来事以外を発生させない" in system
    assert "人称: 三人称" in system


def test_render_pov_filters_state(store, monkeypatch):
    store.replace_events(store.canon_path()[0], [
        {"type": "char_introduce", "payload": {"char": "aya"}},
        {"type": "char_introduce", "payload": {"char": "ken"}},
        {"type": "fact_set", "payload": {"scope": "char", "char": "ken", "key": "secret", "value": "実は王子"}},
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "goal", "value": "薬草採取"}},
    ])
    captured = []

    async def fake_stream(messages, **kwargs):
        captured.append(messages)
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    node_id = store.canon_path()[0]
    collect_sse(rendering.render_stream(store, "http://fake", [node_id], preset["id"], "aya"))
    user = captured[0][1]["content"]
    # pov のアヤが知る情報のみ: ケンの secret は含まれない
    assert "薬草採取" in user
    assert "実は王子" not in user


def test_target_chars_adds_length_instruction_and_raises_max_tokens(store, monkeypatch):
    captured = []

    async def fake_stream(messages, **kwargs):
        captured.append((messages, kwargs))
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    node_id = store.canon_path()[0]
    collect_sse(rendering.render_stream(store, "http://fake", [node_id], preset["id"], None, 2000))
    system, kwargs = captured[0][0][0]["content"], captured[0][1]
    # 目安の前後 ±25% を幅として示す(数値ぴったりは狙わせない)
    assert "分量: 日本語で 1500〜2500 字程度" in system
    # 長い指定でも途中で切れないよう max_tokens が上がる
    assert kwargs["max_tokens"] == 5000


def test_node_target_chars_overrides_the_shared_default(store, monkeypatch):
    """シーン個別の分量が共通の設定より優先される(一括清書でシーンごとに変わる)。"""
    captured = []

    async def fake_stream(messages, **kwargs):
        captured.append((messages, kwargs))
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    path = store.canon_path()
    store.set_node_target_chars(path[0], 2000)  # 1 シーン目だけ長め
    collect_sse(rendering.render_stream(store, "http://fake", path, preset["id"], None, 600))
    first, second = captured[0][0][0]["content"], captured[1][0][0]["content"]
    assert "1500〜2500 字程度" in first  # 個別指定の 2000
    assert "450〜750 字程度" in second  # 共通の 600
    assert captured[0][1]["max_tokens"] == 5000
    assert captured[1][1]["max_tokens"] == 1500


def test_node_target_chars_applies_without_shared_default(store, monkeypatch):
    """共通がおまかせでも、指定のあるシーンだけ分量が効く。"""
    captured = []

    async def fake_stream(messages, **kwargs):
        captured.append((messages, kwargs))
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    path = store.canon_path()
    store.set_node_target_chars(path[1], 800)
    collect_sse(rendering.render_stream(store, "http://fake", path, preset["id"], None))
    assert "分量:" not in captured[0][0][0]["content"]
    assert "600〜1000 字程度" in captured[1][0][0]["content"]
    # 0 を渡すと個別指定を外せる(共通に戻る)
    store.set_node_target_chars(path[1], 0)
    assert store.get_node(path[1])["target_chars"] is None


def test_no_length_instruction_by_default(store, monkeypatch):
    captured = []

    async def fake_stream(messages, **kwargs):
        captured.append((messages, kwargs))
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    node_id = store.canon_path()[0]
    collect_sse(rendering.render_stream(store, "http://fake", [node_id], preset["id"], None))
    assert "分量:" not in captured[0][0][0]["content"]
    assert captured[0][1]["max_tokens"] == rendering.DEFAULT_MAX_TOKENS


def test_list_renders_returns_the_latest_of_each_scene(store):
    """履歴・別のスタイル・別の視点があっても、1 シーンずつ引く latest_render と同じ行を返す。"""
    a, b = store.list_presets()[:2]
    path = store.canon_path()
    for n in range(3):
        for node_id in path[:-1]:  # 最後のシーンは未清書
            for preset, pov in ((a["id"], None), (a["id"], "aya"), (b["id"], None)):
                store.save_render(node_id, preset, pov, f"{node_id}{preset}{pov}{n}")
    for preset, pov in ((a["id"], None), (a["id"], "aya"), (b["id"], None), (b["id"], "aya")):
        got = [e["render"] for e in store.list_renders(preset, pov)]
        assert got == [store.latest_render(node_id, preset, pov) for node_id in path]


def test_list_renders_scoped_to_group(store):
    """鑑賞モードのスコープ: group_id を渡すとその章のシーンだけを鎖の順に返す。

    島の章(正史パス外)でも読めることが要点。存在しない章 ID は空。
    """
    preset = store.list_presets()[0]
    canon = store.canon_path()
    chapter = store.create_group("第一章", [canon[0]])
    i1 = store.append_node({"beat": "島1", "cast": ["aya"], "title": "島の1"}, [], detached=True)
    i2 = store.append_node({"beat": "島2", "cast": ["aya"], "title": "島の2"}, [], parent_id=i1["id"])
    island = store.create_group("作り置きの章", [i2["id"], i1["id"]])
    assert island["on_canon"] is False

    assert [e["node"]["id"] for e in store.list_renders(preset["id"], None)] == canon
    assert [e["node"]["id"] for e in store.list_renders(preset["id"], None, chapter["id"])] == [canon[0]]
    # 島の章も鎖の順で読める(正史パスには 1 つも入っていない)
    assert [e["node"]["id"] for e in store.list_renders(preset["id"], None, island["id"])] == [
        i1["id"],
        i2["id"],
    ]
    assert store.list_renders(preset["id"], None, "no-such-group") == []


def test_branch_node_render_is_retrievable(store, monkeypatch):
    """分岐(正史パス外)のシーンも清書して取り出せる。

    構造モードの清書タブは正史に限らず選択中のシーンを映すので、
    list_renders(正史のみ)ではなく latest_render で引ける必要がある。
    """
    async def fake_stream(messages, **kwargs):
        yield "分岐の本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    branch = store.append_node(
        {"beat": "もし橋を渡らなかったら", "cast": ["aya"], "status": "draft"},
        [],
        parent_id=store.canon_path()[0],
    )
    assert branch["id"] not in store.canon_path()
    collect_sse(rendering.render_stream(store, "http://fake", [branch["id"]], preset["id"], None))
    assert store.latest_render(branch["id"], preset["id"], None)["prose"] == "分岐の本文"


def test_render_history_is_capped_per_scene_preset_pov(store):
    """清書は書き直すたびに行が増えるので、組ごとに RENDER_HISTORY_LIMIT 件までに整理する。
    消す行の朗読台本も一緒に消し、別の組(視点違い・別シーン)には触れない。"""
    import store as store_mod

    limit = store_mod.RENDER_HISTORY_LIMIT
    preset = store.list_presets()[0]
    a, b = store.canon_path()
    first = store.save_render(a, preset["id"], None, "版0")
    store.save_voice_script(first["id"], a, [], "rule")
    other_pov = store.save_render(a, preset["id"], "aya", "アヤ視点")
    other_scene = store.save_render(b, preset["id"], None, "別シーン")
    for i in range(1, limit + 2):
        store.save_render(a, preset["id"], None, f"版{i}")

    rows = store.conn.execute(
        "SELECT prose FROM renders WHERE node_id = ? AND preset_id = ? AND pov_char IS NULL"
        " ORDER BY created_at DESC, rowid DESC",
        (a, preset["id"]),
    ).fetchall()
    assert [r["prose"] for r in rows] == [f"版{i}" for i in range(limit + 1, 1, -1)]
    assert store.get_render(first["id"]) is None
    assert store.get_voice_script(first["id"]) is None
    assert store.get_render(other_pov["id"]) is not None
    assert store.get_render(other_scene["id"]) is not None


def test_prune_renders_tidies_existing_rows(store):
    """上限を入れる前に溜まった分は、起動時・ライブラリを開いたときに全シーンまとめて整理する。"""
    import store as store_mod

    limit = store_mod.RENDER_HISTORY_LIMIT
    preset = store.list_presets()[0]
    a, b = store.canon_path()
    for node_id in (a, b):
        for i in range(limit + 3):  # 上限なしの時代の溜まり方を直接作る
            store.conn.execute(
                "INSERT INTO renders(id, node_id, preset_id, pov_char, prose, created_at)"
                " VALUES(?,?,?,NULL,?,?)",
                (f"{node_id}-{i}", node_id, preset["id"], f"版{i}", f"2026-01-01T00:00:{i:02d}"),
            )
    assert store.prune_renders() == 6
    for node_id in (a, b):
        assert store.latest_render(node_id, preset["id"], None)["prose"] == f"版{limit + 2}"
        count = store.conn.execute("SELECT COUNT(*) FROM renders WHERE node_id = ?", (node_id,)).fetchone()[0]
        assert count == limit
    assert store.prune_renders() == 0


def test_stale_marked_on_upstream_edit(store, monkeypatch):
    async def fake_stream(messages, **kwargs):
        yield "本文"

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    path = store.canon_path()
    collect_sse(rendering.render_stream(store, "http://fake", path, preset["id"], None))
    assert store.latest_render(path[1], preset["id"], None)["stale"] == 0
    # ビート編集はプロンプト文面のみ → 自シーンだけ stale(フェーズ A で変更。
    # 下流の清書は状態と直前散文にしか依存しないので保たれる)
    store.update_node(path[0], {"beat": "編集後のビート"})
    assert store.latest_render(path[0], preset["id"], None)["stale"] == 1
    assert store.latest_render(path[1], preset["id"], None)["stale"] == 0
    # 状態に効く編集(イベント書き換え)は従来どおり下流の清書も stale になる
    store.replace_events(path[0], [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "goal", "value": "旅"}},
    ])
    assert store.latest_render(path[1], preset["id"], None)["stale"] == 1



def test_chapter_digest_survives_the_memory_limit(store):
    """章のまとめ(要約記憶)は、当章の記憶が増えても清書の枠から落ちない。

    従来は末尾 MEMORY_LIMIT 件を渡すだけだったので、当章の記憶が枠を超えると
    前章までのまとめが押し出され、長い物語ほど過去が見えなくなっていた
    (2026-08-02 ユーザー指摘)。
    """
    path = store.canon_path()
    # 第一章(1 シーン)に記憶を積んでまとめる
    store.replace_events(path[0], store.list_events(path[0]) + [
        {"type": "memory_add", "payload": {"char": "aya", "content": "石橋で誓った", "importance": 0.9}},
    ])
    g = store.create_group("第一章", [path[0]])
    old = [e["id"] for e in store.list_events(path[0]) if e["type"] == "memory_add"]
    store.save_group_digest(g["id"], [
        {"type": "memory_compress",
         "payload": {"char": "aya", "replaces": old, "summary": "第一章で誓いを立てた", "importance": 0.9}},
    ])
    # 第二話(章の外)に、枠を超える数の記憶を積む
    store.replace_events(path[1], store.list_events(path[1]) + [
        {"type": "memory_add", "payload": {"char": "aya", "content": f"当章の出来事{i}", "importance": 0.4}}
        for i in range(rendering.MEMORY_LIMIT + 4)
    ])
    memories = store.get_state(path[1])["chars"]["aya"]["memories"]
    assert len(memories) > rendering.MEMORY_LIMIT

    contents = rendering._memory_contents(store, memories)
    assert len(contents) <= rendering.MEMORY_LIMIT
    assert "第一章で誓いを立てた" in contents  # まとめは残る
    assert any(c.startswith("当章の出来事") for c in contents)  # 直近も入る


def test_render_separates_before_state_and_scene_changes_with_labels(store):
    """清書プロンプトは開始時点の状態と当シーンの変化を分け、関係のラベルと温度感を渡す。"""
    first, second = store.canon_path()
    store.replace_events(first, store.list_events(first) + [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "目的", "value": "ケンと旅する"}},
        {"type": "relationship_update", "payload": {
            "char": "aya", "target": "ken", "delta": 0.45, "label": "信頼する旅の仲間", "reason": "助けられた",
        }},
        {"type": "memory_add", "payload": {"char": "aya", "content": "森でケンに助けられた", "importance": 0.7}},
    ])
    store.replace_events(second, [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "目的", "value": "真相を暴く"}},
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "知っていること", "value": "ケンは密偵"}},
        {"type": "fact_set", "payload": {"scope": "char", "char": "ken", "key": "裏任務", "value": "監視継続"}},
        {"type": "relationship_update", "payload": {
            "char": "aya", "target": "ken", "delta": -0.85, "label": "裏切り者", "reason": "追手に合図を送っていた",
        }},
        {"type": "memory_add", "payload": {"char": "aya", "content": "橋でケンの裏切りを目撃した", "importance": 0.9}},
    ])
    preset = store.list_presets()[0]
    node = store.get_node(second)

    user_all = rendering.build_render_messages(store, node, preset, None, None)[1]["content"]
    before_block = user_all.split("## シーン開始時点の状態\n")[1].split("\n\n## このシーンで起きる変化")[0]
    changes_block = user_all.split("## このシーンで起きる変化")[1].split("\n\n## このシーンのビート")[0]

    # 開始時点には変化前の事実・関係ラベル・過去の記憶だけが入り、当シーンの発覚や新記憶は混ざらない
    assert "アヤ: 目的=ケンと旅する" in before_block
    assert "アヤ → ケン: 好意的「信頼する旅の仲間」(+0.45)" in before_block
    assert "アヤの記憶: 森でケンに助けられた" in before_block
    assert "ケンは密偵" not in before_block
    assert "裏切り者" not in before_block
    assert "橋でケンの裏切りを目撃した" not in before_block

    # 変化ブロックには前→後の推移・理由・当シーンで得る記憶が入る
    assert "目的: ケンと旅する → 真相を暴く" in changes_block
    assert "知っていること=ケンは密偵" in changes_block
    assert (
        "アヤ → ケン: 好意的「信頼する旅の仲間」(+0.45) → 敵対的「裏切り者」(-0.40)"
        "(理由: 追手に合図を送っていた)"
    ) in changes_block
    assert "アヤがこのシーンで得る記憶: 橋でケンの裏切りを目撃した" in changes_block

    # POV 指定時は変化ブロックでも他キャラの秘密を漏らさない
    user_pov = rendering.build_render_messages(store, node, preset, "aya", None)[1]["content"]
    assert "監視継続" not in user_pov
    assert "知っていること=ケンは密偵" in user_pov


def test_render_after_chapter_boundary_sees_chapter_digest_in_before_state(store):
    """章の出口の直後に未分類シーンが続くときも、開始時点の状態に前章のまとめが反映される。"""
    first, second = store.canon_path()
    store.replace_events(first, store.list_events(first) + [
        {"type": "memory_add", "payload": {"char": "aya", "content": "生の記憶", "importance": 0.5}},
    ])
    g = store.create_group("第一章", [first])
    raw_ids = [e["id"] for e in store.list_events(first) if e["type"] == "memory_add"]
    store.save_group_digest(g["id"], [
        {"type": "memory_compress",
         "payload": {"char": "aya", "replaces": raw_ids, "summary": "第一章の要約記憶", "importance": 0.8}},
    ])
    preset = store.list_presets()[0]
    user = rendering.build_render_messages(store, store.get_node(second), preset, None, None)[1]["content"]
    before_block = user.split("## シーン開始時点の状態\n")[1].split("\n\n## このシーンのビート")[0]
    assert "アヤの記憶: 第一章の要約記憶" in before_block
    assert "生の記憶" not in before_block
    assert "## このシーンで起きる変化" not in user


@pytest.mark.parametrize("change", ["none", "upstream", "voice"])
def test_render_is_stale_when_its_material_changes_while_streaming(store, monkeypatch, change):
    """清書を書いている間に、前のシーンのイベントや人物の口調が変わったら「要更新」で保存する。"""
    first, second = store.canon_path()[:2]
    char = store.get_node(second)["cast"][0]

    async def fake_stream(messages, **kwargs):
        yield "本文"
        if change == "upstream":
            store.replace_events(first, [
                {"type": "fact_set", "payload": {"scope": "char", "char": char, "key": "location", "value": "変更後"}}])
        elif change == "voice":
            store.update_character(char, {"voice": "変更後の口調"})

    monkeypatch.setattr(llm_mod, "chat_stream", fake_stream)
    preset = store.list_presets()[0]
    collect_sse(rendering.render_stream(store, "http://fake", [second], preset["id"], None))
    assert bool(store.latest_render(second, preset["id"], None)["stale"]) is (change != "none")
