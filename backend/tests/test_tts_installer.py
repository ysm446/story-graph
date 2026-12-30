"""TTS サーバーの置き場(設定 tts_server_dir_<engine>)と、外の置き場を消さない約束。"""

import asyncio
import json
import os
from pathlib import Path

import pytest

import app_settings
import tts_installer as inst


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    """既定の置き場(runtime/tts/)を tmp に差し替える。"""
    root = tmp_path / "runtime"
    monkeypatch.setattr(inst, "RUNTIME_DIR", root)
    monkeypatch.setattr(inst, "TTS_DIR", root / "tts")
    return root


def _installed(path):
    path.mkdir(parents=True)
    (path / inst.MARKER_NAME).write_text(json.dumps({"engine": "irodori", "commit": "abc"}), encoding="utf-8")
    (path / "server.py").write_text("x", encoding="utf-8")
    return path


def _settings(path):
    return {inst.server_dir_key("irodori"): str(path)}


def test_install_dir_defaults_to_runtime(runtime):
    assert inst.install_dir("irodori") == runtime / "tts" / "irodori"
    assert inst.install_dir("irodori", {inst.server_dir_key("irodori"): "  "}) == runtime / "tts" / "irodori"
    assert not inst.is_external("irodori", {})
    # 既定の場所をそのまま書いても「外」とは扱わない(消してよい場所のまま)
    assert not inst.is_external("irodori", _settings(runtime / "tts" / "irodori"))


def test_configured_dir_is_used_for_status(runtime, tmp_path):
    shared = _installed(tmp_path / "shared" / "irodori")
    st = inst.status("irodori", _settings(shared))
    assert st["installed"] and not st["incomplete"]
    assert st["install_dir"] == str(shared)
    assert st["default_install_dir"] == str(runtime / "tts" / "irodori")
    assert st["install_external"] and st["install_blocked"]
    # ほかのエンジンの設定は効かない
    assert not inst.status("other", _settings(shared))["installed"]
    # 設定が無ければ既定の場所を見る(そこには無い)
    st = inst.status("irodori", {})
    assert not st["installed"] and not st["install_external"] and not st["install_blocked"]


def test_server_dir_setting_is_app_scoped():
    assert app_settings.is_app_key(inst.server_dir_key("irodori"))


def test_uninstall_refuses_external_dir(runtime, tmp_path):
    shared = _installed(tmp_path / "shared" / "irodori")
    with pytest.raises(RuntimeError):
        inst.uninstall("irodori", _settings(shared))
    assert (shared / "server.py").exists() and (shared / inst.MARKER_NAME).exists()


def test_uninstall_default_dir_removes_it(runtime):
    path = _installed(runtime / "tts" / "irodori")
    inst.uninstall("irodori", {})
    assert not path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Junction は Windows だけ")
def test_uninstall_default_junction_keeps_target(runtime, tmp_path):
    import _winapi

    shared = _installed(tmp_path / "shared" / "irodori")
    link = runtime / "tts" / "irodori"
    link.parent.mkdir(parents=True)
    _winapi.CreateJunction(str(shared), str(link))
    assert inst.status("irodori", {})["installed"]
    inst.uninstall("irodori", {})
    assert not link.exists() and not link.is_junction()
    assert (shared / "server.py").exists() and (shared / inst.MARKER_NAME).exists()


def test_install_refuses_non_empty_external_dir(runtime, tmp_path, monkeypatch):
    shared = _installed(tmp_path / "shared" / "irodori")
    monkeypatch.setattr(inst.shutil, "which", lambda name: "git")
    engine = {"id": "irodori", "install": {"git": "https://example.invalid/x.git"}}

    async def run():
        async for _ in inst.install(engine, _settings(shared)):
            pass

    with pytest.raises(RuntimeError, match="中身がある"):
        asyncio.run(run())
    assert (shared / "server.py").exists() and (shared / inst.MARKER_NAME).exists()


def _run_install(engine, monkeypatch, tmp_path):
    """git / uv を実行せず、install が流すコマンドだけを記録する。"""
    calls = []

    async def fake_run(cmd, cwd=None, env=None):
        calls.append([str(a) for a in cmd])
        if cmd[1] == "clone":
            Path(cmd[-1]).mkdir(parents=True, exist_ok=True)  # clone 先(コマンドの最後)
        return
        yield  # async generator にする

    monkeypatch.setattr(inst.shutil, "which", lambda name: "git" if name == "git" else "uv")
    monkeypatch.setattr(inst, "run_streaming", fake_run)
    monkeypatch.setattr(inst, "_git_head", lambda git, path: "abc1234")

    async def run():
        return [ev async for ev in inst.install(engine, {})]

    events = asyncio.run(run())
    return calls, events


