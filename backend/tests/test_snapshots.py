"""スナップショット(チェックポイント)— 保存・復元・世代管理(docs/design/snapshots.md)。"""

import asyncio
from pathlib import Path

import pytest

import db
import snapshots
from store import Store


@pytest.fixture(autouse=True)
def _clear_throttle():
    snapshots._last_auto.clear()
    yield
    snapshots._last_auto.clear()


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "lib"
    root.mkdir()
    return Store(db.connect(root / "story-graph.db"), root=str(root))


def test_create_list_delete(store, tmp_path):
    assert snapshots.list_snapshots(store) == []
    snap = snapshots.create(store, "手動テスト")
    assert snap["label"] == "手動テスト"
    assert snap["kind"] == "manual"
    assert (tmp_path / "lib" / "snapshots" / f"{snap['id']}.db").exists()
    entries = snapshots.list_snapshots(store)
    assert [e["id"] for e in entries] == [snap["id"]]
    assert entries[0]["size"] > 0
    assert snapshots.delete(store, snap["id"]) is True
    assert snapshots.list_snapshots(store) == []
    assert snapshots.delete(store, "nonexistent") is False


def test_interrupted_index_write_keeps_the_list(store, monkeypatch):
    """一覧の書き込みが途中で落ちても、それまでのスナップショットは一覧に残る。"""
    snap = snapshots.create(store, "先に撮った分")
    real = Path.write_text

    def crash(self, data, *args, **kwargs):
        real(self, data[:10], *args, **kwargs)
        raise OSError("ディスクがいっぱいです")

    with monkeypatch.context() as m:
        m.setattr(Path, "write_text", crash)
        with pytest.raises(OSError):
            snapshots.create(store, "書いている途中で落ちた分")
    assert [e["id"] for e in snapshots.list_snapshots(store)] == [snap["id"]]


def test_restore_roundtrip(store):
    store.create_character({"name": "アヤ", "id": "aya"})
    snap = snapshots.create(store, "アヤだけ")
    store.create_character({"name": "ケン", "id": "ken"})
    assert store.known_char_ids() == {"aya", "ken"}

    snapshots.restore(store, snap["id"])
    assert store.known_char_ids() == {"aya"}
    # 復元後も接続は使える(書き込みできる)
    store.create_character({"name": "ミオ", "id": "mio"})
    assert store.known_char_ids() == {"aya", "mio"}

    # 復元の直前の状態は「復元の前」として自動保存されている
    pre = [e for e in snapshots.list_snapshots(store) if e["label"] == "復元の前"]
    assert len(pre) == 1
    snapshots.restore(store, pre[0]["id"])
    assert store.known_char_ids() == {"aya", "ken"}


def test_restore_missing_raises(store):
    with pytest.raises(KeyError):
        snapshots.restore(store, "nonexistent")


def test_auto_throttle(store):
    asyncio.run(snapshots.auto(store, "削除の前", 60))
    asyncio.run(snapshots.auto(store, "削除の前", 60))  # 間隔内なのでスキップ
    assert len(snapshots.list_snapshots(store)) == 1
    # 別ラベルは独立にスロットルされる
    asyncio.run(snapshots.auto(store, "正史切替の前", 0))
    asyncio.run(snapshots.auto(store, "正史切替の前", 0))  # 間隔なし = 毎回
    assert len(snapshots.list_snapshots(store)) == 3


def test_auto_without_root_is_noop():
    store = Store(db.connect(":memory:"))
    asyncio.run(snapshots.auto(store, "x", 0))  # 例外にならず何もしない
    with pytest.raises(RuntimeError):
        snapshots.create(store, "x")


def test_restore_oldest_auto_at_capacity(store, monkeypatch):
    """auto が満杯のとき最古の auto を復元しても、「復元の前」の自動保存の
    prune が復元対象そのものを消さないこと(2026-08-10 修正)。"""
    monkeypatch.setattr(snapshots, "MAX_AUTO", 2)
    store.create_character({"name": "アヤ", "id": "aya"})
    oldest = snapshots.create(store, "最古", kind="auto")
    store.create_character({"name": "ケン", "id": "ken"})
    snapshots.create(store, "新しい", kind="auto")
    snapshots.restore(store, oldest["id"])
    assert store.known_char_ids() == {"aya"}


def test_prune_keeps_manual(store, monkeypatch):
    monkeypatch.setattr(snapshots, "MAX_AUTO", 3)
    manual = snapshots.create(store, "手動", kind="manual")
    for i in range(5):
        snapshots.create(store, f"自動{i}", kind="auto")
    entries = snapshots.list_snapshots(store)
    autos = [e for e in entries if e["kind"] == "auto"]
    assert len(autos) == 3
    assert [e["label"] for e in autos] == ["自動4", "自動3", "自動2"]  # 新しい順に残る
    assert any(e["id"] == manual["id"] for e in entries)  # manual は残る


def test_gc_assets_protects_snapshot_references(store, tmp_path):
    """スナップショットだけが参照する画像は GC で消えない。"""
    import os
    import time

    assets = store.assets_dir()
    old = 2 * 60 * 60  # grace(1時間)を超えた古さにする
    for name in ("kept.png", "orphan.png"):
        path = tmp_path / "lib" / "assets" / "images" / name
        path.write_bytes(b"png")
        os.utime(path, (time.time() - old, time.time() - old))
    assert assets is not None
    # kept.png を参照した状態でスナップショット → 参照を外す
    store.create_place({"name": "港", "id": "port"})
    store.update_place("port", {"image_path": "kept.png"})
    snapshots.create(store, "参照あり")
    store.update_place("port", {"image_path": None})
    removed = store.gc_assets()
    assert removed == 1  # orphan.png だけが消える
    assert (tmp_path / "lib" / "assets" / "images" / "kept.png").exists()
    assert not (tmp_path / "lib" / "assets" / "images" / "orphan.png").exists()


def test_delete_failure_keeps_snapshot_listed(store, monkeypatch):
    snap = snapshots.create(store, "削除不可")
    path = snapshots._snapshot_path(store.root, snap["id"])
    original = type(path).unlink

    def fail_target(self, *args, **kwargs):
        if self == path:
            raise PermissionError("使用中")
        return original(self, *args, **kwargs)

    monkeypatch.setattr(type(path), "unlink", fail_target)
    with pytest.raises(PermissionError):
        snapshots.delete(store, snap["id"])
    assert path.exists()
    assert [entry["id"] for entry in snapshots.list_snapshots(store)] == [snap["id"]]


def test_delete_all_kinds_preserves_current_work(store):
    store.create_character({"name": "アヤ", "id": "aya"})
    snapshots.create(store, "自動", kind="auto")
    snapshots.create(store, "手動", kind="manual")
    snapshots.create(store, "制作: 作業前", kind="manual")
    targets = snapshots.list_snapshots(store)
    later = snapshots.create(store, "確認後の保存", kind="manual")
    for snap in targets:
        assert snapshots.delete(store, snap["id"])
    assert store.known_char_ids() == {"aya"}
    assert [entry["id"] for entry in snapshots.list_snapshots(store)] == [later["id"]]
    assert sorted(p.name for p in snapshots._snapshot_dir(store.root).glob("*.db")) == [f"{later['id']}.db"]
