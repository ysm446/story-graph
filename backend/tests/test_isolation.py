"""テストの隔離(conftest.py)。外れると、テストがユーザーのライブラリを開く。"""
from pathlib import Path

import db


def test_app_and_default_library_stay_under_data_test():
    import app as api

    allowed = db.REPO_ROOT / "data" / "test"
    opened = [row["file"] for row in api.store.conn.execute("PRAGMA database_list") if row["file"]]
    for path in [api.store.root, db.DEFAULT_DB_PATH, *opened]:
        assert Path(path).resolve().is_relative_to(allowed.resolve()), path
