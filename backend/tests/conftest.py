"""テストがユーザーのライブラリ(既定の data/ 直下や、アプリで開いているもの)を開かないようにする。

app.py は import した時点でライブラリを開く。環境変数が無ければ既定の data/story-graph.db を開くので、
どのテストよりも先に読まれるここで、行き先を data/test/ の下の使い捨てのフォルダに変えておく。
"""
import os
import re
import shutil
import time
from pathlib import Path

import db

_TEST_ROOT = db.REPO_ROOT / "data" / "test"
_NAME = re.compile(r"^pytest-(\d+)$")


def _remove_old(keep_sec: float = 600) -> None:
    """前回までのフォルダを片付ける(scripts/check-workspace-ui.cjs と同じ約束)。

    終了時に消さないのは、app が DB を開いたままなので Windows では消せないため。
    10 分より古いものだけを消すので、並行して走っている別のテストのフォルダには触らない。"""
    if not _TEST_ROOT.is_dir():
        return
    for path in _TEST_ROOT.iterdir():
        match = _NAME.match(path.name)
        if match and time.time() - int(match[1]) / 1000 > keep_sec:
            shutil.rmtree(path, ignore_errors=True)


_remove_old()
# フォルダは、DB を開くときに db.connect が作る(app を使わないテストだけなら何も残らない)
LIBRARY = _TEST_ROOT / f"pytest-{int(time.time() * 1000)}"

# 起動元のシェルに実際のライブラリや環境設定が入っていても使わない
os.environ["STORY_GRAPH_LIBRARY"] = str(LIBRARY)
os.environ.pop("STORY_GRAPH_DB", None)
os.environ.pop("STORY_GRAPH_APP_DATA", None)
# 環境変数を外すテストがあっても、既定の置き場(DB と assets・snapshots のルート)が data/ に戻らないようにする
db.DEFAULT_DB_PATH = LIBRARY / "story-graph.db"
