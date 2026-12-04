"""デモ用アカウント（AS_DEMO_EMAILS）: ログインした人ごとに見える DB が分かれること。"""

from __future__ import annotations

import base64
import json
import os
import tempfile

os.environ.setdefault(
    "AS_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="asset-summary-test-"), "t.db")
)

from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

import asset_summary.web.app as web_app
from asset_summary.core import demo_data, price_history
from asset_summary.core.store import Store
from asset_summary.web import auth as as_auth
from asset_summary.web import demo

OWNER = "owner@example.com"
DEMO = "demo@example.com"
SECRET = "test-secret"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("AS_ALLOWED_EMAILS", OWNER)
    monkeypatch.setenv("AS_DEMO_EMAILS", DEMO)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("AS_SECRET_KEY", SECRET)
    monkeypatch.delenv("AS_DEMO_DB_PATH", raising=False)
    monkeypatch.delenv("AS_BASE_URL", raising=False)
    monkeypatch.delenv("AS_ROOT_PATH", raising=False)
    monkeypatch.delenv("CS_BASE_URL", raising=False)
    monkeypatch.delenv("AS_MF_INBOX_DIR", raising=False)
    yield


def _login(client: TestClient, email: str, sub: str = "100") -> None:
    """SessionMiddleware と同じ形式で署名したセッション Cookie を持たせる。"""
    payload = {"user": {"sub": sub, "email": email, "name": "", "picture": ""}}
    data = base64.b64encode(json.dumps(payload).encode())
    client.cookies.set("as_session", TimestampSigner(SECRET).sign(data).decode())


def _account_names(client: TestClient) -> set[str]:
    r = client.get("/api/accounts")
    assert r.status_code == 200
    return {a["name"] for a in r.json()["accounts"]}


@pytest.fixture
def app_and_client(tmp_path):
    app = web_app.create_app(str(tmp_path / "t.db"))
    # 本物の DB にだけある口座（リクエスト外なので切替は効かない）
    app.state.store.get_or_create_account("本物の口座", kind="bank")
    return app, TestClient(app)


# ---- 見える DB の振り分け ----


def test_demo_user_sees_sample_db_only(app_and_client):
    _app, client = app_and_client
    _login(client, DEMO)
    names = _account_names(client)
    assert demo_data.BROKER in names and demo_data.BANK in names
    assert "本物の口座" not in names


def test_owner_still_sees_real_db(app_and_client):
    _app, client = app_and_client
    _login(client, OWNER)
    names = _account_names(client)
    assert "本物の口座" in names
    assert demo_data.BROKER not in names


def test_email_in_both_lists_is_treated_as_demo(app_and_client, monkeypatch):
    """両方に書いてしまっても、本物を見せる側には倒さない。"""
    monkeypatch.setenv("AS_ALLOWED_EMAILS", f"{OWNER},{DEMO}")
    _app, client = app_and_client
    _login(client, DEMO)
    assert "本物の口座" not in _account_names(client)


def test_demo_writes_stay_in_demo_db(app_and_client, tmp_path):
    app, client = app_and_client
    _login(client, DEMO)
    r = client.put("/api/settings", json={"default_currency": "USD"})
    assert r.status_code == 200
    assert app.state.store.get_settings()["default_currency"] == "JPY"
    demo_store = Store(tmp_path / demo.DEMO_DB_FILENAME)
    assert demo_store.get_settings()["default_currency"] == "USD"


def test_demo_summary_and_history_are_filled(app_and_client):
    _app, client = app_and_client
    _login(client, DEMO)
    s = client.get("/api/summary").json()
    assert float(s["total_value"]) > 0
    assert s["warnings"] == []
    # 架空銘柄も手動評価の日次価格で値が付き、「価格未取得」の警告が出ない
    assert s["unpriced"] == []
    assert s["total_day_change"] is not None
    classes = {c["asset_class"] for c in s["holdings"]}
    assert {"cash", "stock_jp", "fund_jp", "pension", "point"} <= classes
    h = client.get("/api/portfolio-history?range=1y").json()
    assert len(h["points"]) > 300
    assert h["warnings"] == []


