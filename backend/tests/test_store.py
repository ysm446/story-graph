import pytest

import db
from store import Store


@pytest.fixture
def store():
    return Store(db.connect(":memory:"))


def _setup_chars(store):
    aya = store.create_character({"name": "アヤ", "id": "aya"})
    ken = store.create_character({"name": "ケン", "id": "ken"})
    return aya, ken


def _intro_events(*chars):
    return [{"type": "char_introduce", "payload": {"char": c}} for c in chars]


def test_character_crud(store):
    char = store.create_character({"name": "アヤ", "profile": "勝気"})
    assert store.get_character(char["id"])["name"] == "アヤ"
    store.update_character(char["id"], {"voice": "俺っ子"})
    assert store.get_character(char["id"])["voice"] == "俺っ子"
    store.delete_character(char["id"])
    assert store.get_character(char["id"]) is None


def test_timeline_is_single_line(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "出会い", "cast": ["aya", "ken"]}, _intro_events("aya", "ken"))
    n2 = store.append_node({"beat": "橋での対峙", "cast": ["aya", "ken"]})
    path = store.canon_path()
    assert path == [n1["id"], n2["id"]]


def test_insert_node_after_splices_into_canon(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "出会い", "cast": ["aya", "ken"]}, _intro_events("aya", "ken"))
    n3 = store.append_node({"beat": "決着", "cast": ["aya", "ken"]})
    # n1 と n3 の間に割り込ませる
    n2 = store.insert_node_after(n1["id"], {"beat": "同じ頃、村では", "cast": ["aya"]})
    assert store.canon_path() == [n1["id"], n2["id"], n3["id"]]
    assert n2["status"] == "canon"
    # 下流の状態は挿入シーンのイベントを含んで再計算される
    n2b = store.insert_node_after(n1["id"], {"beat": "評価の変化", "cast": ["aya", "ken"]},
                                  [{"type": "relationship_update",
                                    "payload": {"char": "aya", "target": "ken", "delta": 0.4, "reason": "再会"}}])
    assert store.canon_path() == [n1["id"], n2b["id"], n2["id"], n3["id"]]
    s3 = store.get_state(n3["id"])
    assert s3["chars"]["aya"]["relationships"]["ken"]["score"] == pytest.approx(0.4)


def test_insert_node_after_tail_appends(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "出会い", "cast": ["aya"]}, _intro_events("aya"))
    # 後続が無い末尾への挿入は通常の追加と同じ
    n2 = store.insert_node_after(n1["id"], {"beat": "続き", "cast": ["aya"]})
    assert store.canon_path() == [n1["id"], n2["id"]]


def test_insert_node_after_keeps_branches_on_parent(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "出会い", "cast": ["aya"]}, _intro_events("aya"))
    n2 = store.append_node({"beat": "続き", "cast": ["aya"]})
    branch = store.append_node({"beat": "if 展開", "cast": ["aya"]}, parent_id=n1["id"], force_draft=True)
    mid = store.insert_node_after(n1["id"], {"beat": "間のシーン", "cast": ["aya"]})
    assert store.canon_path() == [n1["id"], mid["id"], n2["id"]]
    # 分岐エッジは n1 に付いたまま(挿入ノードの下に移動しない)
    row = store.conn.execute(
        "SELECT from_node FROM edges WHERE to_node = ?", (branch["id"],)
    ).fetchone()
    assert row["from_node"] == n1["id"]


def test_state_folds_along_path(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "出会い", "cast": ["aya", "ken"]}, _intro_events("aya", "ken") + [
        {"type": "relationship_update", "payload": {"char": "aya", "target": "ken", "delta": 0.4, "reason": "第一印象"}},
    ])
    n2 = store.append_node({"beat": "裏切り", "cast": ["aya", "ken"]}, [
        {"type": "relationship_update", "payload": {"char": "aya", "target": "ken", "delta": -0.9, "reason": "裏切り"}},
    ])
    s1 = store.get_state(n1["id"])
    s2 = store.get_state(n2["id"])
    assert s1["chars"]["aya"]["relationships"]["ken"]["score"] == pytest.approx(0.4)
    assert s2["chars"]["aya"]["relationships"]["ken"]["score"] == pytest.approx(-0.5)


def test_state_cache_dirty_propagation(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya") + [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "村"}},
    ])
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    store.get_state(n2["id"])  # キャッシュを温める
    cached = store.conn.execute("SELECT dirty FROM state_cache WHERE node_id = ?", (n2["id"],)).fetchone()
    assert cached["dirty"] == 0
    # 上流のイベントを書き換えると下流が dirty になり、再fold で新しい値が出る
    store.replace_events(n1["id"], _intro_events("aya") + [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "城"}},
    ])
    cached = store.conn.execute("SELECT dirty FROM state_cache WHERE node_id = ?", (n2["id"],)).fetchone()
    assert cached["dirty"] == 1
    assert store.get_state(n2["id"])["chars"]["aya"]["facts"]["location"] == "城"


def test_prompt_only_edit_keeps_downstream_fresh(store):
    """beat の誤字修正のようなプロンプト文面だけの編集では、
    自ノードの清書だけが古くなり、下流の状態・清書は保たれる(フェーズ A)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    store.get_state(n2["id"])  # キャッシュを温める
    store.seed_presets()
    store.save_render(n1["id"], "default-third", None, "散文1")
    store.save_render(n2["id"], "default-third", None, "散文2")
    store.update_node(n1["id"], {"beat": "b1(誤字修正)", "title": "改題"})
    assert store.latest_render(n1["id"], "default-third", None)["stale"] == 1
    assert store.latest_render(n2["id"], "default-third", None)["stale"] == 0
    cached = store.conn.execute("SELECT dirty FROM state_cache WHERE node_id = ?", (n2["id"],)).fetchone()
    assert cached["dirty"] == 0


def test_cast_edit_with_unchanged_state_keeps_downstream(store):
    """cast の並べ替えなど、再 fold しても状態が同じ編集は下流へ波及しない(early cutoff)。
    cast はプロンプトに出るので自ノードの清書だけは stale になる。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya", "ken"]})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    store.get_state(n2["id"])
    store.seed_presets()
    store.save_render(n1["id"], "default-third", None, "散文1")
    store.save_render(n2["id"], "default-third", None, "散文2")
    store.update_node(n1["id"], {"cast": ["ken", "aya"]})  # 並べ替え(状態は不変)
    assert store.latest_render(n1["id"], "default-third", None)["stale"] == 1
    assert store.latest_render(n2["id"], "default-third", None)["stale"] == 0


def test_cast_edit_that_changes_state_stales_downstream(store):
    """cast への新キャラ追加は状態が変わるので、従来どおり下流まで波及する。"""
    _setup_chars(store)
    store.create_character({"name": "ミオ", "id": "mio"})
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    store.get_state(n2["id"])
    store.seed_presets()
    store.save_render(n2["id"], "default-third", None, "散文2")
    store.update_node(n1["id"], {"cast": ["aya", "mio"]})
    assert store.latest_render(n2["id"], "default-third", None)["stale"] == 1
    assert "mio" in store.get_state(n2["id"])["chars"]


# ---- はじまり / 結末ノード(docs/design/endings.md) ------------------


def test_story_markers_are_ensured(store):
    starts = store.conn.execute("SELECT * FROM nodes WHERE kind = 'start'").fetchall()
    endings = store.conn.execute("SELECT * FROM nodes WHERE kind = 'ending'").fetchall()
    assert len(starts) == 1 and len(endings) == 1
    assert store.active_ending() == endings[0]["id"]
    assert store.canon_path() == []  # マーカーは正史(シーン列)に混ざらない


