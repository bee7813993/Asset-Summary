"""AI エージェント向け MCP（/mcp）と接続トークンのテスト。

- トークンの発行・一覧・失効（平文は発行時だけ・ファイルにはハッシュだけ）
- /mcp はトークン必須（無い・違う・失効済みは 401）
- ツールが他のクライアントでも壊れない形になっている（名前・スキーマ・注釈）
- ツールの値が画面の API と同じ
- ログインありでは発行した人の DB だけを読み、削除した人のトークンは通らない
- Crypto-Summary へは、トークンを発行した人として名乗る
"""

from __future__ import annotations

import base64
import json
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

pytest.importorskip("mcp")
from fastapi.testclient import TestClient  # noqa: E402
from itsdangerous import TimestampSigner  # noqa: E402

import asset_summary.web.app as web_app  # noqa: E402
from asset_summary.core.models import AssetClass, HoldingSnapshot, Security  # noqa: E402
from asset_summary.web.mcp_tokens import McpTokenError, McpTokenStore  # noqa: E402

D = Decimal
ACCEPT = "application/json, text/event-stream"
OWNER = "owner@example.com"
FRIEND = "friend@example.com"
SECRET = "test-secret"


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """価格は手元で決める。ログインと CS 連携は既定で切っておく。"""
    for name in ("AS_OWNER_EMAIL", "AS_ALLOWED_EMAILS", "AS_REQUIRE_LOGIN", "CS_BASE_URL",
                 "CS_USER_SUB", "AS_BASE_URL", "AS_ROOT_PATH", "AS_MF_INBOX_DIR"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(
        web_app, "fetch_spot",
        lambda store, secs, warn=None: {s.id: D("1200") for s in secs if s.id is not None},
    )
    monkeypatch.setattr(
        web_app, "fetch_fx_rates", lambda store, ccys, warn=None: {c: D("150") for c in ccys}
    )
    for name in ("ensure_price_history", "ensure_fx_history", "ensure_re_index_history"):
        monkeypatch.setattr(web_app, name, lambda *a, **k: None)


def _seed(store, account: str = "テスト証券", name: str = "テスト工業") -> int:
    acct = store.get_or_create_account(account, kind="broker")
    sec_id = store.create_security(
        Security(name=name, name_key=name, code="9999", asset_class=AssetClass.STOCK_JP)
    )
    store.upsert_snapshot(
        HoldingSnapshot(
            account_id=acct.id, security_id=sec_id, as_of_date=date(2026, 8, 1),
            quantity=D("100"), avg_cost=D("1000"),
        )
    )
    return sec_id


@pytest.fixture
def app(tmp_path: Path):
    application = web_app.create_app(str(tmp_path / "t.db"))
    _seed(application.state.store)
    return application


def _issue(client: TestClient, label: str = "Codex CLI") -> str:
    r = client.post("/api/mcp/tokens", json={"label": label})
    assert r.status_code == 200, r.text
    return r.json()["token"]


def _rpc(client: TestClient, token: str | None, method: str, params: dict | None = None):
    headers = {"Accept": ACCEPT}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
        headers=headers,
    )


def _call(client: TestClient, token: str, name: str, args: dict | None = None) -> dict:
    r = _rpc(client, token, "tools/call", {"name": name, "arguments": args or {}})
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert len(result["content"]) == 1 and result["content"][0]["type"] == "text"
    return result


def _call_json(client: TestClient, token: str, name: str, args: dict | None = None) -> dict:
    result = _call(client, token, name, args)
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def _without_time(d: dict) -> dict:
    return {k: v for k, v in d.items() if k != "generated_at"}


# ---- 接続トークン ----


