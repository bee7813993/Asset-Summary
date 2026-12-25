"""みなし取引が、画面の API・PDF の取込・受信フォルダ・CLI に出ることの検証。架空データ。"""

from __future__ import annotations

import base64
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from click.testing import CliRunner
from fastapi.testclient import TestClient

import asset_summary.importers.inbox as inbox_mod
import asset_summary.importers.service as service_mod
from asset_summary.core.models import AssetClass, HoldingSnapshot, ImportBatch, Security
from asset_summary.core.store import Store
from asset_summary.importers.inbox import InboxWatcher
from asset_summary.web import app as web_app

BROKER = "架空証券"
HEADER = "約定日,受渡日,銘柄コード,銘柄名,取引区分,数量,単価,約定代金,手数料,受渡金額,口座区分\n"
# はじめの 100 株ぶんの履歴と、あとから取り込む（期間の重なった）履歴
FIRST = (
    "2026/05/01,2026/05/07,1234,架空商事,買付,50,900,45000,0,45000,特定\n"
    "2026/06/01,2026/06/03,1234,架空商事,買付,30,1000,30000,0,30000,特定\n"
    "2026/07/01,2026/07/03,1234,架空商事,買付,20,1250,25000,0,25000,特定\n"
)
LATER = FIRST + "2026/08/02,2026/08/04,1234,架空商事,買付,20,1600,32000,0,32000,特定\n"


def _put(store: Store, account_id: int, security_id: int, day: str, qty, avg, price) -> None:
    store.upsert_snapshot(
        HoldingSnapshot(
            account_id=account_id, security_id=security_id,
            as_of_date=date.fromisoformat(day), quantity=Decimal(str(qty)),
            avg_cost=Decimal(str(avg)), reported_price=Decimal(str(price)), origin="mf",
        )
    )


def _seed(store: Store) -> tuple[int, int]:
    """100 株を持っていて、8/3 の取込で 120 株に増えた状態。"""
    account = store.get_or_create_account(BROKER, kind="broker")
    sid = store.create_security(
        Security(code="1234", name="架空商事", name_key="架空商事",
                 asset_class=AssetClass.STOCK_JP)
    )
    for day, qty, avg in (("2026-08-01", 100, 1000), ("2026-08-02", 100, 1000),
                          ("2026-08-03", 120, 1100), ("2026-08-04", 120, 1100)):
        _put(store, account.id, sid, day, qty, avg, 1600)
    return account.id, sid