def test_append_keeps_ending_at_tail(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    assert n1["status"] == "canon"  # 「はじまり」直後の挿入でも正史扱い
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    assert store.canon_path() == [n1["id"], n2["id"]]
    ending = store.active_ending()
    assert store.parent_of(ending) == n2["id"]  # 結末は常に末尾に居続ける
    start = store.conn.execute("SELECT id FROM nodes WHERE kind = 'start'").fetchone()["id"]
    assert store.parent_of(n1["id"]) == start  # 最初のシーンは「はじまり」の子


def test_multiple_endings_switch(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    b1 = store.append_node({"beat": "別ルート", "cast": ["aya"]}, parent_id=n1["id"])
    alt = store.create_ending(b1["id"], "バッドエンド")
    assert store.active_ending() == alt["id"]
    assert store.canon_path() == [n1["id"], b1["id"]]  # 正史は結末からの逆引きで切り替わる
    assert store.get_node(n2["id"])["status"] == "draft"
    store.make_canon(n2["id"])  # 元のルートへ戻す(n2 の先の結末がアクティブになる)
    assert store.canon_path() == [n1["id"], n2["id"]]
    assert store.get_node(b1["id"])["status"] == "draft"
    assert store.get_node(alt["id"])["title"] == "バッドエンド"


def test_marker_guards(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    start = store.conn.execute("SELECT id FROM nodes WHERE kind = 'start'").fetchone()["id"]
    ending = store.active_ending()
    with pytest.raises(ValueError):
        store.delete_node(start)  # はじまりは削除不可
    with pytest.raises(ValueError):
        store.delete_node(ending)  # 最後の結末は削除不可
    with pytest.raises(ValueError):
        store.append_node({"beat": "x", "cast": []}, parent_id=ending)  # 結末の先は不可
    alt = store.create_ending(n1["id"], "別エンド", activate=False)
    assert store.delete_node(alt["id"]) is True  # 複数あれば余分は消せる


def test_floating_ending_create_and_connect(store):
    """何もないところに結末を置いて、あとからシーンにつなぐ流れ(パネル右クリック)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    first = store.active_ending()
    floating = store.create_ending(None, "もう一つの結末")
    assert store.parent_of(floating["id"]) is None
    assert store.active_ending() == first  # 浮いた結末はアクティブにしない
    assert store.canon_path() == [n1["id"], n2["id"]]  # 正史は変わらない
    store.attach_node(n1["id"], floating["id"])  # あとからつなぐ
    store.make_canon(floating["id"])
    assert store.active_ending() == floating["id"]
    assert store.canon_path() == [n1["id"]]


def test_deleting_active_ending_switches_to_another(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    first = store.active_ending()
    alt = store.create_ending(n1["id"], "別エンド", activate=True)
    assert store.active_ending() == alt["id"]
    store.delete_node(alt["id"])
    assert store.active_ending() == first  # 残った結末へ自動で切り替わる
    assert store.canon_path() == [n1["id"]]


# ---- 章グループ(docs/design/chapters.md) ---------------------------


def _three_scenes(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    n3 = store.append_node({"beat": "b3", "cast": ["aya"]})
    return n1, n2, n3


def test_group_create_and_list(store):
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n2["id"], n1["id"]])  # 順不同でも正史順に整う
    assert g["title"] == "第一章"
    assert g["node_ids"] == [n1["id"], n2["id"]]
    assert store.get_node(n1["id"])["group_id"] == g["id"]
    assert store.get_node(n3["id"])["group_id"] is None
    groups = store.list_groups()
    assert [x["id"] for x in groups] == [g["id"]]


def test_group_members_need_not_be_a_chain(store):
    """メンバーは一続きの鎖でなくてよい(§9 Step 1)。ルートは導出する。"""
    n1, n2, n3 = _three_scenes(store)
    # n2 を飛ばした章も作れる。ただし出口から辿る道が章の外(n2)を通るので警告が付く
    gapped = store.create_group("飛び章", [n1["id"], n3["id"]])
    assert gapped["route"] == [n3["id"]]  # 章の外に出たところで打ち切り
    assert gapped["warning"] is not None
    assert set(gapped["node_ids"]) == {n1["id"], n3["id"]}  # メンバーは両方
    store.delete_group(gapped["id"])
    # 分岐・島でも章にできる(2026-08-01 一般化。正史かどうかは問わない)
    branch = store.append_node({"beat": "if", "cast": ["aya"]}, parent_id=n1["id"], force_draft=True)
    bg = store.create_group("分岐章", [branch["id"]])
    assert bg["on_canon"] is False
    g1 = store.create_group("第一章", [n1["id"], n2["id"]])
    assert g1["on_canon"] is True and g1["warning"] is None
    with pytest.raises(ValueError):
        store.create_group("重複章", [n2["id"], n3["id"]])  # 他章のノードを含む
    # 一覧はルートが正史に乗る章が先、島・分岐だけの章が後ろ
    assert [g["id"] for g in store.list_groups()] == [g1["id"], bg["id"]]


def test_empty_group_is_kept_as_a_container(store):
    """メンバーが 0 の章も作れて、消えない(器を先に置いて中身は後から書く。§9)。"""
    n1, _n2, _n3 = _three_scenes(store)
    g = store.create_group("第三章(構想)", [])
    assert g["node_ids"] == [] and g["route"] == []
    assert g["on_canon"] is False and g["warning"] is None
    assert g["id"] in [x["id"] for x in store.list_groups()]
    # 島を入れただけでは「章のメンバーだが道には乗っていない」状態
    island = store.append_node({"beat": "作り置き", "cast": ["aya"]}, detached=True)
    entry = store.add_node_to_group(g["id"], island["id"])
    assert entry["node_ids"] == [island["id"]] and entry["route"] == []
    # 入口 → 島 → 出口 と繋ぐと、それが章の読む道になる(ノードグループと同じ)
    store.attach_node(island["id"], entry["out_id"], replace_parent=True)
    store.attach_node(entry["in_id"], island["id"])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [island["id"]] and entry["warning"] is None
    # 全部外しても章は残る(解除は明示操作のみ)
    store.remove_node_from_group(island["id"])
    assert next(x for x in store.list_groups() if x["id"] == g["id"])["node_ids"] == []
    store.delete_group(g["id"])
    assert g["id"] not in [x["id"] for x in store.list_groups()]
    assert store.get_node(n1["id"]) is not None


def test_chapter_out_decides_the_route(store):
    """**出口に繋がっている道**がその章の読む道になる(ノードグループの Output)。

    出口に繋ぎ替えると正史(アクティブな結末からの逆引き)もその道を通る。
    逆に「★ 正史にする」で選んだときは、出口の配線がそちらへ揃う。
    """
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    alt = store.append_node({"beat": "もし別の道なら", "cast": ["aya"]}, parent_id=n1["id"])
    store.add_node_to_group(g["id"], alt["id"])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [n1["id"], n2["id"]]  # まだ n2 が出口に繋がっている

    # ① 出口に繋ぎ替える = 章の道を選ぶ
    store.attach_node(alt["id"], entry["out_id"], replace_parent=True)
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [n1["id"], alt["id"]] and entry["warning"] is None
    assert store.canon_path()[:2] == [n1["id"], alt["id"]]  # 正史も追従する
    assert n2["id"] not in store.canon_path()

    # ② 「★ 正史にする」で戻すと、出口の配線もそちらへ揃う
    store.make_canon(n2["id"])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [n1["id"], n2["id"]]
    assert store.parent_of(entry["out_id"]) == n2["id"]

    # ③ 「★ この枝を章の道にする」(set_group_route)でも同じ結果になる
    entry = store.set_group_route(g["id"], alt["id"])
    assert entry["route"] == [n1["id"], alt["id"]]
    assert store.parent_of(entry["out_id"]) == alt["id"]
    assert store.canon_path()[:2] == [n1["id"], alt["id"]]


def test_chapter_route_can_be_shortened_via_the_exit(store):
    """道の**途中**のシーンを出口に繋いで、章の道を短くできる(2026-08-03 修正)。

    以前は出口への接続後に make_canon(parent) を呼んでいて、その中の
    _realign_group_out が繋ぎ替え前の is_canon を辿って出口を旧末尾へ繋ぎ戻す
    ため、UI は「差し替えました」と言いながら何も変わっていなかった。
    """
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"], n3["id"]])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [n1["id"], n2["id"], n3["id"]]
    endings_before = {r["id"] for r in store.conn.execute("SELECT id FROM nodes WHERE kind = 'ending'")}

    # n1 → 出口 に繋ぎ替える = 道を n1 までに短くする
    store.attach_node(n1["id"], entry["out_id"], replace_parent=True)
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert store.parent_of(entry["out_id"]) == n1["id"]
    assert entry["route"] == [n1["id"]]
    assert store.canon_path() == [n1["id"]]
    # n2 / n3 は道から外れた分岐としてメンバーに残る。結末は増えない
    assert set(entry["node_ids"]) == {n1["id"], n2["id"], n3["id"]}
    endings_after = {r["id"] for r in store.conn.execute("SELECT id FROM nodes WHERE kind = 'ending'")}
    assert endings_after == endings_before


def test_island_chapter_out_does_not_touch_canon(store):
    """島の章の中で出口に繋いでも、正史と結末には触らない(2026-08-02 ユーザー報告)。

    出口への接続で正史を追従させる処理が島の章でも走っていたため、
    make_canon が道の先に結末を作ってしまい、島が正史に化けていた。
    """
    n1, n2, n3 = _three_scenes(store)
    canon_before = store.canon_path()
    ending_before = store.active_ending()
    endings_before = {r["id"] for r in store.conn.execute("SELECT id FROM nodes WHERE kind = 'ending'")}
    i1 = store.append_node({"beat": "島1", "cast": ["aya"]}, detached=True)
    i2 = store.append_node({"beat": "島2", "cast": ["aya"]}, parent_id=i1["id"])
    g = store.create_group("島の章", [i1["id"], i2["id"]])
    # 島の章の中で、出口を i1 に繋ぎ替える(読む道を短くする)
    store.attach_node(i1["id"], g["out_id"], replace_parent=True)
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [i1["id"]]  # 章の中の道は変わる
    endings_after = {r["id"] for r in store.conn.execute("SELECT id FROM nodes WHERE kind = 'ending'")}
    assert endings_after == endings_before  # 結末は増えていない
    assert store.active_ending() == ending_before
    assert store.canon_path() == canon_before  # 正史も変わらない
    assert n3["id"] in store.canon_path()


def test_canon_bypass_is_repaired_at_the_boundary(store):
    """「章の外へ出るときは必ず出口を通る」= 境界の不変条件。

    正史が出口を迂回したら、**出口をその境界へ挟み直して直す**(2026-08-02 変更。
    従来は警告を出すだけだったが、操作した章とは別の章に ⚠ と破線が出るだけで
    直す手立てが無く、原因も分からなかった)。読み順は変えない。
    """
    n1, n2, _n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    assert g["warning"] is None
    outside = store.append_node({"beat": "章の外", "cast": ["aya"]}, detached=True)
    # 出口を迂回する線を直に作る。いまの attach_node は未分類の枝を章に取り込む
    # ので作れないが、章を作ったときのマーカー挟み込みや古いデータでは生まれる
    store.conn.execute(
        "INSERT INTO edges(id, from_node, to_node, is_canon) VALUES('bypass',?,?,0)",
        (n2["id"], outside["id"]),
    )
    store.conn.commit()
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["warning"] is None  # 分岐が外へ出るのは異常ではない
    assert store.parent_of(outside["id"]) == n2["id"]  # まだ迂回したまま

    store.make_canon(outside["id"])  # 正史がその迂回路を通るようにする
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["warning"] is None  # 警告ではなく、境界に挟み直して直す
    assert store.parent_of(entry["out_id"]) == n2["id"]
    assert store.parent_of(outside["id"]) == entry["out_id"]
    # 読み順は変わらない(マーカーは canon_path から除かれる)
    assert store.canon_path() == [n1["id"], n2["id"], outside["id"]]


def test_branch_chapter_becoming_canon_keeps_the_boundary(store):
    """章の中の分岐が別の章になっていて、その分岐が正史になった場合(実例)。

    「A の途中のシーンから生えた分岐が章になっている」形。その章を先の章へ
    繋いで正史がそちらを通ると、A の出口が飛ばされて A に ⚠ と破線が出ていた
    (2026-08-02 ユーザー報告)。出口を実際の境界へ寄せて直す。
    """
    n1, n2, n3 = _three_scenes(store)
    a = store.create_group("A", [n1["id"], n2["id"]])
    later = store.create_group("後の章", [n3["id"]])
    # A の**途中**(n1)から別の章へ直に入る形。いまは章のシーンの子はその章に
    # 入るので作れないが、この規則より前のデータには残っている
    branch = store.append_node({"beat": "寄り道", "cast": ["aya"]}, detached=True)
    side = store.create_group("寄り道章", [branch["id"]])
    store.conn.execute(
        "INSERT INTO edges(id, from_node, to_node, is_canon) VALUES('legacy',?,?,0)",
        (n1["id"], side["in_id"]),
    )
    store.conn.commit()
    assert store.parent_of(side["in_id"]) == n1["id"]  # A の中から直に入る形

    # 寄り道章の出口を後の章の入口へ繋ぐ = 正史がそちらを通る
    store.attach_node(side["out_id"], later["in_id"], replace_parent=True)
    store.make_canon(branch["id"])
    groups = {x["title"]: x for x in store.list_groups()}
    assert all(x["warning"] is None for x in groups.values())
    # A の出口は「正史が A を出る場所」= n1 の直後に寄っている
    assert store.parent_of(groups["A"]["out_id"]) == n1["id"]
    assert store.parent_of(side["in_id"]) == groups["A"]["out_id"]
    assert groups["A"]["route"] == [n1["id"]]
    # n2 は A のメンバーのまま(道から外れた分岐として残る)
    assert n2["id"] in groups["A"]["node_ids"]
    assert store.canon_path() == [n1["id"], branch["id"], n3["id"]]


def test_chapter_entry_is_normalized_to_the_exit(store):
    """章のシーンから次章の入口へ直に繋いでも、繋ぎ元は出口に読み替えられる。

    2026-08-02 ユーザー報告の再発防止。フラット表示からシーン → 次章の入口へ
    ドラッグすると出口を迂回する線ができ、そのときは何も起きないが、あとで
    正史がその線に乗った瞬間に「出口を通らずに…」の警告と破線として現れていた。
    """
    n1, n2, n3 = _three_scenes(store)
    a = store.create_group("A", [n1["id"], n2["id"]])
    b = store.create_group("B", [n3["id"]])
    # A の最後のシーンから B の入口へ直接繋ぐ(出口を迂回する操作)
    store.attach_node(n2["id"], b["in_id"], replace_parent=True)
    # 繋ぎ元は A の出口に読み替えられている
    assert store.parent_of(b["in_id"]) == a["out_id"]
    assert store.parent_of(a["out_id"]) == n2["id"]
    for entry in store.list_groups():
        assert entry["warning"] is None
    assert store.canon_path() == [n1["id"], n2["id"], n3["id"]]

    # 章の**途中**のシーンから別の章へ繋いでも、出口経由に読み替える
    # (2026-08-02 ユーザー判断「章の途中のノードが出口以外に外とつなげられるのは
    #  不自然。そんな用途もたぶんない」。当初は途中からの分岐を許していた)
    alt = store.append_node({"beat": "もし別の道なら", "cast": ["aya"]}, parent_id=n1["id"])
    store.add_node_to_group(a["id"], alt["id"])
    other = store.append_node({"beat": "別の章の中身", "cast": ["aya"]}, detached=True)
    c = store.create_group("C", [other["id"]])
    store.attach_node(alt["id"], c["in_id"], replace_parent=True)
    assert store.parent_of(c["in_id"]) == a["out_id"]


def test_attaching_an_island_into_a_chapter_adopts_it(store):
    """章のシーンに繋いだ未分類の枝は、その章に取り込む。

    `insert_node_after` は「前後が同じ章なら引き継ぐ」を持っていたのに、線を引く
    操作には無く、章の道の真ん中に未分類のシーンが挟まって
    「章の道が章の外のシーンを通っています」になっていた(2026-08-02 ユーザー報告)。
    """
    n1, n2, _n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    island = store.append_node({"beat": "独立シーン", "cast": ["aya"]}, detached=True)
    tail = store.append_node({"beat": "島の続き", "cast": ["aya"]}, parent_id=island["id"])

    # 章の途中(n1 と n2 のあいだ)へ挿し込む
    store.attach_node(n1["id"], island["id"])
    store.attach_node(tail["id"], n2["id"], replace_parent=True)
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["warning"] is None
    # 繋いだ枝は続きごと章のシーンになり、章の道に乗る
    assert store.get_node(island["id"])["group_id"] == g["id"]
    assert store.get_node(tail["id"])["group_id"] == g["id"]
    assert entry["route"] == [n1["id"], island["id"], tail["id"], n2["id"]]


def test_attaching_after_the_exit_does_not_adopt(store):
    """出口の先は章の外。そこに繋いだシーンは章に取り込まない。"""
    n1, n2, _n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    island = store.append_node({"beat": "章の次", "cast": ["aya"]}, detached=True)
    store.attach_node(g["out_id"], island["id"])
    assert store.get_node(island["id"])["group_id"] is None
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["warning"] is None


def test_group_route_excludes_islands_and_branches(store):
    """章の中の分岐・島はメンバーだが、ルート(読む道)には乗らない。"""
    n1, n2, n3 = _three_scenes(store)
    branch = store.append_node({"beat": "if", "cast": ["aya"]}, parent_id=n1["id"], force_draft=True)
    island = store.append_node({"beat": "作り置き", "cast": ["aya"]}, detached=True)
    g = store.create_group("第一章", [n1["id"], n2["id"], branch["id"], island["id"]])
    assert g["route"] == [n1["id"], n2["id"]]  # 正史に乗っている分だけ
    assert set(g["node_ids"]) == {n1["id"], n2["id"], branch["id"], island["id"]}
    assert g["node_ids"][:2] == g["route"]  # 並びはルートが先
    assert g["on_canon"] is True and g["warning"] is None
    # 鑑賞モードの章スコープはルートだけを読む
    store.seed_presets()
    preset = store.list_presets()[0]
    assert [e["node"]["id"] for e in store.list_renders(preset["id"], None, g["id"])] == g["route"]


def test_island_chapter_connect_flow(store):
    """島で章を作って編集し、あとで正史につなぐ流れ(2026-08-01 一般化の目的)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    i1 = store.append_node({"beat": "島1", "cast": ["aya"]}, detached=True)
    i2 = store.append_node({"beat": "島2", "cast": ["aya"]}, parent_id=i1["id"])
    g = store.create_group("作り置きの章", [i2["id"], i1["id"]])  # 順不同でも鎖順に整う
    assert g["node_ids"] == [i1["id"], i2["id"]]
    assert g["on_canon"] is False and g["warning"] is None
    with pytest.raises(ValueError):
        store.move_group(g["id"], None)  # 島の章は並べ替え対象外
    # 本編へは章の**入口**を繋ぐ(章の境界は in / out。docs/design/chapters.md §9)
    store.attach_node(n1["id"], g["in_id"])
    store.make_canon(i2["id"])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["on_canon"] is True
    assert store.canon_path() == [n1["id"], i1["id"], i2["id"]]


def test_group_dissolve_and_remove(store):
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"], n3["id"]])
    # メンバーは鎖でなくてよいので、途中のシーンも外せる。ただし出口から辿る道が
    # 章の外(外した n2)を通るようになるので、そこで打ち切られて警告が付く
    store.remove_node_from_group(n2["id"])
    entry = store.list_groups()[0]
    assert set(entry["node_ids"]) == {n1["id"], n3["id"]}
    assert entry["route"] == [n3["id"]] and entry["warning"] is not None
    store.remove_node_from_group(n3["id"])
    assert store.list_groups()[0]["node_ids"] == [n1["id"]]
    store.delete_group(g["id"])
    assert store.list_groups() == []
    assert store.get_node(n1["id"])["group_id"] is None  # シーンは残る


def test_add_node_to_group(store):
    """章の中で書いたシーンを章に入れる(繋がっている後続も一緒に)。

    章内ビューでシーンを足す / 島を繋いだときに呼ぶ。未分類のまま残ると
    章ビューで章カードの外に出てしまう(2026-08-02 ユーザー報告)。
    """
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    i1 = store.append_node({"beat": "島1", "cast": ["aya"]}, detached=True)
    i2 = store.append_node({"beat": "島2", "cast": ["aya"]}, parent_id=i1["id"])
    # まだ繋いでいない島も入れられる(メンバーは鎖でなくてよい)。後続も一緒に入る
    entry = store.add_node_to_group(g["id"], i1["id"])
    assert entry["node_ids"] == [n1["id"], n2["id"], i1["id"], i2["id"]]
    assert entry["route"] == [n1["id"], n2["id"]]  # 島はルートに乗らない
    assert entry["warning"] is None
    with pytest.raises(ValueError):
        store.add_node_to_group(g["id"], store.active_ending())  # 結末は入れられない
    other = store.create_group("第二章", [n3["id"]])
    with pytest.raises(ValueError):
        store.add_node_to_group(g["id"], n3["id"])  # 既に別の章のシーン
    # 同じ章に入れ直しても何も起きない(冪等)
    assert store.add_node_to_group(other["id"], n3["id"])["node_ids"] == [n3["id"]]


def test_group_cover_node(store):
    """章カードの表紙。章のシーンだけ指定でき、章から外れたら自動(None)に戻る。"""
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    assert g["cover_node_id"] is None  # 既定は自動導出(表示側で先頭の挿絵を使う)
    entry = store.update_group(g["id"], {"cover_node_id": n2["id"]})
    assert entry["cover_node_id"] == n2["id"]
    # 名前だけ変えても表紙は保たれる(exclude_unset で送られてこない)
    assert store.update_group(g["id"], {"title": "序章"})["cover_node_id"] == n2["id"]
    with pytest.raises(ValueError):
        store.update_group(g["id"], {"cover_node_id": n3["id"]})  # 章の外のシーン
    store.remove_node_from_group(n2["id"])  # 表紙のシーンが章から外れた
    assert store.list_groups()[0]["cover_node_id"] is None
    store.update_group(g["id"], {"cover_node_id": n1["id"]})
    assert store.update_group(g["id"], {"cover_node_id": None})["cover_node_id"] is None


def test_group_insert_inherits_when_inside(store):
    """章の中への割り込みは章を引き継ぐ。**出口の手前**も章の中(§9 の in / out)。"""
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    mid = store.insert_node_after(n1["id"], {"beat": "間", "cast": ["aya"]})
    assert store.get_node(mid["id"])["group_id"] == g["id"]  # 章の真ん中 → 引き継ぐ
    # 末尾の後ろ = 出口の手前なので、これも章の中(マーカー導入前は未分類だった)
    tail = store.insert_node_after(n2["id"], {"beat": "章の終わり際", "cast": ["aya"]})
    assert store.get_node(tail["id"])["group_id"] == g["id"]
    assert store.list_groups()[0]["route"] == [n1["id"], mid["id"], n2["id"], tail["id"]]
    # 章の外(出口の先)に足すと未分類のまま
    outside = store.insert_node_after(store.list_groups()[0]["out_id"], {"beat": "次章", "cast": ["aya"]})
    assert store.get_node(outside["id"])["group_id"] is None


def test_event_ids_preserved_on_replace(store):
    """id 付きで置換すればイベント ID が引き継がれる(参照が壊れない)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "記憶1", "importance": 0.5}},
    ])
    old_id = n1["events"][0]["id"]
    events = store.list_events(n1["id"])
    events[0]["payload"] = {**events[0]["payload"], "content": "記憶1(修正)"}
    new_events = store.replace_events(n1["id"], [
        {"id": e["id"], "type": e["type"], "payload": e["payload"], "source": e["source"]} for e in events
    ])
    assert new_events[0]["id"] == old_id
    assert new_events[0]["payload"]["content"] == "記憶1(修正)"


def _chapter_with_digest(store):
    """第一章(2 シーン + 記憶)+ 後続 1 シーンと、保存済みまとめを用意する。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "石橋で誓った", "importance": 0.8}},
    ])
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "ケンと決別した", "importance": 0.9}},
    ])
    n3 = store.append_node({"beat": "b3", "cast": ["aya"]})
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    mem_ids = [e["id"] for nid in (n1["id"], n2["id"]) for e in store.list_events(nid) if e["type"] == "memory_add"]
    g = store.save_group_digest(g["id"], [
        {"type": "memory_compress",
         "payload": {"char": "aya", "replaces": mem_ids, "summary": "第一章で誓いと決別を経た", "importance": 0.9}},
    ])
    return n1, n2, n3, g


