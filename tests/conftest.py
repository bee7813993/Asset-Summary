from __future__ import annotations

import os
import tempfile
from pathlib import Path

# asset_summary.web.app は import した時点で AS_DB_PATH（既定 data/assets.db）の DB を
# 開いて app を作る。テストファイルを 1 つだけ動かしたときに本物の DB を開かないよう、
# どのテストモジュールよりも先に（conftest は最初に読まれる）一時ファイルへ向ける。
# シェルに AS_DB_PATH が残っていても上書きする。Docker のバインドマウント越しに
# 本物の DB をホストから開くと、動いているコンテナが DB を開けなくなることがある。
os.environ["AS_DB_PATH"] = os.path.join(
    tempfile.mkdtemp(prefix="asset-summary-test-"), "t.db"
)

import pytest  # noqa: E402

from asset_summary.core.store import Store  # noqa: E402


@pytest.fixture()
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "test.db")