def test_demo_cannot_see_or_trigger_inbox(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setenv("AS_MF_INBOX_DIR", str(inbox))
    client = TestClient(web_app.create_app(str(tmp_path / "t.db")))
    _login(client, DEMO)
    st = client.get("/api/import/inbox").json()
    assert st["enabled"] is False and st["dir"] is None and st["events"] == []
    assert client.post("/api/import/inbox/scan").status_code == 409
    _login(client, OWNER)
    assert client.get("/api/import/inbox").json()["dir"] == str(inbox.resolve())


def test_demo_without_demo_db_is_refused(tmp_path, monkeypatch):
    """起動時にデモ設定が無かったのに後からデモの人が来ても、本物は見せない。"""
    monkeypatch.delenv("AS_DEMO_EMAILS", raising=False)
    client = TestClient(web_app.create_app(str(tmp_path / "t.db")))
    monkeypatch.setenv("AS_DEMO_EMAILS", DEMO)
    _login(client, DEMO)
    assert client.get("/api/accounts").status_code == 403


def test_no_demo_env_creates_no_demo_db(tmp_path, monkeypatch):
    monkeypatch.delenv("AS_DEMO_EMAILS", raising=False)
    web_app.create_app(str(tmp_path / "t.db"))
    assert not (tmp_path / demo.DEMO_DB_FILENAME).exists()


def test_demo_db_path_env(tmp_path, monkeypatch):
    target = tmp_path / "elsewhere" / "sample.db"
    monkeypatch.setenv("AS_DEMO_DB_PATH", str(target))
    web_app.create_app(str(tmp_path / "t.db"))
    assert target.exists()
    assert not (tmp_path / demo.DEMO_DB_FILENAME).exists()


# ---- ログイン許可 ----


def test_demo_email_may_log_in(monkeypatch):
    assert as_auth.email_allowed(DEMO) is True
    assert as_auth.email_allowed(" Demo@Example.com ") is True
    assert as_auth.email_allowed("evil@example.com") is False


def test_demo_emails_alone_enable_the_gate(tmp_path, monkeypatch):
    monkeypatch.delenv("AS_ALLOWED_EMAILS", raising=False)
    assert as_auth.auth_enabled() is True
    client = TestClient(web_app.create_app(str(tmp_path / "t.db")))
    assert client.get("/api/summary").status_code == 401


# ---- サンプルの作成 ----


def test_seed_only_when_empty(tmp_path):
    store = Store(tmp_path / "d.db")
    assert demo_data.seed_if_empty(store, today=date(2026, 6, 15)) is True
    count = len(store.all_snapshots())
    assert count > 0
    assert demo_data.seed_if_empty(store) is False
    assert len(store.all_snapshots()) == count


def test_seed_ends_on_given_day(tmp_path):
    store = Store(tmp_path / "d.db")
    demo_data.seed(store, today=date(2026, 6, 15))
    assert store.latest_snapshot_date() == date(2026, 6, 15)


# ---- 別スレッドへの引き継ぎ ----


def _db_file(store: Store) -> str:
    with store.connect() as conn:
        return Path(conn.execute("PRAGMA database_list").fetchone()["file"]).name


def test_parallel_workers_inherit_demo_store(tmp_path):
    """銘柄間の並列取得のワーカーも、デモの人のリクエストなら デモ用 DB を使う。"""
    scoped = demo.ScopedStore(tmp_path / "main.db")
    other = Store(tmp_path / "other.db")
    seen: list[str] = []
    tasks = [lambda: seen.append(_db_file(scoped)) for _ in range(4)]
    with demo.use_store(other):
        price_history._run_parallel(tasks, lambda _m: None)
    assert seen == ["other.db"] * 4
    # 文脈の外では本物の DB
    assert _db_file(scoped) == "main.db"


def test_spot_workers_inherit_demo_store(tmp_path, monkeypatch):
    """現在値の並列取得（ネットワーク系）も同じ。"""
    from decimal import Decimal

    from asset_summary.core import prices
    from asset_summary.core.models import (
        AssetClass,
        PriceSourceStatus,
        PriceSourceType,
        Security,
    )

    scoped = demo.ScopedStore(tmp_path / "main.db")
    other = Store(tmp_path / "other.db")
    seen: list[str] = []

    def fake_spot(store, stype, ref, w):
        seen.append(_db_file(store))
        return Decimal("1"), "JPY"

    monkeypatch.setattr(prices, "_spot_for", fake_spot)
    secs = [
        Security(
            id=i, name=f"S{i}", name_key=f"s{i}", asset_class=AssetClass.STOCK_JP,
            price_source_type=PriceSourceType.YAHOO, price_source_ref=f"X{i}",
            price_source_status=PriceSourceStatus.LINKED,
        )
        for i in (1, 2, 3)
    ]
    with demo.use_store(other):
        got = prices.fetch_spot(scoped, secs)
    assert len(got) == 3
    assert seen == ["other.db"] * 3


def test_plain_thread_pool_does_not_inherit(tmp_path):
    """前提の確認: 素の ThreadPoolExecutor は contextvars を引き継がない。"""
    scoped = demo.ScopedStore(tmp_path / "main.db")
    other = Store(tmp_path / "other.db")
    with demo.use_store(other), ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(_db_file, scoped).result() == "main.db"