def test_adding_scenes_inside_an_island_chapter_stays_draft(store):
    """正史でない章の中でシーンを足しても、エッジは実線(is_canon)にならない。

    as_canon は「親に連鎖の子が居なければ延長」という当て推量だが、島や正史でない
    章の中は**どのエッジも is_canon=0** なので必ず真になり、正史でないのに実線の
    エッジができていた(2026-08-02 ユーザー報告)。
    """
    store.append_node({"beat": "本編1", "cast": ["aya"]})
    i1 = store.append_node({"beat": "島1", "cast": ["aya"]}, detached=True)
    i2 = store.append_node({"beat": "島2", "cast": ["aya"]}, parent_id=i1["id"])
    g = store.create_group("島の章", [i1["id"], i2["id"]])
    assert g["on_canon"] is False

    def canon_of(parent, child):
        row = store.conn.execute(
            "SELECT is_canon FROM edges WHERE from_node = ? AND to_node = ?", (parent, child)
        ).fetchone()
        return row["is_canon"]

    # 章を作った直後、章の中のエッジは実線にならない(マーカーは is_canon=1 で挿さる)
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert canon_of(i1["id"], i2["id"]) == 0
    assert canon_of(entry["in_id"], i1["id"]) == 0
    assert canon_of(i2["id"], entry["out_id"]) == 0

    # ① 章の中のシーンを選んで「+ シーン」(append_node)。続けてその子にもう 1 つ
    added = store.append_node({"beat": "選択して追加", "cast": ["aya"]}, parent_id=i2["id"])
    assert added["status"] == "draft"
    assert canon_of(i2["id"], added["id"]) == 0
    # 親に連鎖の子が居ないので、従来はここが実線になっていた(ユーザー報告の症状)
    again = store.append_node({"beat": "さらに追加", "cast": ["aya"]}, parent_id=added["id"])
    assert again["status"] == "draft"
    assert canon_of(added["id"], again["id"]) == 0

    # ② 何も選ばずに「+ シーン」= 章の末尾(出口の手前)へ割り込み
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    ins = store.insert_node_after(entry["route"][-1], {"beat": "末尾へ割り込み", "cast": ["aya"]})
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert canon_of(entry["route"][-2], ins["id"]) == 0
    # 出口の手前に入り、章の読む道に乗る(島の章は is_canon で連鎖を辿れないため、
    # 一本道なら連鎖として扱う規則を入れた。従来は出口と並ぶ枝になっていた)
    assert entry["route"][-1] == ins["id"]
    assert store.parent_of(entry["out_id"]) == ins["id"]
    assert entry["warning"] is None


