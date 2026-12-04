"""利用者ごとの DB とアカウント管理（オーナーが画面から利用者を追加する）。"""

from __future__ import annotations

import base64
import json
import os
import tempfile

os.environ.setdefault(
    "AS_DB_PATH", os.path.join(tempfile.mkdtemp(prefix="asset-summary-test-"), "t.db")
)

from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from itsdangerous import TimestampSigner

import asset_summary.web.app as web_app
from asset_summary.core import crypto_summary_client, price_history, price_store, sample_data
from asset_summary.core.store import Store
from asset_summary.web import auth as as_auth
from asset_summary.web import userdb
from asset_summary.web.users import UserError, UserRegistry

OWNER = "owner@example.com"
FRIEND = "friend@example.com"
SECRET = "test-secret"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("AS_OWNER_EMAIL", OWNER)
    monkeypatch.delenv("AS_ALLOWED_EMAILS", raising=False)
    monkeypatch.delenv("AS_REQUIRE_LOGIN", raising=False)
    monkeypatch.delenv("AS_DEMO_EMAILS", raising=False)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("AS_SECRET_KEY", SECRET)
    monkeypatch.delenv("AS_BASE_URL", raising=False)
    monkeypatch.delenv("AS_ROOT_PATH", raising=False)
    monkeypatch.delenv("CS_BASE_URL", raising=False)
    monkeypatch.delenv("CS_USER_SUB", raising=False)
    monkeypatch.delenv("AS_MF_INBOX_DIR", raising=False)
    yield


def fake_prices(skip: tuple[str, ...] = ()):
    """サンプル作成の価格取得の代わり（通信しない）。skip に挙げた参照は取れなかったことにする。"""
    base = {"toushin": 20000, "yahoo": 1000, "coingecko": 5_000_000, "metal": 15000}

    def load(store, securities, start, end, warn):
        days = [start + timedelta(days=i) for i in range((end - start).days)]
        bdays = [d for d in days if d.weekday() < 5]
        for sec in securities:
            kind, ref = sec.price_source_type.value, sec.price_source_ref
            if kind in base and ref not in skip:
                rows = {d: Decimal(base[kind] + i) for i, d in enumerate(bdays)}
                price_store.save_daily_prices(store, kind, ref, rows, sec.currency)
        price_store.save_daily_prices(
            store, "fx", "USD", {d: Decimal("150") for d in bdays}, "JPY"
        )
        months = {date(d.year, d.month, 1) for d in days}
        price_store.save_daily_prices(
            store, "re_index", "tokyo:condo",
            {m: Decimal(100 + i) for i, m in enumerate(sorted(months))}, "JPY",
        )

    return load


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """サンプル作成と画面の価格取得を、すべて手元で済ませる。"""
    monkeypatch.setattr(sample_data, "_load_prices", fake_prices())
    monkeypatch.setattr(
        web_app, "fetch_spot",
        lambda store, secs, warn=None: {
            s.id: Decimal("1000") for s in secs
            if s.id is not None and s.price_source_status.value in ("linked", "manual")
        },
    )
    monkeypatch.setattr(
        web_app, "fetch_fx_rates", lambda store, ccys, warn=None: {c: Decimal("150") for c in ccys}
    )
    for name in ("ensure_price_history", "ensure_fx_history", "ensure_re_index_history"):
        monkeypatch.setattr(web_app, name, lambda *a, **k: None)


def _login(client: TestClient, email: str, sub: str = "100") -> None:
    """SessionMiddleware と同じ形式で署名したセッション Cookie を持たせる。"""
    payload = {"user": {"sub": sub, "email": email, "name": "", "picture": ""}}
    data = base64.b64encode(json.dumps(payload).encode())
    client.cookies.set("as_session", TimestampSigner(SECRET).sign(data).decode())


def _account_names(client: TestClient) -> set[str]:
    r = client.get("/api/accounts")
    assert r.status_code == 200, r.text
    return {a["name"] for a in r.json()["accounts"]}


