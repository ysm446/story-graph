"""TTS のモデルの版(tts_models)。docs/design/voice.md §2.3。ネットワークは使わない(HfApi は偽物)。"""

import asyncio
import importlib.util
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

import tts
import tts_manager
import tts_models
import voice

V5 = "irodori-v5"
MODEL = "Aratako/Irodori-TTS-v5-Small"
CODEC = "Aratako/Semantic-DACVAE-Japanese-32dim"
OLD, NEW = "a" * 40, "b" * 40


def _engine(revision: str = OLD) -> dict:
    return {
        "id": "fake",
        "models": [
            {"repo": MODEL, "revision": revision, "files": ["model.safetensors", "tokenizer/*"], "label": "モデル"},
            {"repo": CODEC, "revision": "c" * 40, "files": ["weights.pth"], "label": "音声コーデック"},
        ],
    }


def _snapshot(models_dir: Path, repo: str, rev: str, files: dict[str, str]) -> Path:
    snap = tts_models.snapshot_dir(tts_models.hub_cache_dir(str(models_dir)), repo, rev)
    for rel, text in files.items():
        (snap / rel).parent.mkdir(parents=True, exist_ok=True)
        (snap / rel).write_text(text, encoding="utf-8")
    return snap


def _run(gen):
    async def collect():
        return [p async for p in gen]

    return asyncio.run(collect())


# ---- 版の決め方と起動口に渡す値 -------------------------------------------------

def test_revision_defaults_to_definition_and_follows_settings():
    engine = _engine()
    assert tts_models.pins_env(engine, {}) == f"{MODEL}@{OLD};{CODEC}@{'c' * 40}"
    settings = {tts_models.REV_PREFIX + MODEL: NEW, tts_models.PREV_PREFIX + MODEL: OLD}
    assert tts_models.pins_env(engine, settings).startswith(f"{MODEL}@{NEW};")
    assert tts_models.previous(engine["models"][0], settings) == OLD
    # 既定から変えたものだけがキャッシュの鍵に入る
    assert tts_models.cache_revisions(engine, {}) == {}
    assert tts_models.cache_revisions(engine, settings) == {MODEL: NEW}


def test_launch_spec_passes_pins_from_settings(tmp_path):
    engine = tts.get_engine(V5)
    settings = {"tts_models_dir": str(tmp_path), tts_models.REV_PREFIX + CODEC: NEW}
    _, env = tts_manager.launch_spec(engine, settings, "uv")
    assert f"{CODEC}@{NEW}" in env["STORY_GRAPH_HF_PINS"].split(";")


def test_cache_key_unchanged_while_on_default_revisions():
    """既定の版のままなら、版を固定する前と同じ鍵(作ってあった音声キャッシュを使い続ける)。"""
    body, voice_ = {"input": "こんにちは"}, {}
    plain = voice.cache_key(V5, body, voice_)
    assert voice.cache_key(V5, body, voice_, {}) == plain
    assert voice.cache_key(V5, body, voice_, {MODEL: NEW}) != plain


def test_settings_keys_are_per_pc():
    import app_settings

    assert app_settings.is_app_key(tts_models.REV_PREFIX + MODEL)
    assert app_settings.is_app_key(tts_models.PREV_PREFIX + MODEL)


# ---- 手元の版 ------------------------------------------------------------------

def test_is_cached_needs_every_pattern(tmp_path):
    model = _engine()["models"][0]
    cache = tts_models.hub_cache_dir(str(tmp_path))
    _snapshot(tmp_path, MODEL, OLD, {"model.safetensors": "w"})
    assert not tts_models.is_cached(model, OLD, cache)  # tokenizer が無い
    _snapshot(tmp_path, MODEL, OLD, {"tokenizer/tokenizer.json": "t"})
    assert tts_models.is_cached(model, OLD, cache)
    assert not tts_models.is_cached(model, NEW, cache)