def test_issue_list_revoke(app, tmp_path):
    with TestClient(app) as c:
        r = c.post("/api/mcp/tokens", json={"label": "Gemini CLI"})
        assert r.status_code == 200
        token, record = r.json()["token"], r.json()["record"]
        assert token.startswith("asmcp_") and len(token) > 40
        assert record["label"] == "Gemini CLI" and record["hint"] == token[-4:]
        assert set(record) == {"id", "label", "hint", "created_at", "last_used_at"}

        listed = c.get("/api/mcp/tokens").json()
        assert listed["available"] is True
        assert [t["id"] for t in listed["tokens"]] == [record["id"]]
        assert "token" not in listed["tokens"][0]

        # 保存するのはハッシュだけ（平文はどこにも残らない）
        saved = (tmp_path / "t.mcp_tokens.json").read_text(encoding="utf-8")
        assert token not in saved and record["id"] in saved

        assert _rpc(c, token, "tools/list").status_code == 200
        assert c.delete(f"/api/mcp/tokens/{record['id']}").status_code == 200
        assert c.get("/api/mcp/tokens").json()["tokens"] == []
        assert _rpc(c, token, "tools/list").status_code == 401
        assert c.delete(f"/api/mcp/tokens/{record['id']}").status_code == 404


def test_label_is_required(app):
    with TestClient(app) as c:
        r = c.post("/api/mcp/tokens", json={"label": "  "})
        assert r.status_code == 400
        assert c.get("/api/mcp/tokens").json()["tokens"] == []


def test_token_store_limits_and_last_used(tmp_path):
    store = McpTokenStore(tmp_path / "tokens.json")
    with pytest.raises(McpTokenError):
        store.issue("local", "x" * 61)
    token, record = store.issue("local", "agent", cs_sub="sub-1")
    info = store.lookup(token)
    assert info == {"owner": "local", "cs_sub": "sub-1", "id": record["id"], "label": "agent"}
    assert store.list("local")[0]["last_used_at"] is not None
    assert store.lookup(token + "x") is None
    assert store.lookup("csmcp_" + token[6:]) is None  # 別アプリの接頭辞は通さない
    # 別の持ち主のトークンは一覧にも出ず、失効もできない
    assert store.list("someone@example.com") == []
    assert store.revoke("someone@example.com", record["id"]) is False


@pytest.mark.parametrize("auth", [None, "Bearer ", "Bearer asmcp_wrong", "Basic abc"])
def test_mcp_requires_a_valid_token(app, auth):
    with TestClient(app) as c:
        _issue(c)
        headers = {"Accept": ACCEPT}
        if auth is not None:
            headers["Authorization"] = auth
        r = c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
                   headers=headers)
        assert r.status_code == 401
        assert r.headers["www-authenticate"].startswith("Bearer")


def test_tokens_live_next_to_the_db_not_shared_with_a_second_db(tmp_path):
    """同じフォルダの検証用 DB で動かしても、本番のトークンは通らない。"""
    prod = web_app.create_app(str(tmp_path / "assets.db"))
    with TestClient(prod) as c:
        token = _issue(c)
    verify = web_app.create_app(str(tmp_path / "verify.db"))
    with TestClient(verify) as c:
        assert _rpc(c, token, "tools/list").status_code == 401


# ---- ツールの形 ----


def test_tools_are_portable_and_read_only(app):
    with TestClient(app) as c:
        token = _issue(c)
        tools = _rpc(c, token, "tools/list").json()["result"]["tools"]
    names = [t["name"] for t in tools]
    assert "get_summary" in names and len(names) == len(set(names))
    for t in tools:
        assert len(t["name"]) <= 40 and all(ch.islower() or ch.isdigit() or ch == "_"
                                            for ch in t["name"]), t["name"]
        assert t["annotations"]["readOnlyHint"] is True, t["name"]
        assert t["annotations"]["destructiveHint"] is False, t["name"]
        assert t.get("description"), t["name"]
        schema = json.dumps(t["inputSchema"])
        # $ref・null を許す型は、一部のクライアントが扱えない
        assert "$ref" not in schema and '"null"' not in schema, t["name"]