def test_move_group_marks_only_the_chapters_after_the_change(store):
    """A-B-C-D で B と C を入れ替えたとき、上流の A のまとめは古くならない。

    位置を canon_path(入口 / 出口を除く)で見ていたため、区間の先頭である入口が
    見つからず既定の 0 になり、全章に「要更新」が出ていた(2026-08-02 ユーザー報告)。
    """
    _setup_chars(store)
    scenes = {}
    groups = {}
    for name in ("A", "B", "C", "D"):
        scenes[name] = store.append_node({"beat": name, "cast": ["aya"]}, [
            {"type": "memory_add", "payload": {"char": "aya", "content": f"{name} の出来事", "importance": 0.5}},
        ])
    for name in ("A", "B", "C", "D"):
        g = store.create_group(name, [scenes[name]["id"]])
        mem = next(e["id"] for e in store.list_events(scenes[name]["id"]) if e["type"] == "memory_add")
        groups[name] = store.save_group_digest(g["id"], [
            {"type": "memory_compress",
             "payload": {"char": "aya", "replaces": [mem], "summary": f"{name} のまとめ", "importance": 0.5}},
        ])
    assert all(store.get_group(g["id"])["digest_stale"] == 0 for g in groups.values())

    # B を C の後ろへ(右クリックの「後ろへ」)
    store.move_group(groups["B"]["id"], groups["C"]["id"])
    assert store.canon_path() == [scenes[n]["id"] for n in ("A", "C", "B", "D")]
    assert store.get_group(groups["A"]["id"])["digest_stale"] == 0  # 上流は無関係
    for name in ("B", "C", "D"):
        assert store.get_group(groups[name]["id"])["digest_stale"] == 1, name