@pytest.fixture
def app(tmp_path):
    application = web_app.create_app(str(tmp_path / "t.db"))
    # オーナーの DB にだけある口座（リクエスト外なので切り替えは効かない）
    application.state.store.get_or_create_account("オーナーの口座", kind="bank")
    return application


@pytest.fixture
def client(app):
    return TestClient(app)


def _add(client: TestClient, email: str = FRIEND, sample: bool = False) -> dict:
    _login(client, OWNER)
    r = client.post("/api/users", json={"email": email, "sample": sample})
    assert r.status_code == 200, r.text
    return r.json()


def _remove(client: TestClient, user_id: int) -> None:
    _login(client, OWNER)
    assert client.delete(f"/api/users/{user_id}").status_code == 200


# ---- ログインできる人 ----


def test_account_not_added_cannot_get_in(client):
    _login(client, FRIEND)
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/auth/me").json() == {"authenticated": False, "enabled": True}


def test_auth_me_tells_owner_apart(client):
    _add(client)
    _login(client, OWNER)
    assert client.get("/auth/me").json()["owner"] is True
    _login(client, FRIEND)
    me = client.get("/auth/me").json()
    assert me["authenticated"] is True and me["owner"] is False


def test_removed_account_is_locked_out_on_next_request(client):
    """ログイン済みのセッションが残っていても、削除した次のリクエストから入れない。"""
    user = _add(client)["user"]
    _login(client, FRIEND)
    assert client.get("/api/accounts").status_code == 200
    _remove(client, user["id"])
    _login(client, FRIEND)
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/auth/me").json()["authenticated"] is False


# ---- 利用者ごとの DB ----


def test_added_account_gets_its_own_empty_db(client):
    _add(client)
    _login(client, FRIEND)
    assert _account_names(client) == set()
    _login(client, OWNER)
    assert "オーナーの口座" in _account_names(client)


def test_sample_data_goes_to_that_account_only(client):
    added = _add(client, sample=True)
    assert added["sample_added"] is True
    _login(client, FRIEND)
    names = _account_names(client)
    assert sample_data.BROKER in names and "オーナーの口座" not in names
    _login(client, OWNER)
    assert sample_data.BROKER not in _account_names(client)


def test_writes_stay_in_each_accounts_db(app, client, tmp_path):
    user = _add(client)["user"]
    _login(client, FRIEND)
    assert client.put("/api/settings", json={"default_currency": "USD"}).status_code == 200
    assert app.state.store.get_settings()["default_currency"] == "JPY"
    friend_db = Store(tmp_path / "users" / f"{user['id']}.db")
    assert friend_db.get_settings()["default_currency"] == "USD"


def test_users_cannot_see_or_trigger_inbox(tmp_path, monkeypatch):
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    monkeypatch.setenv("AS_MF_INBOX_DIR", str(inbox))
    client = TestClient(web_app.create_app(str(tmp_path / "t.db")))
    _add(client)
    _login(client, FRIEND)
    st = client.get("/api/import/inbox").json()
    assert st["enabled"] is False and st["dir"] is None and st["events"] == []
    assert client.post("/api/import/inbox/scan").status_code == 409
    _login(client, OWNER)
    assert client.get("/api/import/inbox").json()["dir"] == str(inbox.resolve())


def test_crypto_summary_link_is_per_account(client, monkeypatch):
    """CS 連携の状態は利用者ごと。台帳の無い人は黙って未連携、オーナーは連携済み。"""
    monkeypatch.setenv("CS_BASE_URL", "http://cs.invalid")
    crypto_summary_client.clear_cache()

    def fake(currency, user_sub, warn=None):
        if user_sub == "owner-sub":
            return {"currency": "JPY", "total_value": "100", "assets": [
                {"asset": "BTC", "balance": "1", "price": "100", "value": "100",
                 "has_price": True}], "warnings": [], "generated_at": "x"}
        if warn:
            warn("Crypto-Summary にこの利用者の台帳がありません")
        return None

    monkeypatch.setattr(web_app, "fetch_cs_summary", fake)
    monkeypatch.setattr(web_app, "fetch_spot", lambda s, secs, warn=None: {})
    _add(client)
    _login(client, OWNER, sub="owner-sub")
    owner = client.get("/api/summary").json()
    assert owner["crypto_summary"]["linked"] is True
    _login(client, FRIEND, sub="friend-sub")
    friend = client.get("/api/summary").json()
    assert friend["crypto_summary"]["linked"] is False
    assert friend["crypto_summary"]["connected"] is False
    assert friend["warnings"] == []