def test_status_and_cleanup_keep_used_previous_and_default(tmp_path, monkeypatch):
    engine = _engine()
    monkeypatch.setattr(tts, "list_engines", lambda: [engine])
    files = {"model.safetensors": "w", "tokenizer/t.json": "t"}
    for rev in (OLD, NEW, "d" * 40, "e" * 40):
        _snapshot(tmp_path, MODEL, rev, files)
    blobs = tts_models.repo_dir(tts_models.hub_cache_dir(str(tmp_path)), MODEL) / "blobs"
    blobs.mkdir(parents=True)
    (blobs / "x.incomplete").write_bytes(b"12345")
    # いま NEW、前の版 d、定義の既定 OLD → e と途中の残りだけが消える
    settings = {tts_models.REV_PREFIX + MODEL: NEW, tts_models.PREV_PREFIX + MODEL: "d" * 40}
    row = tts_models.status(engine, settings, str(tmp_path))[0]
    assert row["revision"] == NEW and row["cached"] and row["previous_cached"]
    assert row["unused_bytes"] == len("w") + len("t") + 5
    assert tts_models.cleanup(engine, MODEL, settings, str(tmp_path)) == 7
    snaps = {p.name for p in (tts_models.repo_dir(tts_models.hub_cache_dir(str(tmp_path)), MODEL) / "snapshots").iterdir()}
    assert snaps == {OLD, NEW, "d" * 40}
    assert not (blobs / "x.incomplete").exists()


def test_revert_swaps_with_previous_only_when_cached(tmp_path):
    engine = _engine()
    settings = {tts_models.REV_PREFIX + MODEL: NEW, tts_models.PREV_PREFIX + MODEL: OLD}
    with pytest.raises(ValueError, match="手元にありません"):
        tts_models.revert_settings(engine, MODEL, settings, str(tmp_path))
    _snapshot(tmp_path, MODEL, OLD, {"model.safetensors": "w", "tokenizer/t.json": "t"})
    patch = tts_models.revert_settings(engine, MODEL, settings, str(tmp_path))
    assert patch == {tts_models.REV_PREFIX + MODEL: OLD, tts_models.PREV_PREFIX + MODEL: NEW}
    with pytest.raises(ValueError, match="前の版がありません"):
        tts_models.revert_settings(engine, MODEL, {}, str(tmp_path))


# ---- 更新の確認(偽の HfApi) ----------------------------------------------------

class _FakeApi:
    def __init__(self, commits, trees):
        self._commits, self._trees = commits, trees

    def list_repo_commits(self, repo):
        return [SimpleNamespace(commit_id=c, title=f"commit {c[:1]}", created_at=datetime(2026, 12, 16, tzinfo=timezone.utc))
                for c in self._commits]

    def list_repo_tree(self, repo, revision, recursive):
        from huggingface_hub.hf_api import RepoFile

        out = []
        for path, sha in self._trees[revision].items():
            out.append(RepoFile(path=path, size=len(sha), oid=sha, lfs={"oid": sha, "size": 100, "pointerSize": 1}))
        return out


def _check(monkeypatch, commits, trees, current=OLD):
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "HfApi", lambda: _FakeApi(commits, trees))
    return tts_models._check_one(_engine()["models"][0], current)


def test_check_reports_latest(monkeypatch):
    assert _check(monkeypatch, [OLD], {})["state"] == "latest"


def test_check_same_files_when_only_readme_changed(monkeypatch):
    trees = {OLD: {"model.safetensors": "w1", "tokenizer/t.json": "t1", "README.md": "r1"},
             NEW: {"model.safetensors": "w1", "tokenizer/t.json": "t1", "README.md": "r2"}}
    result = _check(monkeypatch, [NEW, OLD], trees)
    assert result["state"] == "same_files" and result["latest"] == NEW
    assert [c["id"] for c in result["commits"]] == [NEW]


def test_check_lists_changed_files_and_size(monkeypatch):
    trees = {OLD: {"model.safetensors": "w1", "tokenizer/t.json": "t1"},
             NEW: {"model.safetensors": "w2", "tokenizer/t.json": "t1"}}
    result = _check(monkeypatch, [NEW, OLD], trees)
    assert result["state"] == "changed"
    assert result["changed_files"] == ["model.safetensors"] and result["download_bytes"] == 100


# ---- 更新(取得してから切り替える) ---------------------------------------------

def _fake_fetch(tmp_path, monkeypatch, body: str) -> None:
    script = tmp_path / "fetch.py"
    script.write_text(textwrap.dedent(body), encoding="utf-8")
    monkeypatch.setattr(tts_models, "FETCH_SCRIPT", script)