def test_digest_applies_at_chapter_boundary(store):
    n1, n2, n3, g = _chapter_with_digest(store)
    digest_id = g["digest_events"][0]["id"]
    # 章の中(末尾)は生の記憶のまま
    s2 = store.get_state(n2["id"])
    assert len(s2["chars"]["aya"]["memories"]) == 2
    # 境界の先では要約 1 件に置き換わる
    s3 = store.get_state(n3["id"])
    assert s3["chars"]["aya"]["memories"] == [digest_id]
    # まとめは memories 行にもなる(検索・表示用)
    row = store.conn.execute("SELECT content FROM memories WHERE id = ?", (digest_id,)).fetchone()
    assert row["content"] == "第一章で誓いと決別を経た"


def test_digest_allows_multiple_summaries_per_char(store):
    """キャラごとに複数のまとめを置ける(長い章は焦点ごとに分ける。生成側の既定)。

    同じ replaces を持つ memory_compress が並んでも壊れない: 1 件目で生の記憶が
    落ち、2 件目以降は追加だけになる。どちらも検索用の memories 行になる。
    """
    n1, n2, n3, g = _chapter_with_digest(store)
    first = g["digest_events"][0]
    g = store.save_group_digest(
        g["id"],
        [
            first,
            {
                "type": "memory_compress",
                "payload": {**first["payload"], "summary": "ケンとの決別で独りになった"},
            },
        ],
    )
    ids = [e["id"] for e in g["digest_events"]]
    assert len(ids) == 2 and ids[0] == first["id"]  # 既存の項目の ID は引き継ぐ
    assert store.get_state(n3["id"])["chars"]["aya"]["memories"] == ids  # 生の記憶は残らない
    rows = store.conn.execute(
        "SELECT id FROM memories WHERE id IN (?, ?)", (ids[0], ids[1])
    ).fetchall()
    assert len(rows) == 2


def test_digest_isolates_in_chapter_edit(store):
    """まとめ済みの章の中で記憶の文面だけ直しても(ID 引き継ぎ)、章の外へは波及しない。"""
    n1, n2, n3, g = _chapter_with_digest(store)
    store.seed_presets()
    for nid in (n1["id"], n2["id"], n3["id"]):
        store.save_render(nid, "default-third", None, f"散文-{nid}")
    events = store.list_events(n1["id"])
    events[0]["payload"] = {**events[0]["payload"], "content": "石橋で誓った(修正)"}
    store.replace_events(n1["id"], [
        {"id": e["id"], "type": e["type"], "payload": e["payload"], "source": e["source"]} for e in events
    ])
    # 章内の清書は stale、章の外(次章側)は保たれる
    assert store.latest_render(n1["id"], "default-third", None)["stale"] == 1
    assert store.latest_render(n2["id"], "default-third", None)["stale"] == 1
    assert store.latest_render(n3["id"], "default-third", None)["stale"] == 0
    # まとめには「要更新」が立つ
    assert store.get_group(g["id"])["digest_stale"] == 1


def test_digest_update_propagates_only_when_changed(store):
    n1, n2, n3, g = _chapter_with_digest(store)
    store.seed_presets()
    store.save_render(n3["id"], "default-third", None, "散文3")
    # 同じ内容で保存し直しても波及しない
    store.save_group_digest(g["id"], g["digest_events"])
    assert store.latest_render(n3["id"], "default-third", None)["stale"] == 0
    # 内容を変えると境界の先だけ波及する
    changed = [{**g["digest_events"][0],
                "payload": {**g["digest_events"][0]["payload"], "summary": "書き直したまとめ"}}]
    store.save_group_digest(g["id"], changed)
    assert store.latest_render(n3["id"], "default-third", None)["stale"] == 1
    assert store.get_state(n3["id"])["chars"]["aya"]["memories"] == [g["digest_events"][0]["id"]]


def test_digest_delete_restores_raw_state(store):
    n1, n2, n3, g = _chapter_with_digest(store)
    assert len(store.get_state(n3["id"])["chars"]["aya"]["memories"]) == 1
    store.delete_group_digest(g["id"])
    assert len(store.get_state(n3["id"])["chars"]["aya"]["memories"]) == 2  # 生に戻る
    assert store.get_group(g["id"])["digest_events"] is None


