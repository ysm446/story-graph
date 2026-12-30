"""TTS エンジンが使う Hugging Face のモデルの版(固定・更新の確認・更新・前の版へ戻す・古い版の掃除)。

設計: docs/design/voice.md §2.3。

- エンジン定義の models に、サーバーが取りに行くリポジトリ・既定の版(コミット)・使うファイルを書く。
  サーバーは版を指定せずに main を取りに行くので、起動口(tts_engines/launchers/irodori_pinned.py)が
  STORY_GRAPH_HF_PINS で受けた版に差し替える。ここはその値を作る
- 更新した版は、アプリ単位の設定 tts_model_rev:<repo> に持つ(PC ごと。モデルのキャッシュは PC にあるため)。
  **リポジトリごと**なので、コーデックのように複数のエンジンが使うものは 1 か所で上げれば全部に効く。
  空なら定義の既定の版。前の版は tts_model_prev:<repo>(戻すため)
- 更新は「取得が最後まで終わってから版を切り替える」。取得は別プロセス(中止できるように)で、
  使うファイルが前の版と同じものはハードリンク(だめならコピー)で新しい版のスナップショットに置いてから取る。
  Windows の HF キャッシュはシンボリックリンクが無いと版ごとに全ファイルを持つので、置かないと全部を取り直す
- 使うファイルの中身が最新と同じ(README だけの更新など)なら、版は動かさない
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator

import managed_process
import tts
from installer_common import dir_size

REV_PREFIX = "tts_model_rev:"
PREV_PREFIX = "tts_model_prev:"
FETCH_SCRIPT = Path(__file__).resolve().parent / "hf_fetch.py"
CHECK_TIMEOUT_SEC = 30


def models(engine: dict[str, Any]) -> list[dict[str, Any]]:
    return [m for m in engine.get("models") or [] if m.get("repo") and m.get("revision")]


def find_model(engine: dict[str, Any], repo: str) -> dict[str, Any]:
    for model in models(engine):
        if model["repo"] == repo:
            return model
    raise ValueError(f"{engine.get('label') or engine['id']} は {repo} を使いません")


def revision(model: dict[str, Any], settings: dict[str, str]) -> str:
    return (settings.get(REV_PREFIX + model["repo"]) or "").strip() or model["revision"]


def previous(model: dict[str, Any], settings: dict[str, str]) -> str | None:
    prev = (settings.get(PREV_PREFIX + model["repo"]) or "").strip()
    return prev if prev and prev != revision(model, settings) else None


def pins_env(engine: dict[str, Any], settings: dict[str, str]) -> str:
    """起動口に渡す STORY_GRAPH_HF_PINS("owner/repo@コミット;...")。"""
    return ";".join(f"{m['repo']}@{revision(m, settings)}" for m in models(engine))


def cache_revisions(engine: dict[str, Any], settings: dict[str, str]) -> dict[str, str]:
    """音声キャッシュの鍵に混ぜる版。既定の版のままのものは混ぜない(固定する前に作ったキャッシュの鍵を変えないため)。"""
    return {m["repo"]: rev for m in models(engine) if (rev := revision(m, settings)) != m["revision"]}


def hub_cache_dir(models_dir: str) -> Path:
    """サーバーと同じ HF のキャッシュ(launch の HF_HOME = <モデルフォルダ>/hf-cache)。
    モデルフォルダが無い環境では、サーバーも HF の既定のキャッシュを使う。"""
    if models_dir:
        return Path(models_dir) / "hf-cache" / "hub"
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"])
    home = os.environ.get("HF_HOME") or str(Path.home() / ".cache" / "huggingface")
    return Path(home) / "hub"


def repo_dir(cache: Path, repo: str) -> Path:
    return cache / f"models--{repo.replace('/', '--')}"


def snapshot_dir(cache: Path, repo: str, rev: str) -> Path:
    return repo_dir(cache, repo) / "snapshots" / rev


def _fetching_mark(cache: Path, repo: str, rev: str) -> Path:
    """取得の途中の印。取得を始めるときに置き、最後まで取れたら消す。"""
    return cache / f".story-graph-fetching-{repo.replace('/', '--')}-{rev}"


def _size(path: Path) -> int:
    try:
        return dir_size(path) if path.is_dir() else path.stat().st_size
    except OSError:
        return 0  # 数えている間に消えた(取得の途中のファイルは名前が変わる)


def _patterns(model: dict[str, Any]) -> list[str]:
    return [str(p) for p in model.get("files") or ["*"]]


def _matches(path: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(path, p) for p in patterns)


def is_cached(model: dict[str, Any], rev: str, cache: Path) -> bool:
    """その版の使うファイルが手元にそろっているか(パターンごとに 1 つ以上ある)。
    取得が途中で切れた版は、ワイルドカードの一部だけが置かれていてもそろっているように見えるので、印で見分ける。"""
    snap = snapshot_dir(cache, model["repo"], rev)
    if not snap.is_dir() or _fetching_mark(cache, model["repo"], rev).exists():
        return False
    for pattern in _patterns(model):
        if any(ch in pattern for ch in "*?["):
            if not any(p.is_file() for p in snap.glob(pattern)):
                return False
        elif not (snap / pattern).is_file():
            return False
    return True


def _shared_with(repo: str, engine_id: str) -> list[str]:
    return [e.get("label") or e["id"] for e in tts.list_engines()
            if e["id"] != engine_id and any(m["repo"] == repo for m in models(e))]


def _keep_revisions(repo: str, settings: dict[str, str], engine: dict[str, Any]) -> set[str]:
    """掃除で残す版: どれかのエンジン(と渡されたエンジン)がいま使う版・前の版・定義の既定の版。"""
    keep: set[str] = set()
    for e in [engine, *tts.list_engines()]:
        for m in models(e):
            if m["repo"] == repo:
                keep.update({m["revision"], revision(m, settings)})
                if prev := previous(m, settings):
                    keep.add(prev)
    return keep


def _unused(repo: str, settings: dict[str, str], cache: Path, engine: dict[str, Any]) -> list[Path]:
    root = repo_dir(cache, repo)
    keep = _keep_revisions(repo, settings, engine)
    found = [p for p in (root / "snapshots").glob("*") if p.is_dir() and p.name not in keep]
    found += [p for p in (root / "blobs").glob("*.incomplete") if p.is_file()]  # 途中で切れた取得の残り
    return found


def status(engine: dict[str, Any], settings: dict[str, str], models_dir: str) -> list[dict[str, Any]]:
    cache = hub_cache_dir(models_dir)
    out = []
    for m in models(engine):
        rev = revision(m, settings)
        prev = previous(m, settings)
        unused = _unused(m["repo"], settings, cache, engine)
        out.append({
            "repo": m["repo"],
            "label": m.get("label") or m["repo"],
            "revision": rev,
            "default_revision": m["revision"],
            "cached": is_cached(m, rev, cache),
            "previous": prev,
            "previous_cached": bool(prev) and is_cached(m, prev, cache),
            "shared_with": _shared_with(m["repo"], engine["id"]),
            "unused_bytes": sum(_size(p) for p in unused),
        })
    return out


# ---- 更新の確認(ネットワーク) -------------------------------------------------

def _file_ids(api: Any, repo: str, rev: str, patterns: list[str]) -> dict[str, tuple[str, int]]:
    from huggingface_hub.hf_api import RepoFile

    files: dict[str, tuple[str, int]] = {}
    for item in api.list_repo_tree(repo, revision=rev, recursive=True):
        if isinstance(item, RepoFile) and _matches(item.path, patterns):
            sha = item.lfs.sha256 if item.lfs else item.blob_id
            files[item.path] = (str(sha), int(item.lfs.size if item.lfs else item.size))
    return files


def _check_one(model: dict[str, Any], current: str) -> dict[str, Any]:
    from huggingface_hub import HfApi

    api = HfApi()
    commits = list(api.list_repo_commits(model["repo"]))
    if not commits:
        raise RuntimeError(f"{model['repo']} の更新の履歴を読めませんでした")
    latest = commits[0]
    newer: list[dict[str, str]] = []
    known = False
    for c in commits:
        if c.commit_id == current:
            known = True
            break
        newer.append({"id": c.commit_id, "title": c.title, "date": c.created_at.isoformat()})
    result: dict[str, Any] = {
        "repo": model["repo"],
        "current": current,
        "latest": latest.commit_id,
        "latest_date": latest.created_at.isoformat(),
        "commits": newer[:20],
        "more_commits": max(0, len(newer) - 20),
        # 使っている版が履歴に無い(上流が履歴を書き換えた)
        "current_unknown": not known,
    }
    if latest.commit_id == current:
        return {**result, "state": "latest", "changed_files": [], "download_bytes": 0}
    patterns = _patterns(model)
    old = _file_ids(api, model["repo"], current, patterns) if known else {}
    new = _file_ids(api, model["repo"], latest.commit_id, patterns)
    changed = sorted(p for p in new if old.get(p, ("", 0))[0] != new[p][0])
    removed = sorted(set(old) - set(new))
    state = "same_files" if not changed and not removed else "changed"
    return {
        **result,
        "state": state,
        "changed_files": changed,
        "removed_files": removed,
        "download_bytes": sum(new[p][1] for p in changed),
    }


async def check(engine: dict[str, Any], settings: dict[str, str]) -> list[dict[str, Any]]:
    """エンジンの各モデルについて、上流の最新の版と、使うファイルが変わったかを調べる。"""

    async def one(model: dict[str, Any]) -> dict[str, Any]:
        current = revision(model, settings)
        try:
            return await asyncio.wait_for(asyncio.to_thread(_check_one, model, current), CHECK_TIMEOUT_SEC)
        except asyncio.TimeoutError:
            return {"repo": model["repo"], "current": current, "state": "error",
                    "message": f"Hugging Face が {CHECK_TIMEOUT_SEC} 秒以内に応答しませんでした"}
        except Exception as e:  # noqa: BLE001 — 1 つ失敗しても他のモデルの結果は返す
            return {"repo": model["repo"], "current": current, "state": "error", "message": f"{type(e).__name__}: {e}"}

    return list(await asyncio.gather(*(one(m) for m in models(engine))))


# ---- 更新(取得してから切り替える) ---------------------------------------------

def _seed_unchanged(model: dict[str, Any], cache: Path, old_rev: str, new_rev: str, changed: list[str]) -> int:
    """前の版にあって中身が変わらないファイルを、新しい版のスナップショットに置く(取り直さないため)。
    置いた数を返す。HF は置き場にファイルがあれば取得しない。"""
    old_snap = snapshot_dir(cache, model["repo"], old_rev)
    new_snap = snapshot_dir(cache, model["repo"], new_rev)
    if not old_snap.is_dir():
        return 0
    placed = 0
    patterns = _patterns(model)
    for src in old_snap.rglob("*"):
        rel = src.relative_to(old_snap).as_posix()
        if not src.is_file() or rel in changed or not _matches(rel, patterns):
            continue
        dest = new_snap / rel
        if dest.exists():
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.link(src.resolve(), dest)
        except OSError:
            shutil.copy2(src, dest)
        placed += 1
    return placed


def _progress_bytes(cache: Path, repo: str, rev: str, since: float) -> int:
    """取得の進み具合のおおよそ: 取得を始めてから書かれた、途中のファイルと版のスナップショットの大きさ。"""
    root = repo_dir(cache, repo)
    total = 0
    for folder in (root / "blobs", snapshot_dir(cache, repo, rev)):
        if not folder.is_dir():
            continue
        for p in folder.rglob("*"):
            try:
                st = p.stat(follow_symlinks=False)
            except OSError:
                continue
            if p.is_file() and not p.is_symlink() and st.st_mtime >= since:
                total += st.st_size
    return total


async def update(
    engine: dict[str, Any], repo: str, target: str, changed: list[str], settings: dict[str, str], models_dir: str,
    expected_bytes: int = 0,
) -> AsyncIterator[dict[str, Any]]:
    """target の版を取得し、終わったら設定を切り替える。進捗を dict で yield する(最後の phase は done)。
    中止(呼び出し側のキャンセル)では取得のプロセスを止め、版は切り替えない。"""
    model = find_model(engine, repo)
    current = revision(model, settings)
    cache = hub_cache_dir(models_dir)
    started = time.time()
    if not is_cached(model, target, cache):
        cache.mkdir(parents=True, exist_ok=True)
        mark = _fetching_mark(cache, repo, target)
        mark.touch()
        placed = await asyncio.to_thread(_seed_unchanged, model, cache, current, target, changed)
        if placed:
            yield {"phase": "step", "label": f"変わっていないファイル {placed} 個を前の版から置きました"}
        yield {"phase": "step", "label": f"{repo} を取得しています…"}
        cmd = [sys.executable, str(FETCH_SCRIPT), repo, target, str(cache), json.dumps(_patterns(model))]
        log_path = cache / f".story-graph-fetch-{repo.replace('/', '--')}.log"
        with open(log_path, "wb") as log_file:
            proc = subprocess.Popen(
                cmd, stdout=log_file, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                creationflags=managed_process.NO_WINDOW, env={**os.environ, "PYTHONUTF8": "1"},
            )
            try:
                while proc.poll() is None:
                    await asyncio.sleep(1)
                    yield {"phase": "progress", "bytes": _progress_bytes(cache, repo, target, started),
                           "total": expected_bytes}
            finally:
                if proc.poll() is None:  # 中止(SSE の切断)。版は切り替えない
                    managed_process.kill_tree(proc)
        if proc.returncode != 0:
            tail = log_path.read_text(encoding="utf-8", errors="replace").strip().splitlines()[-5:]
            raise RuntimeError(f"{repo} の取得に失敗しました。版は切り替えていません。\n" + "\n".join(tail))
        mark.unlink(missing_ok=True)
        if not is_cached(model, target, cache):
            raise RuntimeError(f"{repo} を取得しましたが、使うファイルがそろっていません。版は切り替えていません")
    yield {"phase": "switch", "settings": {REV_PREFIX + repo: target, PREV_PREFIX + repo: current}}
    yield {"phase": "done", "revision": target, "previous": current, "seconds": round(time.time() - started)}


def revert_settings(engine: dict[str, Any], repo: str, settings: dict[str, str], models_dir: str) -> dict[str, str]:
    """前の版に戻す設定(いまの版が新しい「前の版」になる)。前の版が手元に無ければ ValueError。"""
    model = find_model(engine, repo)
    prev = previous(model, settings)
    if not prev:
        raise ValueError(f"{repo} には戻せる前の版がありません")
    if not is_cached(model, prev, hub_cache_dir(models_dir)):
        raise ValueError(f"{repo} の前の版({prev[:7]})は手元にありません(消したか、取得が途中です)")
    return {REV_PREFIX + repo: prev, PREV_PREFIX + repo: revision(model, settings)}


def cleanup(engine: dict[str, Any], repo: str, settings: dict[str, str], models_dir: str) -> int:
    """どのエンジンも使わない版のスナップショットと、途中で切れた取得の残りを消す。消した大きさを返す。"""
    find_model(engine, repo)
    cache = hub_cache_dir(models_dir)
    freed = 0
    for path in _unused(repo, settings, cache, engine):
        if path.is_dir():
            freed += dir_size(path)
            shutil.rmtree(path)
        else:
            freed += path.stat().st_size
            path.unlink()
    return freed