def test_update_seeds_unchanged_files_then_switches(tmp_path, monkeypatch):
    engine = _engine()
    old = _snapshot(tmp_path, MODEL, OLD, {"model.safetensors": "w1", "tokenizer/t.json": "t1"})
    # 取得の代わり: 変わったファイル(model.safetensors)だけを書く
    _fake_fetch(tmp_path, monkeypatch, """
        import sys
        from pathlib import Path
        repo, rev, cache = sys.argv[1], sys.argv[2], Path(sys.argv[3])
        snap = cache / ("models--" + repo.replace("/", "--")) / "snapshots" / rev
        assert (snap / "tokenizer" / "t.json").read_text() == "t1"  # 前の版から置いてある
        (snap / "model.safetensors").write_text("w2")
    """)
    events = _run(tts_models.update(engine, MODEL, NEW, ["model.safetensors"], {}, str(tmp_path)))
    phases = [e["phase"] for e in events]
    assert phases[-2:] == ["switch", "done"]
    assert events[-2]["settings"] == {tts_models.REV_PREFIX + MODEL: NEW, tts_models.PREV_PREFIX + MODEL: OLD}
    assert (old / "model.safetensors").read_text() == "w1"  # 前の版はそのまま


def test_update_failure_does_not_switch(tmp_path, monkeypatch):
    engine = _engine()
    _snapshot(tmp_path, MODEL, OLD, {"model.safetensors": "w1", "tokenizer/t.json": "t1"})
    _fake_fetch(tmp_path, monkeypatch, """
        import sys
        print("network is down")
        sys.exit(3)
    """)
    events = []
    with pytest.raises(RuntimeError, match="版は切り替えていません"):
        async def collect():
            async for p in tts_models.update(engine, MODEL, NEW, ["model.safetensors"], {}, str(tmp_path)):
                events.append(p)

        asyncio.run(collect())
    assert "switch" not in [e["phase"] for e in events]


def test_update_after_partial_fetch_fetches_again(tmp_path, monkeypatch):
    """取得が途中で切れると、ワイルドカードの一部だけが置かれていてもそろっているように見える。
    次の「更新」で取得を飛ばして、欠けた版へ切り替えない。"""
    engine = _engine()
    _snapshot(tmp_path, MODEL, OLD, {"model.safetensors": "w1", "tokenizer/a.json": "a1", "tokenizer/b.json": "b1"})
    changed = ["model.safetensors", "tokenizer/b.json"]
    write = """
        import sys
        from pathlib import Path
        repo, rev, cache = sys.argv[1], sys.argv[2], Path(sys.argv[3])
        snap = cache / ("models--" + repo.replace("/", "--")) / "snapshots" / rev
        (snap / "model.safetensors").write_text("w2")
    """
    _fake_fetch(tmp_path, monkeypatch, write + "    sys.exit(3)\n")  # tokenizer/b.json の手前で切れた
    with pytest.raises(RuntimeError, match="版は切り替えていません"):
        _run(tts_models.update(engine, MODEL, NEW, changed, {}, str(tmp_path)))
    cache = tts_models.hub_cache_dir(str(tmp_path))
    assert not tts_models.is_cached(engine["models"][0], NEW, cache)

    _fake_fetch(tmp_path, monkeypatch, write + "    (snap / 'tokenizer' / 'b.json').write_text('b2')\n")
    events = _run(tts_models.update(engine, MODEL, NEW, changed, {}, str(tmp_path)))
    assert events[-1]["phase"] == "done"
    assert (tts_models.snapshot_dir(cache, MODEL, NEW) / "tokenizer" / "b.json").read_text() == "b2"
    assert tts_models.is_cached(engine["models"][0], NEW, cache)


# ---- 起動口 -------------------------------------------------------------------

def _load_launcher(monkeypatch, pins: str):
    monkeypatch.setenv("STORY_GRAPH_HF_PINS", pins)
    path = tts.ENGINES_DIR / "launchers" / "irodori_pinned.py"
    spec = importlib.util.spec_from_file_location("irodori_pinned_test", path)
    module = importlib.util.module_from_spec(spec)
    import huggingface_hub

    monkeypatch.setattr(huggingface_hub, "snapshot_download", lambda *a, **k: ("snap", a, k))
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", lambda *a, **k: ("file", a, k))
    spec.loader.exec_module(module)
    return module, huggingface_hub