def test_move_group_reorders_chapters(store):
    """章の並べ替え: つなぎ替えがアトミックに行われ、章ラベルと分岐が保たれる。"""
    _setup_chars(store)
    scenes = [store.append_node({"beat": f"b{i}", "cast": ["aya"], "title": f"s{i}"}) for i in range(4)]
    ids = [n["id"] for n in scenes]
    g1 = store.create_group("第一章", ids[0:2])
    g2 = store.create_group("第二章", ids[2:4])
    branch = store.append_node({"beat": "分岐", "cast": ["aya"]}, parent_id=ids[1])
    # 第一章を第二章の後ろへ
    store.move_group(g1["id"], g2["id"])
    assert store.canon_path() == [ids[2], ids[3], ids[0], ids[1]]
    groups = store.list_groups()
    assert [g["title"] for g in groups] == ["第二章", "第一章"]
    # 章ラベルは保たれる(章のシーンから生やした分岐もその章のシーンになる)
    assert set(groups[1]["node_ids"]) == {*ids[0:2], branch["id"]}
    assert store.parent_of(branch["id"]) == ids[1]  # 分岐は章と一緒に移動
    ending = store.active_ending()
    # 結末は新しい末尾の章の**出口**に付く(章の境界は in / out)
    assert store.parent_of(ending) == groups[1]["out_id"]
    # 先頭(はじまりの直後)へ戻す
    store.move_group(g1["id"], None)
    assert store.canon_path() == [ids[0], ids[1], ids[2], ids[3]]


def test_move_group_marks_digests_stale(store):
    _setup_chars(store)
    scenes = [store.append_node({"beat": f"b{i}", "cast": ["aya"], "title": f"s{i}"}) for i in range(4)]
    ids = [n["id"] for n in scenes]
    g1 = store.create_group("第一章", ids[0:2])
    g2 = store.create_group("第二章", ids[2:4])
    store.save_group_digest(g1["id"], [
        {"type": "memory_compress", "payload": {"char": "aya", "replaces": [], "summary": "一章まとめ", "importance": 0.5}},
    ])
    store.save_group_digest(g2["id"], [
        {"type": "memory_compress", "payload": {"char": "aya", "replaces": [], "summary": "二章まとめ", "importance": 0.5}},
    ])
    store.move_group(g2["id"], None)  # 第二章を先頭へ
    # 前提(上流の文脈)が変わるので両方の章に要更新が立つ
    assert all(g["digest_stale"] == 1 for g in store.list_groups())


def test_group_label_survives_detach(store):
    """切り離しで章ラベルは消えない(2026-08-01 変更。以前は自動で解除していた)。
    切り離しは「そのシーン以下」を島にするので、章の出口も一緒に付いていく。
    道が入口まで届かなくなるので警告が出て、つなぎ直せば元に戻る。"""
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"], n3["id"]])
    store.detach_node(n3["id"])  # n3 以下(出口を含む)が島になる
    assert store.get_node(n3["id"])["group_id"] == g["id"]  # ラベルは残る
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["route"] == [n3["id"]]  # 出口に繋がっているのは n3 だけ
    assert entry["warning"] is not None  # 入口まで繋がっていない
    # つなぎ直して正史に戻すと、章が元どおり復活する
    store.attach_node(n2["id"], n3["id"])
    store.make_canon(n3["id"])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert entry["node_ids"] == [n1["id"], n2["id"], n3["id"]]
    assert entry["warning"] is None
    assert entry["on_canon"] is True


def test_validation_rejects_retired_and_unintroduced(store):
    _setup_chars(store)
    store.append_node({"beat": "b1", "cast": ["aya", "ken"]}, _intro_events("aya", "ken"))
    store.append_node({"beat": "ケン死亡", "cast": ["aya", "ken"]}, [
        {"type": "char_retire", "payload": {"char": "ken", "reason": "death"}},
    ])
    n3 = store.append_node({"beat": "亡霊のように登場", "cast": ["ken", "mob"]})
    errors = store.validate(n3["id"])
    assert any("退場済み" in e for e in errors)
    assert any("未登録" in e for e in errors)


def test_cast_derives_introduction(store):
    """登場は cast から導出する(char_introduce イベントは作らない)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "初登場", "cast": ["aya", "ken"]})
    assert n1["events"] == []  # 余計なイベントは作らない
    assert set(store.get_state(n1["id"])["chars"]) == {"aya", "ken"}
    assert store.validate(n1["id"]) == []
    # cast を編集すれば、そのシーン以降の状態にも即座に現れる
    store.create_character({"name": "ミオ", "id": "mio"})
    n2 = store.append_node({"beat": "続き", "cast": ["aya"]})
    assert "mio" not in store.get_state(n2["id"])["chars"]
    store.update_node(n2["id"], {"cast": ["aya", "mio"]})
    assert "mio" in store.get_state(n2["id"])["chars"]
    assert store.validate(n2["id"]) == []


def test_cast_does_not_resurrect_retired(store):
    _setup_chars(store)
    store.append_node({"beat": "b1", "cast": ["aya", "ken"]})
    store.append_node({"beat": "ケン死亡", "cast": ["aya", "ken"]}, [
        {"type": "char_retire", "payload": {"char": "ken", "reason": "death"}},
    ])
    n3 = store.append_node({"beat": "その後", "cast": ["aya", "ken"]})
    # 退場済みキャラには char_introduce を自動追加しない(警告に任せる)
    assert [e for e in n3["events"] if e["type"] == "char_introduce"] == []
    assert any("退場済み" in v for v in store.validate(n3["id"]))


def test_validation_allows_introduce_in_same_node(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "初登場", "cast": ["aya"]}, _intro_events("aya"))
    assert store.validate(n1["id"]) == []


def test_memories_index_rebuilt_from_events(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya") + [
        {"type": "memory_add", "payload": {"char": "aya", "content": "村が焼けた", "emotion": -0.9, "importance": 1.0, "refs": []}},
    ])
    rows = store.conn.execute("SELECT * FROM memories WHERE char_id = 'aya'").fetchall()
    assert len(rows) == 1
    assert rows[0]["content"] == "村が焼けた"
    assert rows[0]["story_order"] == 0
    # イベント置換で行も置き換わる
    store.replace_events(n1["id"], _intro_events("aya"))
    rows = store.conn.execute("SELECT * FROM memories WHERE char_id = 'aya'").fetchall()
    assert rows == []


def test_delete_leaf_and_missing(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": []})
    n2 = store.append_node({"beat": "b2", "cast": []})
    assert store.delete_node(n2["id"]) is True
    assert store.canon_path() == [n1["id"]]
    assert store.delete_node("nonexistent") is False


def test_delete_middle_node_splices_out(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "出会い", "cast": ["aya", "ken"]}, _intro_events("aya", "ken"))
    n2 = store.append_node({"beat": "誤解", "cast": ["aya", "ken"]}, [
        {"type": "relationship_update", "payload": {"char": "aya", "target": "ken", "delta": -0.6, "reason": "誤解"}},
    ])
    n3 = store.append_node({"beat": "決着", "cast": ["aya", "ken"]})
    # 途中の n2 を抜き取ると n1 → n3 が直結する
    assert store.delete_node(n2["id"]) is True
    assert store.canon_path() == [n1["id"], n3["id"]]
    # 抜いたシーンのイベントは下流の状態から消える
    s3 = store.get_state(n3["id"])
    assert "ken" not in s3["chars"]["aya"]["relationships"]


def test_delete_fork_node_reattaches_all_children(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya"))
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    n3 = store.append_node({"beat": "b3", "cast": ["aya"]})
    branch = store.append_node({"beat": "if 展開", "cast": ["aya"]}, parent_id=n2["id"], force_draft=True)
    # 分岐点 n2 を抜くと、連鎖の子(n3)も分岐の子(branch)も n1 に付け替わる
    assert store.delete_node(n2["id"]) is True
    assert store.canon_path() == [n1["id"], n3["id"]]
    assert store.parent_of(branch["id"]) == n1["id"]
    assert store.get_node(branch["id"])["status"] == "draft"


def test_delete_first_scene_splices_to_start(store):
    """最初のシーンを消すと、次のシーンが「はじまり」に直結して正史が繋がる
    (結末方式で変更。以前は子が根になっていた)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya"))
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]})
    assert store.delete_node(n1["id"]) is True
    start = store.conn.execute("SELECT id FROM nodes WHERE kind = 'start'").fetchone()["id"]
    assert store.parent_of(n2["id"]) == start
    assert store.canon_path() == [n2["id"]]