def test_initialize_and_instructions(app):
    with TestClient(app) as c:
        token = _issue(c)
        r = _rpc(c, token, "initialize", {
            "protocolVersion": "2025-11-25",
            "capabilities": {},
            "clientInfo": {"name": "pytest", "version": "0"},
        })
    assert r.status_code == 200, r.text
    result = r.json()["result"]
    assert result["serverInfo"]["name"] == "assetsummary"
    assert result["instructions"].startswith("Read-only access")
    assert "get_summary" in result["instructions"][:512]


# ---- 値は画面の API と同じ ----


def test_summary_matches_the_web_api(app):
    with TestClient(app) as c:
        token = _issue(c)
        web = c.get("/api/summary").json()
        mcp = _call_json(c, token, "get_summary")
    assert mcp["total_value"] == "120000" == web["total_value"]
    assert "holdings" not in mcp  # 銘柄×口座の行は省く（holdings_by_security と重複）
    web.pop("holdings")
    assert _without_time(mcp) == _without_time(web)


def test_accounts_and_account_holdings(app):
    with TestClient(app) as c:
        token = _issue(c)
        accounts = _call_json(c, token, "list_accounts", {"currency": "USD"})
        assert accounts["currency"] == "USD"
        assert _without_time(accounts) == _without_time(c.get("/api/accounts?currency=USD").json())
        held = _call_json(c, token, "get_account_holdings", {"account": "テスト証券"})
        assert held["account"] == "テスト証券"
        assert [h["name"] for h in held["holdings"]] == ["テスト工業"]

        missing = _call(c, token, "get_account_holdings", {"account": "架空ネット銀行"})
        assert missing["isError"] is True
        assert "テスト証券" in missing["content"][0]["text"]  # 候補を添える


def test_account_name_is_matched_case_insensitively(app):
    app.state.store.get_or_create_account("Test Bank", kind="bank")
    with TestClient(app) as c:
        token = _issue(c)
        held = _call_json(c, token, "get_account_holdings", {"account": "test bank"})
        assert held["account"] == "Test Bank"


def test_security_detail_transactions_and_history(app):
    sec_id = app.state.store.list_securities()[0].id
    with TestClient(app) as c:
        token = _issue(c)
        found = _call_json(c, token, "search_securities", {"query": "テスト"})
        assert [s["id"] for s in found["securities"]] == [sec_id]

        detail = _call_json(c, token, "get_security", {"security_id": str(sec_id)})
        assert _without_time(detail) == _without_time(c.get(f"/api/security/{sec_id}").json())

        txs = _call_json(c, token, "list_security_transactions", {"security_id": sec_id})
        assert _without_time(txs) == _without_time(c.get(
            f"/api/securities/{sec_id}/transactions?limit=100&offset=0&order=desc"
        ).json())

        history = _call_json(c, token, "get_portfolio_history",
                             {"range": "30d", "scope": "account:テスト証券"})
        web = c.get("/api/portfolio-history?range=30d&scope=account:テスト証券").json()
        assert _without_time(history) == _without_time(web)

        bad = _call(c, token, "get_security", {"security_id": "abc"})
        assert bad["isError"] is True
        gone = _call(c, token, "get_security", {"security_id": "99999"})
        assert gone["isError"] is True and "見つかりません" in gone["content"][0]["text"]


def test_tags_and_portfolios_by_name(app):
    store = app.state.store
    sec_id = store.list_securities()[0].id
    tag_id = store.create_tag("国内", None)
    store.set_security_tags(sec_id, {tag_id: D("100")})
    with TestClient(app) as c:
        token = _issue(c)
        breakdown = _call_json(c, token, "get_tag_breakdown")
        assert _without_time(breakdown) == _without_time(c.get("/api/tag-summary").json())
        by_name = _call_json(c, token, "get_tag_holdings", {"tag": "国内"})
        by_id = _call_json(c, token, "get_tag_holdings", {"tag": str(tag_id)})
        assert _without_time(by_name) == _without_time(by_id)
        assert _call_json(c, token, "list_portfolios")["portfolios"] == []
        assert _call(c, token, "get_portfolio", {"portfolio": "無い"})["isError"] is True


# ---- ログインあり（利用者ごとの DB） ----