@pytest.fixture()
def web(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    store = Store(tmp_path / "t.db")
    account_id, sid = _seed(store)
    monkeypatch.setattr(web_app, "fetch_spot", lambda *a, **k: {})
    monkeypatch.setattr(web_app, "fetch_fx_rates", lambda *a, **k: {})
    monkeypatch.setattr(web_app, "ensure_price_history", lambda *a, **k: None)
    monkeypatch.setattr(web_app, "ensure_fx_history", lambda *a, **k: None)
    return TestClient(web_app.create_app(str(tmp_path / "t.db"))), store, account_id, sid


def _import_csv(api: TestClient, *rows: str) -> dict:
    preview = api.post("/api/import/table", json={
        "filename": "t.csv", "account_name": BROKER,
        "content_b64": base64.b64encode((HEADER + "".join(rows)).encode("cp932")).decode(),
    }).json()
    return api.post(
        f"/api/import/table/{preview['batch_id']}/commit", json={"account_name": BROKER}
    ).json()


def _rows(api: TestClient, sid: int, query: str = "") -> dict:
    return api.get(f"/api/securities/{sid}/transactions{query}").json()


def test_the_security_page_lists_the_implied_trade_until_the_history_arrives(web):
    api, _store, account_id, sid = web
    _import_csv(api, FIRST)
    body = _rows(api, sid, "?order=asc")
    assert body["total"] == 4
    *recorded, assumed = body["transactions"]
    assert all(t["implied"] is None and t["origin"] != "implied" for t in recorded)
    assert assumed["origin"] == "implied" and assumed["id"] is None
    assert (assumed["trade_date"], assumed["tx_type"]) == ("2026-08-03", "buy")
    assert Decimal(assumed["quantity"]) == 20 and Decimal(assumed["unit_price"]) == 1600
    assert assumed["implied"] == {"from": "2026-08-02", "basis": "mf_cost"}

    detail = api.get(f"/api/security/{sid}").json()
    assert detail["transaction_count"] == 4
    (basis,) = detail["cost_basis"]
    assert basis["coverage"] == "full" and basis["tx_count"] == 3
    assert basis["implied"]["count"] == basis["implied"]["buys"] == 1
    assert Decimal(basis["implied"]["bought"]) == 20
    assert "みなし買付" in [e["note"] for e in detail["lot_events"]]

    _import_csv(api, LATER)
    body = _rows(api, sid)
    assert body["total"] == 4
    assert all(t["implied"] is None for t in body["transactions"])
    (basis,) = api.get(f"/api/security/{sid}").json()["cost_basis"]
    assert basis["implied"] is None and basis["tx_count"] == 4


def test_paging_covers_recorded_and_implied_trades_together(web):
    api, _store, _account_id, sid = web
    _import_csv(api, FIRST)
    newest = _rows(api, sid, "?limit=1&offset=0&order=desc")
    rest = _rows(api, sid, "?limit=100&offset=1&order=desc")
    assert newest["total"] == rest["total"] == 4
    assert newest["transactions"][0]["origin"] == "implied"
    assert [t["trade_date"] for t in rest["transactions"]] == [
        "2026-07-01", "2026-06-01", "2026-05-01",
    ]
    assert _rows(api, sid, "?limit=1&offset=4&order=desc")["transactions"] == []


def test_the_chart_of_a_later_holding_starts_at_zero(web):
    api, store, account_id, _sid = web
    late = store.create_security(
        Security(code="5678", name="架空電機", name_key="架空電機",
                 asset_class=AssetClass.STOCK_JP)
    )
    for day in ("2026-08-03", "2026-08-04"):
        _put(store, account_id, late, day, 30, 500, 500)
    body = api.get(f"/api/portfolio-history?range=all&scope=security:{late}").json()
    held = {p["t"][:10]: Decimal(p["quantity"] or "0") for p in body["points"]}
    assert {q for d, q in held.items() if d < "2026-08-03"} == {Decimal("0")}
    assert {q for d, q in held.items() if d >= "2026-08-04"} == {Decimal("30")}
    # 買う前は「記録が無いので遡って描いた」分（破線）ではない
    assert body["carried_back"] == []


def test_committing_a_pdf_recomputes_and_reports(web, monkeypatch):
    api, store, account_id, sid = web
    _import_csv(api, FIRST)

    def fake_commit(st, _batch_id, as_of_date, **_kw):
        _put(st, account_id, sid, as_of_date.isoformat(), 150, 1200, 1600)
        return {"created": 0, "updated": 1, "zeroed": 0}

    monkeypatch.setattr(web_app, "commit_batch", fake_commit)
    body = api.post("/api/import/b-1/commit", json={"as_of": "2026-08-05"}).json()
    assert body["implied"] == {"buy": 1} and body["warnings"] == []
    (basis,) = store.list_cost_basis(security_id=sid)
    assert basis["coverage"] == "full"
    assert Decimal(basis["covered_quantity"]) == 150


def test_rolling_back_an_import_recomputes_the_cost(web):
    api, store, account_id, sid = web
    _import_csv(api, FIRST)
    assert Decimal(store.list_cost_basis(security_id=sid)[0]["covered_quantity"]) == 120
    store.create_batch(ImportBatch(id="b-9", filename="t.pdf"))
    store.upsert_snapshot(
        HoldingSnapshot(
            account_id=account_id, security_id=sid, as_of_date=date(2026, 8, 5),
            quantity=Decimal("150"), avg_cost=Decimal("1200"), origin="mf", batch_id="b-9",
        )
    )
    web_app.refresh_after_holdings_change(store, [])
    assert Decimal(store.list_cost_basis(security_id=sid)[0]["covered_quantity"]) == 150
    assert api.delete("/api/import/batches/b-9").json()["ok"] is True
    assert Decimal(store.list_cost_basis(security_id=sid)[0]["covered_quantity"]) == 120


def test_the_inbox_mentions_implied_trades(tmp_path, store, monkeypatch):
    account_id, sid = _seed(store)
    monkeypatch.setenv("AS_MF_INBOX_DIR", str(tmp_path / "inbox"))
    watcher = InboxWatcher(store, tmp_path / "test.db")
    watcher.dir.mkdir(parents=True, exist_ok=True)

    def fake_preview(st, _data, filename):
        st.create_batch(ImportBatch(id="b-1", filename=filename))
        return {
            "batch_id": "b-1", "filename": filename, "suggested_as_of": "2026-08-05",
            "sections": [{"section": "stock", "label": "株式（現物）", "default_include": True}],
            "diff": [], "warnings": [],
            "report": {"grand_total_ok": True, "warnings": [],
                       "sections": [{"section": "stock", "name": "株式（現物）", "ok": True}]},
        }

    def fake_commit(st, batch_id, as_of_date, **_kw):
        _put(st, account_id, sid, as_of_date.isoformat(), 90, 1100, 1600)
        st.update_batch(batch_id, status="committed", as_of_date=as_of_date)
        return {"created": 0, "updated": 1, "zeroed": 0}

    monkeypatch.setattr(inbox_mod, "build_preview", fake_preview)
    monkeypatch.setattr(inbox_mod, "commit_batch", fake_commit)
    (watcher.dir / "a.pdf").write_bytes(b"%PDF-fake")
    (event,) = watcher.scan_once(force=True)
    assert event["status"] == "committed"
    assert "売却 1 件" in event["detail"]


def test_the_cli_import_mentions_implied_trades(tmp_path, monkeypatch):
    # cli は import した時点で .env を読む。手元の設定（認証など）を他のテストへ漏らさない
    monkeypatch.setattr("dotenv.load_dotenv", lambda *_a, **_k: False)
    from asset_summary.cli import cli

    db = tmp_path / "cli.db"
    account_id, sid = _seed(Store(db))

    def fake_commit(st, _batch_id, as_of_date, **_kw):
        _put(st, account_id, sid, as_of_date.isoformat(), 130, 1138, 1600)
        return {"created": 0, "updated": 1}

    monkeypatch.setattr(service_mod, "build_preview",
                        lambda *_a: {"batch_id": "b-1", "report": {}, "diff": []})
    monkeypatch.setattr(service_mod, "commit_batch", fake_commit)
    pdf = tmp_path / "a.pdf"
    pdf.write_bytes(b"%PDF-fake")
    # 0 埋めしない日付も確定が受け付ける
    done = CliRunner().invoke(
        cli, ["--db", str(db), "import", str(pdf), "--as-of", "2026-8-5", "--yes"]
    )
    assert done.exit_code == 0, done.output
    assert "買付 1 件" in done.output.replace("\n", "")