def test_branch_creation_and_state_isolation(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya") + [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "村"}},
    ])
    n2 = store.append_node({"beat": "正史: 街へ", "cast": ["aya"]}, [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "街"}},
    ])
    # n1 から分岐(what-if): 山へ
    b1 = store.append_node({"beat": "分岐: 山へ", "cast": ["aya"]}, [
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": "山"}},
    ], parent_id=n1["id"])
    assert b1["status"] == "draft"
    assert store.canon_path() == [n1["id"], n2["id"]]
    # path_to は「はじまり」マーカーを含む生のチェーンを返す
    assert store.path_to(b1["id"])[1:] == [n1["id"], b1["id"]]
    # 状態は独立: 正史側は街、分岐側は山
    assert store.get_state(n2["id"])["chars"]["aya"]["facts"]["location"] == "街"
    assert store.get_state(b1["id"])["chars"]["aya"]["facts"]["location"] == "山"


def test_make_canon_switches_path_and_status(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya"))
    n2 = store.append_node({"beat": "旧正史", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "旧正史の記憶"}},
    ])
    b1 = store.append_node({"beat": "新ルート", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "新ルートの記憶"}},
    ], parent_id=n1["id"])
    store.make_canon(b1["id"])
    assert store.canon_path() == [n1["id"], b1["id"]]
    assert store.get_node(b1["id"])["status"] == "canon"
    assert store.get_node(n2["id"])["status"] == "draft"
    # story_order も付け替わる(正史から外れた記憶は -1)
    orders = {r["content"]: r["story_order"] for r in store.conn.execute("SELECT * FROM memories")}
    assert orders["新ルートの記憶"] == 1
    assert orders["旧正史の記憶"] == -1


def test_extend_from_branch_and_make_canon(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya"))
    n2 = store.append_node({"beat": "正史側", "cast": ["aya"]})
    b1 = store.append_node({"beat": "分岐", "cast": ["aya"]}, parent_id=n1["id"])
    assert b1["status"] == "draft"
    # 分岐の先に伸ばす(b1 に canon の子は居ないので、b1 の線内では延長)
    b2 = store.append_node({"beat": "分岐の続き", "cast": ["aya"]}, parent_id=b1["id"])
    assert store.path_to(b2["id"])[1:] == [n1["id"], b1["id"], b2["id"]]
    # 正史は n1 → n2 のまま(n1 → b1 が canon でないため)
    assert store.canon_path() == [n1["id"], n2["id"]]
    store.make_canon(b2["id"])
    assert store.canon_path() == [n1["id"], b1["id"], b2["id"]]
    assert store.get_node(n2["id"])["status"] == "draft"


def test_delete_branch_root_does_not_duplicate_canon(store):
    """分岐の根を削除しても、付け替えエッジが正史を二重にしない。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, _intro_events("aya"))
    n2 = store.append_node({"beat": "正史の続き", "cast": ["aya"]})
    b1 = store.append_node({"beat": "分岐", "cast": ["aya"]}, parent_id=n1["id"])
    # 分岐の延長は(b1 の線内では)canon エッジになる
    b2 = store.append_node({"beat": "分岐の続き", "cast": ["aya"]}, parent_id=b1["id"])
    assert store.delete_node(b1["id"]) is True
    # b2 は n1 に付け替わるが draft のまま。正史は n1 → n2 で変わらない
    assert store.parent_of(b2["id"]) == n1["id"]
    canon_children = store.conn.execute(
        "SELECT COUNT(*) FROM edges WHERE from_node = ? AND is_canon = 1", (n1["id"],)
    ).fetchone()[0]
    assert canon_children == 1
    assert store.canon_path() == [n1["id"], n2["id"]]
    assert store.get_node(b2["id"])["status"] == "draft"


def test_memory_compress_materializes_memory_row(store):
    """memory_compress の要約も memories 行になる(検索から消えない)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "村が焼けた", "importance": 1.0}},
        {"type": "memory_add", "payload": {"char": "aya", "content": "ケンと出会った", "importance": 0.5}},
    ])
    ids = [e["id"] for e in store.get_node(n1["id"])["events"]]
    n2 = store.append_node({"beat": "b2", "cast": ["aya"]}, [
        {"type": "memory_compress", "payload": {"char": "aya", "summary": "故郷を失いケンと旅している", "replaces": ids}},
    ])
    compress_id = store.get_node(n2["id"])["events"][0]["id"]
    row = store.conn.execute("SELECT * FROM memories WHERE id = ?", (compress_id,)).fetchone()
    assert row is not None
    assert row["content"] == "故郷を失いケンと旅している"
    # state 側は要約だけを参照している
    memories = store.get_state(n2["id"])["chars"]["aya"]["memories"]
    assert memories == [compress_id]


def test_replace_events_tolerates_malformed_memory_payload(store):
    """必須フィールドを欠く memory_add で置換が途中で壊れない(行は作らない)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    store.replace_events(n1["id"], [
        {"type": "memory_add", "payload": {"content": "char が無い"}},
        {"type": "memory_add", "payload": {"char": "aya", "content": "正常な記憶"}},
    ])
    rows = store.conn.execute("SELECT content FROM memories").fetchall()
    assert [r["content"] for r in rows] == ["正常な記憶"]


def test_delete_node_removes_renders(store):
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    store.seed_presets()
    store.save_render(n1["id"], "default-third", None, "散文")
    store.delete_node(n1["id"])
    rows = store.conn.execute("SELECT * FROM renders WHERE node_id = ?", (n1["id"],)).fetchall()
    assert rows == []


def test_graph_matches_get_node_shape(store):
    """graph() の一括組み立てが get_node のノード形と一致し続けること(N+1 解消の回帰)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]}, [
        {"type": "memory_add", "payload": {"char": "aya", "content": "記憶1", "importance": 0.5}},
        {"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "goal", "value": "旅"}},
    ])
    store.append_node({"beat": "b2", "cast": ["aya", "ken"]})
    graph = store.graph()
    # graph にははじまり / 結末マーカーも含まれるので、シーンだけを正史と比べる
    assert [n["id"] for n in graph["nodes"] if not n["kind"]] == store.canon_path()
    for node in graph["nodes"]:
        assert node == store.get_node(node["id"])
    n1_in_graph = next(n for n in graph["nodes"] if n["id"] == n1["id"])
    assert n1_in_graph["events"] == store.list_events(n1["id"])


def test_remove_tail_member_then_resync_keeps_canon(store):
    """章の末尾メンバーを外した後の resync が、間のシーンを正史から抜かないこと。

    外したシーンは tail(章の最後の正史メンバー)と出口の間に挟まる形になるが、
    出口自体は正史に乗っているので配線は正しい。_realign_boundaries がここで
    挟み直すと、間のシーンが正史から黙って抜け落ちていた(2026-08-10 修正)。
    """
    n1, n2, n3 = _three_scenes(store)
    store.create_group("第一章", [n1["id"], n2["id"], n3["id"]])
    store.remove_node_from_group(n3["id"])
    # 何かグラフ操作をすると _resync_canon → _realign_boundaries が走る
    n4 = store.append_node({"beat": "b4", "cast": ["aya"]})
    assert store.canon_path() == [n1["id"], n2["id"], n3["id"], n4["id"]]


def test_append_after_detaching_ending_keeps_single_canon_chain(store):
    """結末を切り離したまま末尾に + シーンしても canon エッジが二重にならないこと。

    章があると canon_path(マーカー除外)の末尾には出口マーカーへの canon エッジが
    残っており、無条件に canon で足すと正史の導出(fetchone)が不定になっていた。
    """
    n1, n2, n3 = _three_scenes(store)
    store.create_group("第一章", [n1["id"], n2["id"], n3["id"]])
    store.detach_node(store.active_ending())
    store.append_node({"beat": "b4", "cast": ["aya"]})
    dup = store.conn.execute(
        "SELECT from_node, COUNT(*) AS c FROM edges WHERE is_canon = 1"
        " GROUP BY from_node HAVING c > 1"
    ).fetchall()
    assert dup == []