def test_launcher_pins_only_listed_repos(monkeypatch):
    module, hub = _load_launcher(monkeypatch, f"{MODEL}@{NEW};{CODEC}@{OLD}")
    assert module.PINS == {MODEL: NEW, CODEC: OLD}
    assert hub.snapshot_download(repo_id=MODEL)[2]["revision"] == NEW
    assert hub.hf_hub_download(repo_id=CODEC, filename="weights.pth")[2]["revision"] == OLD
    assert "revision" not in hub.snapshot_download(repo_id="other/repo")[2]
    # 呼び出し側が版を指定したら、それを優先する
    assert hub.snapshot_download(repo_id=MODEL, revision="main")[2]["revision"] == "main"


def test_launcher_rejects_malformed_pins(monkeypatch):
    with pytest.raises(SystemExit):
        _load_launcher(monkeypatch, "no-revision-here")


def test_fetch_script_is_runnable_with_app_python():
    assert tts_models.FETCH_SCRIPT.is_file()
    assert Path(sys.executable).is_file()


def test_update_abort_kills_fetch_and_does_not_switch(tmp_path, monkeypatch):
    """中止(SSE の切断 = 非同期ジェネレーターを閉じる)では、取得のプロセスを止め、版は切り替えない。"""
    engine = _engine()
    pid_file = tmp_path / "pid"
    _fake_fetch(tmp_path, monkeypatch, f"""
        import os, time
        open(r"{pid_file}", "w").write(str(os.getpid()))
        time.sleep(60)
    """)

    async def run():
        gen = tts_models.update(engine, MODEL, NEW, ["model.safetensors"], {}, str(tmp_path))
        phases = []
        async for p in gen:
            phases.append(p["phase"])
            if p["phase"] == "progress":
                break
        await gen.aclose()
        return phases

    phases = asyncio.run(run())
    assert "switch" not in phases
    import psutil

    pid = int(pid_file.read_text())
    assert not psutil.pid_exists(pid) or psutil.Process(pid).status() == psutil.STATUS_ZOMBIE


# ---- API(隔離した DB とモデルフォルダ) ----------------------------------------

def test_api_update_switches_settings_and_revert(tmp_path, monkeypatch):
    import app as app_mod
    import db
    import embed
    from fastapi.testclient import TestClient
    from store import Store

    monkeypatch.setattr(embed, "is_ready", lambda: False)
    monkeypatch.setattr(embed, "available", lambda: False)
    monkeypatch.delenv("STORY_GRAPH_APP_DATA", raising=False)  # 設定は隔離した DB に置く
    connection = db.connect(":memory:")
    store = Store(connection)
    monkeypatch.setattr(app_mod, "store", store)
    store.set_settings({"tts_engine": V5, "tts_models_dir": str(tmp_path)})
    _snapshot(tmp_path, MODEL, tts.get_engine(V5)["models"][0]["revision"], {"model.safetensors": "w", "tokenizer/t.json": "t"})
    # 取得の代わり: 使うファイルを書くだけ
    _fake_fetch(tmp_path, monkeypatch, """
        import sys
        from pathlib import Path
        repo, rev, cache = sys.argv[1], sys.argv[2], Path(sys.argv[3])
        snap = cache / ("models--" + repo.replace("/", "--")) / "snapshots" / rev
        (snap / "model.safetensors").write_text("w2")
    """)
    client = TestClient(app_mod.app)
    try:
        before = client.get("/tts/models").json()
        assert [m["repo"] for m in before["models"]] == [MODEL, CODEC, "sony/silentcipher"]
        assert before["models"][0]["cached"] and not before["models"][1]["cached"]

        res = client.post("/tts/models/update", json={"repo": MODEL, "revision": NEW, "changed_files": ["model.safetensors"]})
        assert res.status_code == 200 and '"phase": "done"' in res.text
        assert store.get_settings()[tts_models.REV_PREFIX + MODEL] == NEW
        row = client.get("/tts/models").json()["models"][0]
        assert row["revision"] == NEW and row["previous_cached"]

        reverted = client.post("/tts/models/revert", json={"repo": MODEL}).json()
        assert reverted["models"][0]["revision"] == tts.get_engine(V5)["models"][0]["revision"]
        assert client.post("/tts/models/revert", json={"repo": "other/repo"}).status_code == 400
    finally:
        connection.close()
