"""Irodori-TTS-Server を、Hugging Face のモデルの版を固定して起こす起動口。

設計: docs/design/voice.md §2.3。エンジン定義の launch から、Irodori-TTS-Server の Python 環境で実行する
(アプリの .venv では動かさない)。蒸留版の起動口(irodori_pdd.py)も、最初にこれを import する。

サーバーは起動のたびにモデル(IRODORI_HF_CHECKPOINT)・コーデック・透かしを、版を指定せずに(main を)取りに行く。
シンボリックリンクを作れない Windows では HF のキャッシュが版ごとにファイルを丸ごと持つので、上流が README を
直しただけでも main が進むと、中身の同じ数 GB を取り直そうとし、取れなければ起動しない(2026-12-22)。そこで huggingface_hub の
snapshot_download / hf_hub_download を包み、STORY_GRAPH_HF_PINS に書いたリポジトリだけ、
版の指定が無いときに固定の版を渡す。サーバーのフォルダには手を入れない。
版はアプリが決める(エンジン定義の models と設定。backend/tts_models.py)。

STORY_GRAPH_HF_PINS の書式: "owner/repo@<コミット>;owner/repo@<コミット>"。空なら何もしない。
"""

from __future__ import annotations

import functools
import os

import huggingface_hub


def parse_pins(raw: str) -> dict[str, str]:
    pins: dict[str, str] = {}
    for item in raw.split(";"):
        item = item.strip()
        if not item:
            continue
        repo, sep, revision = item.rpartition("@")
        if not sep or not repo.strip() or not revision.strip():
            raise SystemExit(f"STORY_GRAPH_HF_PINS の書式は owner/repo@コミット です: {item}")
        pins[repo.strip()] = revision.strip()
    return pins


PINS = parse_pins(os.environ.get("STORY_GRAPH_HF_PINS") or "")


def _pinned(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        repo_id = kwargs.get("repo_id", args[0] if args else None)
        if kwargs.get("revision") is None and repo_id in PINS:
            kwargs["revision"] = PINS[repo_id]
        return fn(*args, **kwargs)

    return wrapper


# irodori_tts は `from huggingface_hub import ...` で名前を取るので、irodori_tts を読み込む前に差し替える
if PINS:
    huggingface_hub.snapshot_download = _pinned(huggingface_hub.snapshot_download)
    huggingface_hub.hf_hub_download = _pinned(huggingface_hub.hf_hub_download)

if __name__ == "__main__":
    from irodori_openai_tts.__main__ import main

    main()
