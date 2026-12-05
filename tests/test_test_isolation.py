"""テストが本物の DB を開かないことの確認（tests/conftest.py の前提）。"""

from __future__ import annotations

from pathlib import Path


def test_app_module_is_built_on_a_temporary_db():
    import asset_summary.web.app as web_app

    db = Path(web_app.app.state.db_path).resolve()
    assert db != (Path("data") / "assets.db").resolve()
    assert "asset-summary-test-" in str(db)