def test_install_pins_commit(runtime, tmp_path, monkeypatch):
    sha = "61012c760f22f7b4a6c21c5c5f8f9e148120b6f9"
    engine = {"id": "pinned", "install": {"git": "https://example.invalid/x.git", "commit": sha}}
    calls, events = _run_install(engine, monkeypatch, tmp_path)
    dest = str(runtime / "tts" / "pinned")
    # --branch はコミットを指せないので、取り出さずに clone してからコミットへ切り替える
    assert calls[0][:2] == ["git", "clone"] and "--no-checkout" in calls[0] and "--branch" not in calls[0]
    assert calls[1] == ["git", "-C", dest, "checkout", "--detach", sha]
    assert events[-1]["phase"] == "done"
    marker = json.loads((runtime / "tts" / "pinned" / inst.MARKER_NAME).read_text(encoding="utf-8"))
    assert marker["ref"] == sha and marker["commit"] == "abc1234"


def test_install_without_commit_clones_branch(runtime, tmp_path, monkeypatch):
    engine = {"id": "floating", "install": {"git": "https://example.invalid/x.git", "ref": "main"}}
    calls, _ = _run_install(engine, monkeypatch, tmp_path)
    assert calls == [["git", "clone", "--depth", "1", "--branch", "main", "https://example.invalid/x.git", str(runtime / "tts" / "floating")]]


# ---- サーバー本体の共用(エンジン定義の server。蒸留版 irodori-v5-pdd → irodori-v5) ----

def test_shared_server_uses_host_engine_dir(runtime, tmp_path):
    assert inst.server_id("irodori-v5-pdd") == "irodori-v5"
    assert inst.server_id("irodori-v5") == "irodori-v5"
    assert inst.server_id("no-such-engine") == "no-such-engine"  # 定義の無い ID は読み替えない
    # 既定の置き場も、設定で指した置き場も、サーバー本体を持つエンジンのものを見る
    assert inst.install_dir("irodori-v5-pdd") == runtime / "tts" / "irodori-v5"
    shared = _installed(tmp_path / "shared" / "irodori-v5")
    settings = {inst.server_dir_key("irodori-v5"): str(shared)}
    st = inst.status("irodori-v5-pdd", settings)
    assert st["installed"] and st["install_external"] and st["install_dir"] == str(shared)
    assert st["server_engine"] == "irodori-v5"
    assert inst.status("irodori-v5", settings)["server_engine"] == "irodori-v5"
    # 自分の ID の設定キーは見ない(置き場は 1 つだけ)
    own = {inst.server_dir_key("irodori-v5-pdd"): str(shared)}
    assert inst.install_dir("irodori-v5-pdd", own) == runtime / "tts" / "irodori-v5"
    with pytest.raises(RuntimeError, match="アプリからは消しません"):
        inst.uninstall("irodori-v5-pdd", settings)


def test_shared_server_installs_host_engine(runtime, tmp_path, monkeypatch):
    import tts

    host = tts.get_engine("irodori-v5")
    calls, events = _run_install(tts.get_engine("irodori-v5-pdd"), monkeypatch, tmp_path)
    dest = runtime / "tts" / "irodori-v5"
    assert calls[0][-2:] == [host["install"]["git"], str(dest)]
    assert calls[1][-1] == host["install"]["commit"]
    assert events[-1] == {"phase": "done", "path": str(dest), "seconds": events[-1]["seconds"]}
    assert json.loads((dest / inst.MARKER_NAME).read_text(encoding="utf-8"))["engine"] == "irodori-v5"


def test_is_installed_matches_status_without_counting_files(tmp_path, monkeypatch):
    """サーバーの起動前の確認。数万ファイルの容量を数えると、その間ほかの API まで止まる。"""
    key = tts_installer.server_dir_key(tts_installer.server_id("irodori"))
    settings = {key: str(tmp_path / "server")}
    assert not tts_installer.is_installed("irodori", settings)  # フォルダが無い
    (tmp_path / "server").mkdir()
    assert not tts_installer.is_installed("irodori", settings)  # 途中で失敗した(目印が無い)
    (tmp_path / "server" / tts_installer.MARKER_NAME).write_text("{}", encoding="utf-8")
    with monkeypatch.context() as m:
        m.setattr(tts_installer, "dir_size", lambda path: pytest.fail("容量を数えている"))
        assert tts_installer.is_installed("irodori", settings)
    assert tts_installer.status("irodori", settings)["installed"]