# ---- アカウント管理 API ----


def test_only_the_owner_manages_accounts(client):
    _add(client)
    _login(client, FRIEND)
    assert client.get("/api/users").status_code == 403
    assert client.post("/api/users", json={"email": "x@example.com"}).status_code == 403
    assert client.delete("/api/users/1").status_code == 403


def test_list_shows_owner_and_added_accounts(client):
    _add(client)
    _login(client, OWNER)
    d = client.get("/api/users").json()
    assert d["owner"] == OWNER
    assert [(u["email"], u["active"]) for u in d["users"]] == [(FRIEND, True)]


@pytest.mark.parametrize(
    ("email", "status"),
    [(OWNER, 400), ("Owner@Example.com", 400), ("not-an-email", 400), ("", 400)],
)
def test_add_rejects_owner_and_bad_addresses(client, email, status):
    _login(client, OWNER)
    assert client.post("/api/users", json={"email": email}).status_code == status


def test_add_twice_is_a_conflict(client):
    _add(client)
    assert client.post("/api/users", json={"email": " Friend@Example.com "}).status_code == 409


def test_readd_restores_the_same_db_without_overwriting(client):
    user = _add(client, sample=True)["user"]
    _remove(client, user["id"])
    again = _add(client, sample=True)
    assert again["reactivated"] is True
    assert again["user"]["id"] == user["id"]
    assert again["sample_added"] is False  # 既にデータがあるので上書きしない
    _login(client, FRIEND)
    assert sample_data.BROKER in _account_names(client)


def test_purge_only_after_removal_and_deletes_the_db(client, tmp_path):
    user = _add(client, sample=True)["user"]
    db = tmp_path / "users" / f"{user['id']}.db"
    assert db.exists()
    _login(client, OWNER)
    assert client.post(f"/api/users/{user['id']}/purge").status_code == 409
    _remove(client, user["id"])
    assert client.post(f"/api/users/{user['id']}/purge").status_code == 200
    assert not db.exists()
    assert client.get("/api/users").json()["users"] == []


def test_add_reports_holdings_left_out_of_the_sample(client, monkeypatch):
    monkeypatch.setattr(sample_data, "_load_prices", fake_prices(skip=("bitcoin",)))
    added = _add(client, sample=True)
    assert added["sample_added"] is True
    assert added["sample_skipped"] == ["Bitcoin (BTC)"]
    assert any("Bitcoin" in w for w in added["warnings"])


def test_unknown_user_id_is_404(client):
    _login(client, OWNER)
    assert client.delete("/api/users/999").status_code == 404
    assert client.post("/api/users/999/purge").status_code == 404


# ---- 設定 ----


def test_registry_sits_next_to_the_owner_db(tmp_path):
    web_app.create_app(str(tmp_path / "t.db"))
    assert (tmp_path / "_users.db").exists()


def test_without_login_there_is_no_account_management(tmp_path, monkeypatch):
    monkeypatch.delenv("AS_OWNER_EMAIL", raising=False)
    client = TestClient(web_app.create_app(str(tmp_path / "t.db")))
    assert client.get("/api/users").status_code == 404
    assert not (tmp_path / "_users.db").exists()