def test_membership_and_route_changes_mark_digest_stale(store):
    """メンバーの出入り・ルート差し替えで、まとめに「要更新」が立つこと。"""
    n1, n2, n3, g = _chapter_with_digest(store)
    assert store.get_group(g["id"])["digest_stale"] == 0
    island = store.append_node({"beat": "島", "cast": ["aya"]}, detached=True)
    store.add_node_to_group(g["id"], island["id"])
    assert store.get_group(g["id"])["digest_stale"] == 1
    store.save_group_digest(g["id"], store.get_group(g["id"])["digest_events"])  # リセット
    assert store.get_group(g["id"])["digest_stale"] == 0
    store.remove_node_from_group(island["id"])
    assert store.get_group(g["id"])["digest_stale"] == 1
    store.save_group_digest(g["id"], store.get_group(g["id"])["digest_events"])  # リセット
    branch = store.append_node({"beat": "if", "cast": ["aya"]}, parent_id=n1["id"], force_draft=True)
    store.set_group_route(g["id"], branch["id"])
    assert store.get_group(g["id"])["digest_stale"] == 1


def test_delete_group_removes_digest_memories(store):
    """章を解除したら、まとめの記憶行も消え、下流は生の状態に戻ること。

    残すと検索・文脈に「亡霊の要約記憶」として出続けていた(2026-08-10 修正)。
    """
    n1, n2, n3, g = _chapter_with_digest(store)
    digest_id = g["digest_events"][0]["id"]
    assert store.conn.execute("SELECT 1 FROM memories WHERE id = ?", (digest_id,)).fetchone()
    assert store.get_state(n3["id"])["chars"]["aya"]["memories"] == [digest_id]
    store.delete_group(g["id"])
    assert store.conn.execute("SELECT 1 FROM memories WHERE id = ?", (digest_id,)).fetchone() is None
    assert len(store.get_state(n3["id"])["chars"]["aya"]["memories"]) == 2


def test_replace_events_broken_payload_completes(store):
    """壊れた payload でも置換が半端に止まらないこと(境界チェックは全波及に倒す)。"""
    n1, n2, n3, g = _chapter_with_digest(store)
    store.replace_events(n1["id"], [
        {"type": "fact_set", "payload": {"scope": "char", "key": "k", "value": "v"}},  # char 欠落
    ])
    assert [e["type"] for e in store.list_events(n1["id"])] == ["fact_set"]


def test_save_render_stale_flag(store):
    """save_render(stale=True) は最初から stale で保存される(清書中の編集検知用)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    store.seed_presets()
    store.save_render(n1["id"], "default-third", None, "散文", stale=True)
    assert store.latest_render(n1["id"], "default-third", None)["stale"] == 1


def test_group_out_realign_does_not_create_cycle(store):
    """出口の下流にあるシーンを章に入れて道にしようとしても、エッジに循環を作らない
    (2026-09-06 レビューで発見)。以前は current → out を張るだけで current が出口の
    子孫かどうかを見ておらず、out → X → out の循環で正史の根が失われていた。"""
    n1, n2, n3 = _three_scenes(store)
    g = store.create_group("第一章", [n1["id"], n2["id"]])
    entry = next(x for x in store.list_groups() if x["id"] == g["id"])
    assert store.parent_of(n3["id"]) == entry["out_id"]
    before = store.canon_path()
    # 出口より下流のシーンは章に入れられない
    with pytest.raises(ValueError):
        store.add_node_to_group(g["id"], n3["id"])
    # 万一入っていても(旧データ)、出口の付け替えで循環は作らない
    store.conn.execute("UPDATE nodes SET group_id = ? WHERE id = ?", (g["id"], n3["id"]))
    store.conn.commit()
    store.make_canon(n3["id"])
    assert store.canon_path() == before
    assert store.parent_of(entry["out_id"]) == n2["id"]
    assert n3["id"] not in store.path_to(entry["out_id"])  # out → n3 → out の循環が無い


def test_digest_memory_story_order_follows_structure_changes(store):
    """章のまとめ(digest)の記憶も、構造の変更で story_order が追従する
    (2026-09-06 修正)。以前は memories JOIN events で回すため events に無い digest の
    行が取り残され、時間減衰の基準がずれたままになっていた。"""
    n1, n2, n3, g = _chapter_with_digest(store)
    digest_id = next(e["id"] for e in g["digest_events"] if e["type"] == "memory_compress")
    row = store.conn.execute("SELECT story_order FROM memories WHERE id = ?", (digest_id,)).fetchone()
    assert row["story_order"] == store.canon_path().index(n2["id"])
    # はじまりの直後に割り込ませると、章の道の末尾(n2)の位置が 1 つ後ろへずれる
    start = store.parent_of(n1["id"])
    store.insert_node_after(start, {"beat": "b0", "cast": ["aya"]})
    row = store.conn.execute("SELECT story_order FROM memories WHERE id = ?", (digest_id,)).fetchone()
    assert row["story_order"] == store.canon_path().index(n2["id"])


def test_update_character_marks_renders_stale(store):
    """外見・口調などは清書プロンプトに載るので、そのキャラが登場するシーンの清書を
    stale にする(update_place と同型。2026-09-06 修正)。"""
    _setup_chars(store)
    n1 = store.append_node({"beat": "b1", "cast": ["aya"]})
    n2 = store.append_node({"beat": "b2", "cast": ["ken"]})
    preset = store.list_presets()[0]
    r1 = store.save_render(n1["id"], preset["id"], None, "本文1")
    r2 = store.save_render(n2["id"], preset["id"], None, "本文2")
    store.update_character("aya", {"color": "#000000"})  # 見た目だけなら stale にしない
    assert store.latest_render(n1["id"], preset["id"], None)["stale"] == 0
    store.update_character("aya", {"appearance": "長い黒髪"})
    assert store.latest_render(n1["id"], preset["id"], None)["stale"] == 1
    assert store.latest_render(n2["id"], preset["id"], None)["stale"] == 0
    assert r1["id"] != r2["id"]


def _two_chapters_with_branch(store):
    """一章(n1 → n2、n1 から分岐 b)→ 二章(n3)。全シーンに最新の清書があり、一章はまとめ済み。"""
    def add(beat, parent=None, draft=False):
        events = [{"type": "fact_set", "payload": {"scope": "char", "char": "aya", "key": "location", "value": beat}}]
        return store.append_node(
            {"title": beat, "beat": beat, "cast": ["aya"]}, events, parent_id=parent, force_draft=draft)["id"]

    ids = {b: add(b) for b in ("n1", "n2", "n3")}
    first = store.create_group("一章", [ids["n1"], ids["n2"]])
    store.create_group("二章", [ids["n3"]])
    ids["b"] = add("b", parent=ids["n1"], draft=True)
    store.save_group_digest(first["id"], [
        {"type": "memory_compress", "payload": {"char": "aya", "summary": "要約", "replaces": []}}])
    for node_id in ids.values():
        store.save_render(node_id, "default-third", None, "散文")
    return ids, first


@pytest.mark.parametrize("how", ["route", "canon", "attach"])
def test_switching_the_chapter_route_marks_later_renders_and_digest_stale(store, how):
    """章の読む道を変える 3 つの操作は、どれも後ろの章の清書と、その章のまとめを「要更新」にする。"""
    ids, first = _two_chapters_with_branch(store)
    if how == "route":
        store.set_group_route(first["id"], ids["b"])
    elif how == "canon":
        store.make_canon(ids["b"])
    else:
        store.attach_node(ids["b"], first["out_id"], replace_parent=True)
    assert store.state_before(ids["n3"])["chars"]["aya"]["facts"]["location"] == "b"
    assert store.latest_render(ids["n3"], "default-third", None)["stale"]
    assert not store.latest_render(ids["n1"], "default-third", None)["stale"]
    assert store.get_group(first["id"])["digest_stale"]


def test_choosing_the_current_route_again_keeps_renders(store):
    ids, _ = _two_chapters_with_branch(store)
    store.make_canon(ids["n2"])
    assert not store.latest_render(ids["n3"], "default-third", None)["stale"]


@pytest.mark.parametrize("how", ["attach", "detach"])
def test_rewiring_inside_a_chapter_marks_its_digest_stale(store, how):
    ids, first = _two_chapters_with_branch(store)
    if how == "attach":
        store.attach_node(ids["b"], ids["n2"], replace_parent=True)
    else:
        store.detach_node(ids["n2"])
    assert store.get_group(first["id"])["digest_stale"]


def test_rewiring_a_whole_chapter_keeps_its_digest(store):
    """章ごと(入口)を動かしても、章の中の材料は変わらない。"""
    _, first = _two_chapters_with_branch(store)
    store.detach_node(first["in_id"])
    assert not store.get_group(first["id"])["digest_stale"]
