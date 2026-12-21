"""Hugging Face のモデルの 1 つの版を、HF のキャッシュに取得する(tts_models.update が別プロセスで起こす)。

別プロセスにするのは、取得が止まったときに中止できるようにするため(スレッドの中の取得は止められない)。

使い方: python hf_fetch.py <owner/repo> <コミット> <hub のキャッシュのフォルダ> <使うファイルのパターンの JSON>
"""

from __future__ import annotations

import json
import sys


def main() -> int:
    repo, revision, cache_dir, patterns = sys.argv[1], sys.argv[2], sys.argv[3], json.loads(sys.argv[4])
    from huggingface_hub import snapshot_download

    allow = None if patterns == ["*"] else patterns
    path = snapshot_download(repo_id=repo, revision=revision, cache_dir=cache_dir, allow_patterns=allow)
    print(path, flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