def test_single_legacy_allowed_email_is_the_owner(tmp_path, monkeypatch):
    monkeypatch.delenv("AS_OWNER_EMAIL", raising=False)
    monkeypatch.setenv("AS_ALLOWED_EMAILS", f" {OWNER.upper()} ")
    assert as_auth.owner_email() == OWNER
    client = TestClient(web_app.create_app(str(tmp_path / "t.db")))
    _login(client, OWNER)
    assert client.get("/api/users").status_code == 200


def test_owner_email_wins_over_legacy_list(monkeypatch):
    monkeypatch.setenv("AS_ALLOWED_EMAILS", "a@example.com,b@example.com")
    assert as_auth.owner_email() == OWNER
    assert as_auth.is_owner(" OWNER@example.com ") is True
    assert as_auth.is_owner("a@example.com") is False


def test_several_legacy_emails_without_owner_refuse_to_start(tmp_path, monkeypatch):
    monkeypatch.delenv("AS_OWNER_EMAIL", raising=False)
    monkeypatch.setenv("AS_ALLOWED_EMAILS", "a@example.com,b@example.com")
    with pytest.raises(RuntimeError):
        web_app.create_app(str(tmp_path / "t.db"))


def test_require_login_without_owner_refuses_to_start(tmp_path, monkeypatch):
    monkeypatch.delenv("AS_OWNER_EMAIL", raising=False)
    monkeypatch.setenv("AS_REQUIRE_LOGIN", "1")
    with pytest.raises(RuntimeError):
        web_app.create_app(str(tmp_path / "t.db"))


# ---- 台帳（単体） ----


def test_registry_touch_login_and_remove(tmp_path):
    reg = UserRegistry(tmp_path)
    user, reactivated = reg.add("Friend@Example.com", OWNER)
    assert user["email"] == FRIEND and reactivated is False
    reg.touch_login(FRIEND)
    assert reg.get(user["id"])["last_login_at"] is not None
    reg.remove(user["id"])
    assert reg.active_by_email(FRIEND) is None
    with pytest.raises(UserError):
        reg.add("", OWNER)


def test_registry_is_not_wal(tmp_path):
    """ゲートが毎リクエスト読むので、付随ファイルを作らないジャーナルにしておく。"""
    reg = UserRegistry(tmp_path)
    reg.add(FRIEND, OWNER)
    reg.active_by_email(FRIEND)
    assert not (tmp_path / "_users.db-wal").exists()


# ---- サンプルの作成 ----


def test_seed_only_when_empty(tmp_path):
    store = Store(tmp_path / "d.db")
    assert sample_data.seed_if_empty(store, today=date(2026, 6, 15)) == (True, [])
    count = len(store.all_snapshots())
    assert count > 0
    assert sample_data.seed_if_empty(store) == (False, [])
    assert len(store.all_snapshots()) == count


def test_seed_ends_on_given_day(tmp_path):
    store = Store(tmp_path / "d.db")
    sample_data.seed(store, today=date(2026, 6, 15))
    assert store.latest_snapshot_date() == date(2026, 6, 15)


def test_seed_links_real_price_sources(tmp_path):
    """銘柄は価格ソースに結んで入れる（以後もアプリがふだんどおり価格を取る）。"""
    store = Store(tmp_path / "d.db")
    sample_data.seed(store, today=date(2026, 6, 15))
    by_name = {s.name: s for s in store.list_securities()}
    fund = by_name["eMAXIS Slim 全世界株式（オール・カントリー）"]
    assert (fund.price_source_type.value, fund.price_source_status.value) == ("toushin", "linked")
    assert by_name["トヨタ自動車"].price_source_ref == "7203.T"
    assert by_name["Apple"].currency == "USD"
    assert by_name["Bitcoin (BTC)"].price_source_ref == "bitcoin"
    estate = by_name["区分マンション（東京都）"]
    assert estate.price_source_ref == "re_index:tokyo:condo"
    classes = {s.asset_class.value for s in by_name.values()}
    assert {"fund_jp", "bond", "stock_jp", "stock_foreign", "crypto", "metal",
            "real_estate", "pension", "cash", "point"} <= classes


