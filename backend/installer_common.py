"""自動インストーラー(llama_installer / comfy_installer / tts_installer)が共有するフォルダ操作と、
GitHub のリリース一覧の取得。

どれも runtime/ の下に置いたフォルダを、使用中なら壊さずに失敗させてから消す・置き換える。
"""
from __future__ import annotations

import asyncio
import os
import shutil
import stat
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

import httpx

import managed_process


def dir_size(path: Path) -> int:
    """フォルダ配下のファイルサイズ合計(消したときに空く量の表示用)。シンボリックリンクは数えない。"""
    total = 0
    for p in path.rglob("*"):
        try:
            if p.is_file() and not p.is_symlink():
                total += p.stat().st_size
        except OSError:
            continue
    return total


def rmtree(path: Path) -> None:
    """フォルダを消す。掴まれていて消せないものは残す(残骸は次の起動時に回収する)。

    Windows では読み取り専用のファイル(git の .git/objects の中身など)がそれだけで消せず、
    残骸が毎回残り続ける。属性を外してやり直す。
    """
    def retry(func: Callable[..., Any], target: str, _exc: BaseException) -> None:
        if func not in (os.unlink, os.rmdir):
            return
        try:
            os.chmod(target, stat.S_IWRITE)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onexc=retry)


# 取り消されたあとも続ける片付け。参照を持たないと、終わる前に GC で消えることがある
_cleanups: set[asyncio.Task] = set()


class InstallJob:
    """展開と置き換えを別スレッドで進め、終わりに一時ファイルを片付ける。

    取り消しても、動き始めたスレッドは止まらない。その間に片付けると、開いたままの書庫や書き込み途中の
    フォルダを消せず、数 GB が %TEMP% と runtime/ に残る。スレッドの終わりを待ってから消す。
    片付けは別のタスクで続けるので、待つ側が重ねて取り消されても(SSE の切断)最後まで進む。
    """

    def __init__(self) -> None:
        self.cancelled = threading.Event()  # 長くかかる処理が、途中でやめる合図に使う
        self._running: asyncio.Future | None = None

    async def run(self, func: Callable[..., Any], *args: Any) -> Any:
        self._running = asyncio.ensure_future(asyncio.to_thread(func, *args))
        return await asyncio.shield(self._running)

    async def discard(self, *paths: Path) -> None:
        self.cancelled.set()
        task = asyncio.create_task(self._discard(paths))
        _cleanups.add(task)
        task.add_done_callback(_cleanups.discard)
        await asyncio.shield(task)

    async def _discard(self, paths: tuple[Path, ...]) -> None:
        if self._running is not None:
            await asyncio.wait([self._running])
        await asyncio.to_thread(_remove_paths, paths)


def _remove_paths(paths: tuple[Path, ...]) -> None:
    """消す。書き込み中だったファイルが閉じるまで少し間があるので、消せなければ何度か試す。"""
    for path in paths:
        for wait in (0.0, 0.2, 1.0, 3.0):
            time.sleep(wait)
            if path.is_dir():
                rmtree(path)
            else:
                try:
                    path.unlink(missing_ok=True)
                except OSError:
                    pass
            if not path.exists():
                break


def remove_by_rename(target: Path, error_message: str, trash_dir: Path | None = None) -> Path:
    """target を別名へ rename してから消す。退かした先(消し切れなければ残る)を返す。

    使用中(exe や DLL をロック中)なら rename の時点で失敗するので、中身の一部だけ消えた
    壊れたフォルダを残さずに済む。失敗は `{error_message}: {OSError}` の RuntimeError。
    残骸(.removing-*)は llama_installer.cleanup_leftovers が次回起動時に回収する。
    """
    trash = (trash_dir or target.parent) / f".removing-{uuid.uuid4().hex}"
    try:
        target.rename(trash)
    except OSError as e:
        raise RuntimeError(f"{error_message}: {e}") from e
    rmtree(trash)
    return trash


def swap_into_place(staging: Path, dest_dir: Path, busy_hint: str) -> None:
    """展開の済んだ staging を dest_dir へ置き換える。

    既存の dest_dir は先に rename で退かす。使用中なら rename の時点で失敗し、既存の
    インストールは無傷のまま残る。busy_hint は失敗の理由の推測(「ComfyUI が起動中」など)。
    消すのは新しい方を置けてから。置けなければ(展開した直後のファイルをウイルス対策が掴んでいるなど)
    退かした方を戻す。先に消すと、どちらも無くなる。
    """
    previous: Path | None = None
    if dest_dir.exists():
        previous = dest_dir.parent / f".removing-{uuid.uuid4().hex}"
        try:
            dest_dir.rename(previous)
        except OSError as e:
            raise RuntimeError(
                f"既存のインストール先を置き換えられませんでした({busy_hint}の可能性があります): {dest_dir}: {e}"
            ) from e
    try:
        staging.rename(dest_dir)
    except OSError as e:
        kept = ""
        if previous is not None:
            previous.rename(dest_dir)
            kept = "(前のインストールはそのままです)"
        raise RuntimeError(f"新しいファイルを配置できませんでした{kept}: {e}") from e
    if previous is not None:
        rmtree(previous)


async def fetch_github_releases(api: str, build: Callable[[dict[str, Any]], dict[str, Any] | None], *,
                                per_page: int, user_agent: str,
                                follow_redirects: bool = False) -> list[dict[str, Any]]:
    """GitHub のリリース一覧を取り、下書きを除いて build で変換する(None は使えるアセットが無いので外す)。"""
    headers = {"User-Agent": user_agent, "Accept": "application/vnd.github+json"}
    try:
        async with managed_process.http_client(timeout=30.0, follow_redirects=follow_redirects) as client:
            res = await client.get(api, params={"per_page": per_page}, headers=headers)
    except (httpx.HTTPError, OSError) as e:
        raise RuntimeError(f"GitHub に接続できませんでした: {str(e) or type(e).__name__}") from e
    if res.status_code == 403:
        raise RuntimeError("GitHub API のレート制限に達した可能性があります。しばらく待って再試行してください。")
    if res.status_code != 200:
        raise RuntimeError(f"リリース取得に失敗しました (HTTP {res.status_code})")
    data = res.json()
    releases = []
    for raw in data:
        if raw.get("draft"):
            continue
        rel = build(raw)
        if rel is not None:
            releases.append(rel)
    return releases