@pytest.fixture
def auth_env(monkeypatch):
    monkeypatch.setenv("AS_OWNER_EMAIL", OWNER)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("AS_SECRET_KEY", SECRET)


def _login(client: TestClient, email: str, sub: str = "100") -> None:
    """SessionMiddleware と同じ形式で署名したセッション Cookie を持たせる。"""
    payload = {"user": {"sub": sub, "email": email, "name": "", "picture": ""}}
    data = base64.b64encode(json.dumps(payload).encode())
    client.cookies.set("as_session", TimestampSigner(SECRET).sign(data).decode())


def test_each_user_reads_only_their_own_db(app, auth_env, tmp_path):
    multi = web_app.create_app(str(tmp_path / "multi.db"))
    _seed(multi.state.store, account="オーナーの口座")
    with TestClient(multi) as c:
        assert c.get("/api/mcp/tokens").status_code == 401  # 発行にはログインが要る
        _login(c, OWNER)
        user = c.post("/api/users", json={"email": FRIEND}).json()["user"]
        owner_token = _issue(c, "owner agent")

        _login(c, FRIEND, sub="200")
        assert c.get("/api/mcp/tokens").json()["tokens"] == []  # 人のトークンは見えない
        friend_token = _issue(c, "friend agent")

        c.cookies.clear()  # /mcp はログインの代わりにトークンで通る
        owner_view = _call_json(c, owner_token, "list_accounts")
        friend_view = _call_json(c, friend_token, "list_accounts")
        assert [a["name"] for a in owner_view["accounts"]] == ["オーナーの口座"]
        assert friend_view["accounts"] == []

        # アカウント管理で削除した人のトークンは、その時点で通らなくなる
        _login(c, OWNER)
        assert c.delete(f"/api/users/{user['id']}").status_code == 200
        c.cookies.clear()
        assert _rpc(c, friend_token, "tools/list").status_code == 401
        assert _rpc(c, owner_token, "tools/list").status_code == 200


def test_token_from_no_login_setup_stops_working_once_login_is_on(tmp_path, monkeypatch):
    """ログインなしで発行したトークン（持ち主 "local"）で、ログインありの DB は読ませない。"""
    db = str(tmp_path / "t.db")
    with TestClient(web_app.create_app(db)) as c:
        token = _issue(c)
        assert _rpc(c, token, "tools/list").status_code == 200
    monkeypatch.setenv("AS_OWNER_EMAIL", OWNER)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "cid")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "csec")
    monkeypatch.setenv("AS_SECRET_KEY", SECRET)
    with TestClient(web_app.create_app(db)) as c:
        assert _rpc(c, token, "tools/list").status_code == 401


def test_crypto_summary_is_asked_as_the_token_owner(app, auth_env, tmp_path, monkeypatch):
    """/mcp にはセッションが無いので、発行時に覚えた Google の sub で CS に名乗る。"""
    seen: list[str | None] = []
    original = web_app._apply_cs_merge

    def spy(store, res, settings, currency, user_sub, warnings):
        seen.append(user_sub)
        return original(store, res, settings, currency, user_sub, warnings)

    monkeypatch.setattr(web_app, "_apply_cs_merge", spy)
    multi = web_app.create_app(str(tmp_path / "multi.db"))
    with TestClient(multi) as c:
        _login(c, OWNER, sub="google-sub-owner")
        token = _issue(c)
        c.cookies.clear()
        _call_json(c, token, "get_summary")
    assert seen == ["google-sub-owner"]
    # ツールを抜けたら元に戻る（他のリクエストに漏れない）
    assert web_app._cs_user_sub(None) is None


def test_cs_identity_falls_back_when_empty(monkeypatch):
    monkeypatch.setenv("CS_USER_SUB", "dev-sub")
    with web_app.cs_identity(None):
        assert web_app._cs_user_sub(None) == "dev-sub"
    with web_app.cs_identity("abc"):
        assert web_app._cs_user_sub(None) == "abc"
    assert web_app._cs_user_sub(None) == "dev-sub"