def test_seed_buys_at_the_real_prices(tmp_path):
    """積立は各月の基準価額で口数が決まり、株はその日の株価が取得単価になる。"""
    store = Store(tmp_path / "d.db")
    sample_data.seed(store, today=date(2026, 6, 15))
    secs = {s.id: s for s in store.list_securities()}
    lots = {}
    for snap in store.all_snapshots():
        lots.setdefault(secs[snap.security_id].name, []).append(snap)
    fund_lots = sorted(lots["eMAXIS Slim 全世界株式（オール・カントリー）"], key=lambda x: x.as_of_date)
    assert fund_lots[0].quantity < fund_lots[-1].quantity  # 積み立てで増える
    first = fund_lots[0]
    assert first.quantity == (Decimal(1_800_000) * 10000 / first.reported_price).quantize(
        Decimal("1"), rounding="ROUND_DOWN"
    )
    toyota = lots["トヨタ自動車"][0]
    assert toyota.avg_cost == toyota.reported_price  # 1 年前の株価で買った


def test_seed_leaves_out_holdings_without_prices(tmp_path):
    store = Store(tmp_path / "d.db")
    warns: list[str] = []
    skipped = sample_data.seed(
        store, today=date(2026, 6, 15), warn=warns.append,
        load_prices=fake_prices(skip=("AAPL",)),
    )
    assert skipped == ["Apple"]
    assert "Apple" not in {s.name for s in store.list_securities()}
    assert any("Apple" in w for w in warns)


def test_sample_screens_are_filled(client):
    """サンプルの利用者の画面がすべて埋まり、「価格未取得」の警告も出ない。"""
    _add(client, sample=True)
    _login(client, FRIEND)
    s = client.get("/api/summary").json()
    assert Decimal(s["total_value"]) > 0
    assert s["warnings"] == [] and s["unpriced"] == []
    assert s["total_day_change"] is not None
    classes = {h["asset_class"] for h in s["holdings"]}
    assert {"cash", "stock_jp", "stock_foreign", "fund_jp", "bond", "crypto",
            "metal", "real_estate", "pension", "point"} <= classes
    h = client.get("/api/portfolio-history?range=1y").json()
    assert len(h["points"]) > 300
    assert h["warnings"] == []


# ---- 別スレッドへの引き継ぎ ----


def _db_file(store: Store) -> str:
    with store.connect() as conn:
        return Path(conn.execute("PRAGMA database_list").fetchone()["file"]).name


def test_parallel_workers_inherit_the_users_store(tmp_path):
    """銘柄間の並列取得のワーカーも、利用者のリクエストならその人の DB を使う。"""
    scoped = userdb.ScopedStore(tmp_path / "main.db")
    other = Store(tmp_path / "other.db")
    seen: list[str] = []
    tasks = [lambda: seen.append(_db_file(scoped)) for _ in range(4)]
    with userdb.use_store(other):
        price_history._run_parallel(tasks, lambda _m: None)
    assert seen == ["other.db"] * 4
    # 文脈の外ではオーナーの DB
    assert _db_file(scoped) == "main.db"


def test_spot_workers_inherit_the_users_store(tmp_path, monkeypatch):
    """現在値の並列取得（ネットワーク系）も同じ。"""
    from asset_summary.core import prices
    from asset_summary.core.models import (
        AssetClass,
        PriceSourceStatus,
        PriceSourceType,
        Security,
    )

    scoped = userdb.ScopedStore(tmp_path / "main.db")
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
    with userdb.use_store(other):
        got = prices.fetch_spot(scoped, secs)
    assert len(got) == 3
    assert seen == ["other.db"] * 3


def test_plain_thread_pool_does_not_inherit(tmp_path):
    """前提の確認: 素の ThreadPoolExecutor は contextvars を引き継がない。"""
    scoped = userdb.ScopedStore(tmp_path / "main.db")
    other = Store(tmp_path / "other.db")
    with userdb.use_store(other), ThreadPoolExecutor(max_workers=1) as pool:
        assert pool.submit(_db_file, scoped).result() == "main.db"
