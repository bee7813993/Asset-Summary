"""みなし取引（取引履歴に無い保有数の変化を取引とみなす）の検証。架空データ。"""

from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal

import pytest

from asset_summary.core import cost_basis, implied, transfers
from asset_summary.core.models import (
    AssetClass,
    Coverage,
    HoldingSnapshot,
    Security,
    TxType,
)
from asset_summary.core.store import Store
from asset_summary.importers import tx_service
from tests.fixtures.tx_factories import buy, sell, split

ACCOUNT, OTHER, SID = 1, 2, 10
BROKER = "架空証券"


def _sec(**kw) -> Security:
    kw.setdefault("asset_class", AssetClass.STOCK_JP)
    return Security(id=SID, name="架空商事", name_key="架空商事", **kw)


def _snap(day: str, qty, avg=None, price=None, **kw) -> HoldingSnapshot:
    kw.setdefault("origin", "mf")
    return HoldingSnapshot(
        account_id=kw.pop("account_id", ACCOUNT),
        security_id=kw.pop("security_id", SID),
        as_of_date=date.fromisoformat(day),
        quantity=Decimal(str(qty)),
        avg_cost=None if avg is None else Decimal(str(avg)),
        reported_price=None if price is None else Decimal(str(price)),
        **kw,
    )


def _infer(txs, snaps, sec=None, **kw):
    return implied.infer(txs, snaps, {SID: sec or _sec()}, **kw)


def _shape(trades):
    return [(t.trade_date.isoformat(), t.tx_type, t.quantity) for t in trades]


# 100 株 @1000 を持っていて、8/3 の取込で 20 株増えた（1600 円で買い、平均は 1100 に）
GREW = [
    _snap("2026-08-01", 100, 1000, 1500),
    _snap("2026-08-02", 100, 1000, 1550),
    _snap("2026-08-03", 120, 1100, 1600),
    _snap("2026-08-04", 120, 1100, 1620),
]


# ----------------------------------------------------------------------
# 買付
# ----------------------------------------------------------------------


def test_an_increase_becomes_a_purchase_on_the_import_date():
    (trade,) = _infer([], GREW)
    assert _shape([trade]) == [("2026-08-03", TxType.BUY, Decimal("20"))]
    # 代金は「数量 × 平均取得単価」の差（120×1100 − 100×1000 = 32000）
    assert trade.unit_price == Decimal("1600")
    assert (trade.gross_amount, trade.net_amount) == (Decimal("32000"), Decimal("-32000"))
    assert trade.raw == {"from": "2026-08-02", "basis": implied.BASIS_MF_COST}
    assert trade.id is None and cost_basis.is_implied(trade)


def test_an_unchanged_holding_has_no_implied_trades():
    assert _infer([], GREW[:2]) == []


def test_fund_unit_prices_honor_the_price_divisor():
    sec = _sec(asset_class=AssetClass.FUND_JP, price_unit_divisor=10000)
    (trade,) = _infer([], [
        _snap("2026-08-01", 10000, 20000, 20000),
        _snap("2026-08-02", 20000, 21000, 22000),
    ], sec)
    assert trade.unit_price == Decimal("22000")
    assert trade.gross_amount == Decimal("22000")     # 10000 口 × 22000 円 ÷ 10000


def test_the_import_price_stands_in_when_the_average_cost_is_unusable():
    # 平均取得単価が無い / 逆算した単価が価格とかけ離れている（平均取得単価の丸めなど）
    for avg_before, avg_after in ((None, None), (1000, 1005)):
        (trade,) = _infer([], [
            _snap("2026-08-01", 100, avg_before, 1500),
            _snap("2026-08-02", 101, avg_after, 1500),
        ])
        if avg_before is None:
            assert trade.unit_price == Decimal("1500")
            assert trade.raw["basis"] == implied.BASIS_PRICE
        else:
            assert trade.raw["basis"] == implied.BASIS_MF_COST   # 1505 円は価格に近い
    (trade,) = _infer([], [
        _snap("2026-08-01", 100, 1000, 1500),
        _snap("2026-08-02", 101, 1050, 1500),      # 逆算すると 6050 円
    ])
    assert (trade.unit_price, trade.raw["basis"]) == (Decimal("1500"), implied.BASIS_PRICE)


def test_a_purchase_without_any_price_keeps_the_quantity_only():
    (trade,) = _infer([], [_snap("2026-08-01", 100), _snap("2026-08-02", 110)])
    assert trade.quantity == Decimal("10")
    assert trade.unit_price is None and trade.gross_amount is None
    assert trade.raw["basis"] is None


# ----------------------------------------------------------------------
# 取引履歴を取り込んだら、そちらに合わせる
# ----------------------------------------------------------------------


def test_recorded_trades_replace_the_implied_one():
    assert _infer([buy("2026-08-03", 20, 1600)], GREW) == []


@pytest.mark.parametrize("traded", ["2026-07-25", "2026-08-01", "2026-08-02", "2026-08-05"])
def test_a_settlement_lag_does_not_create_phantom_trades(traded):
    """保有数への反映は約定より遅れる（受渡日まで出さない会社・朝の取込）。"""
    assert _infer([buy(traded, 20, 1600)], GREW) == []


def test_a_partial_history_leaves_only_the_unexplained_part():
    (trade,) = _infer([buy("2026-08-02", 15, 1600)], GREW)
    assert _shape([trade]) == [("2026-08-03", TxType.BUY, Decimal("5"))]
    # 代金も取引履歴の買付を除いた残り（32000 − 15×1600 = 8000）
    assert trade.unit_price == Decimal("1600")


def test_a_trade_is_not_assumed_to_show_up_before_it_happens():
    """取込を始めた直後の約定。前の日から反映済みだったことにすると 30 株に見える。"""
    snaps = [_snap("2026-08-04", 0), _snap("2026-08-05", 30, 1000, 1000)]
    (trade,) = _infer([buy("2026-08-04", 10, 1000)], snaps)
    assert trade.quantity == Decimal("20")


def test_a_far_older_trade_does_not_explain_the_change():
    (trade,) = _infer([buy("2026-05-01", 20, 1600)], GREW)
    assert _shape([trade]) == [("2026-08-03", TxType.BUY, Decimal("20"))]


def test_history_that_stops_midway_is_continued_by_implied_trades():
    days = [date(2026, 8, 1) + timedelta(days=i) for i in range(40)]
    # 10 日おきに 10 株ずつ積み立てる（反映は約定の 2 日後）
    trades = [buy(days[i].isoformat(), 10, 1000) for i in (3, 13, 23, 33)]
    snaps = [
        _snap(d.isoformat(), 100 + 10 * sum((d - t.trade_date).days >= 2 for t in trades),
              1000, 1000)
        for d in days
    ]
    assert _infer(trades, snaps) == []
    assert _shape(_infer(trades[:2], snaps)) == [
        (days[25].isoformat(), TxType.BUY, Decimal("10")),
        (days[35].isoformat(), TxType.BUY, Decimal("10")),
    ]


# ----------------------------------------------------------------------
# 売却・分割
# ----------------------------------------------------------------------


def test_a_decrease_becomes_a_sale_without_proceeds():
    (trade,) = _infer([], [
        _snap("2026-08-01", 100, 1000, 1500), _snap("2026-08-02", 40, 1000, 1500),
    ])
    assert _shape([trade]) == [("2026-08-02", TxType.SELL, Decimal("-60"))]
    assert trade.unit_price is None and trade.net_amount is None


def test_an_implied_sale_never_counts_as_realized_loss():
    snaps = [_snap("2026-08-01", 100, 1000, 1500), _snap("2026-08-10", 40, 1000, 1500)]
    ledger = [buy("2026-07-01", 100, 1000)]
    (result,), _w = cost_basis.reconcile_all(
        [*ledger, *_infer(ledger, snaps)], snaps[-1:], {SID: _sec()}
    )
    assert result.coverage is Coverage.FULL
    assert result.realized == []
    assert not result.realized_pl
    assert "IMPLIED_SELL" in [w.code for w in result.warnings]


def test_a_change_in_quantity_at_the_same_total_cost_is_a_split():
    snaps = [_snap("2026-08-01", 100, 3000, 6000), _snap("2026-08-02", 300, 1000, 2000)]
    (trade,) = _infer([], snaps)
    assert trade.tx_type is TxType.SPLIT and trade.split_ratio == Decimal("3")
    assert _infer([split("2026-08-02", ratio=3)], snaps) == []


# ----------------------------------------------------------------------
# みなさないもの
# ----------------------------------------------------------------------


def test_a_security_that_appears_later_was_bought_in_between():
    snaps = [_snap("2026-08-05", 30, 1000, 1000)]
    known = {ACCOUNT: [date(2026, 8, 1), date(2026, 8, 4), date(2026, 8, 5)]}
    (trade,) = _infer([], snaps, account_days=known)
    assert _shape([trade]) == [("2026-08-05", TxType.BUY, Decimal("30"))]
    assert trade.raw["from"] == "2026-08-04"
    # 口座の取込がこの日から始まったのなら、いつから持っていたかは判らない
    assert _infer([], snaps) == []


def test_only_changes_between_mf_imports_count():
    edited = [GREW[0], _snap("2026-08-03", 120, 1100, 1600, origin="manual")]
    assert _infer([], edited) == []


@pytest.mark.parametrize("asset_class", sorted(implied.NO_TRADE_CLASSES))
def test_balances_are_not_trades(asset_class):
    assert _infer([], GREW, _sec(asset_class=asset_class)) == []


def test_a_one_day_misread_is_ignored():
    for misread in (0, 10):
        assert _infer([], [
            _snap("2026-08-01", 100, 1000, 1500),
            _snap("2026-08-02", misread, 1000 if misread else None, 1500),
            _snap("2026-08-03", 100, 1000, 1500),
        ]) == []


def test_a_move_between_accounts_is_not_a_sale_and_a_purchase():
    snaps = [
        _snap("2026-08-01", 100, 1000, 1500),
        _snap("2026-08-10", 0, 1000, 1500),
        _snap("2026-08-01", 5, 1000, 1500, account_id=OTHER, security_id=99),
        _snap("2026-08-10", 100, 1000, 1500, account_id=OTHER),
    ]
    own = [s for s in snaps if s.security_id == SID]
    moves = transfers.resolve([], own, [])
    trades = _infer([], own, account_days=implied.mf_days(snaps), moves=moves)
    assert trades == []


# ----------------------------------------------------------------------
# 取得原価の突合
# ----------------------------------------------------------------------


def _reconcile(ledger, snaps, sec=None, **kw):
    lots = [s for s in snaps if s.as_of_date == max(x.as_of_date for x in snaps)]
    trades = _infer(ledger, snaps, sec, **kw)
    results, _w = cost_basis.reconcile_all([*ledger, *trades], lots, {SID: sec or _sec()})
    return results


def test_implied_trades_extend_a_complete_history():
    ledger = [buy("2026-07-01", 100, 1000)]
    (result,) = _reconcile(ledger, GREW)
    assert result.coverage is Coverage.FULL
    assert result.avg_cost == Decimal("1100")
    assert result.implied and result.applies_to_pl
    # 件数・期間は取引履歴の行だけ
    assert (result.tx_count, result.last_tx_date) == (1, date(2026, 7, 1))


def test_implied_trades_alone_do_not_replace_the_mf_cost():
    known = {ACCOUNT: [date(2026, 8, 1), date(2026, 8, 5)]}
    (result,) = _reconcile([], [_snap("2026-08-05", 30, 1000, 1000)], account_days=known)
    assert result.coverage is Coverage.FULL and not result.applies_to_pl
    assert (result.acquired_on, result.acquired_on_src) == (date(2026, 8, 5), "implied")


def test_a_substitute_price_does_not_replace_the_mf_cost():
    snaps = [_snap("2026-08-01", 100, None, 1500), _snap("2026-08-03", 120, None, 1600)]
    (result,) = _reconcile([buy("2026-07-01", 100, 1000)], snaps)
    assert result.implied_priced and not result.applies_to_pl


def test_implied_trades_never_turn_a_result_unreconciled():
    # 二重取込で履歴の数量が保有数より多い: みなし取引を足しても結果は変わらない
    ledger = [buy("2026-07-01", 100, 1000), buy("2026-07-02", 100, 1000)]
    alone, _w = cost_basis.reconcile_all(ledger, GREW[-1:], {SID: _sec()})
    (result,) = _reconcile(ledger, GREW)
    assert result.coverage is alone[0].coverage is Coverage.UNRECONCILED
    assert [w.code for w in result.warnings] == [w.code for w in alone[0].warnings]


def test_the_chart_steps_down_before_an_implied_first_purchase():
    snaps = [_snap("2026-08-05", 30, 1000, 1000), _snap("2026-08-06", 30, 1000, 1000)]
    known = {ACCOUNT: [date(2026, 8, 4), date(2026, 8, 5), date(2026, 8, 6)]}
    trades = _infer([], snaps, account_days=known)
    assert cost_basis.quantity_path_status(trades, snaps, ACCOUNT, SID) == "traced"
    assert (ACCOUNT, SID) in cost_basis.quantity_paths(trades, snaps)


# ----------------------------------------------------------------------
# DB を通した流れ
# ----------------------------------------------------------------------

HEADER = "約定日,受渡日,銘柄コード,銘柄名,取引区分,数量,単価,約定代金,手数料,受渡金額,口座区分\n"
# はじめの 100 株ぶんの履歴と、あとから取り込む（期間の重なった）履歴
FIRST = (
    "2026/05/01,2026/05/07,1234,架空商事,買付,50,900,45000,0,45000,特定\n"
    "2026/06/01,2026/06/03,1234,架空商事,買付,30,1000,30000,0,30000,特定\n"
    "2026/07/01,2026/07/03,1234,架空商事,買付,20,1250,25000,0,25000,特定\n"
)
LATER = FIRST + "2026/08/02,2026/08/04,1234,架空商事,買付,20,1600,32000,0,32000,特定\n"


@pytest.fixture()
def grown(store: Store):
    account = store.get_or_create_account(BROKER, kind="broker")
    sid = store.create_security(
        Security(code="1234", name="架空商事", name_key="架空商事",
                 asset_class=AssetClass.STOCK_JP)
    )
    for s in GREW:
        store.upsert_snapshot(
            s.model_copy(update={"account_id": account.id, "security_id": sid})
        )
    return store, account.id, sid


def _import(store: Store, *rows: str) -> str:
    data = (HEADER + "".join(rows)).encode("cp932")
    preview = tx_service.build_tx_preview(store, data, "t.csv", account_name=BROKER)
    tx_service.commit_tx_batch(store, preview["batch_id"], account_name=BROKER)
    return preview["batch_id"]


def test_importing_the_history_later_replaces_the_implied_trade(grown):
    store, account_id, sid = grown
    _import(store, FIRST)
    assert _shape(implied.load(store, sid)) == [("2026-08-03", TxType.BUY, Decimal("20"))]
    basis = store.list_cost_basis(security_id=sid)[0]
    assert basis["coverage"] == "full" and Decimal(basis["avg_cost"]) == 1100

    later = _import(store, LATER)
    assert implied.load(store) == []
    basis = store.list_cost_basis(security_id=sid)[0]
    assert basis["coverage"] == "full" and basis["tx_count"] == 4

    # 取り込んだ履歴を巻き戻すと、みなし取引に戻る
    store.delete_batch(later)
    assert len(implied.load(store)) == 1
    # みなし取引そのものは台帳に書かれない
    assert store.count_transactions(security_id=sid) == 3


def test_refresh_reports_the_trades_of_that_import(grown):
    store, _account_id, _sid = grown
    warnings: list[str] = []
    found = tx_service.refresh_after_holdings_change(
        store, warnings, as_of=date(2026, 8, 3)
    )
    assert found == {"buy": 1} and warnings == []
    assert "買付 1 件" in tx_service.describe_implied(found)
    assert tx_service.refresh_after_holdings_change(
        store, warnings, as_of=date(2026, 8, 4)
    ) == {}
    assert tx_service.describe_implied({}) == ""


def test_a_failed_refresh_is_only_a_warning(grown, monkeypatch):
    store, _account_id, _sid = grown

    def boom(*_a, **_k):
        raise RuntimeError("boom")

    monkeypatch.setattr(tx_service.implied, "load", boom)
    warnings: list[str] = []
    assert tx_service.refresh_after_holdings_change(store, warnings) == {}
    assert len(warnings) == 1 and "boom" in warnings[0]


def test_sample_data_only_ever_buys(store: Store):
    """デモのサンプルは買い増すだけ。売却や分割に見える変化が混ざっていないこと。"""
    from asset_summary.core import sample_data

    def flat_prices(store, securities, start, _end, _warn):
        for s in securities:
            store.upsert_daily_price(
                s.price_source_type.value, s.price_source_ref, start.isoformat(), Decimal("1000")
            )
        store.upsert_daily_price("fx", "USD", start.isoformat(), Decimal("150"))

    skipped = sample_data.seed(store, date(2026, 8, 31), load_prices=flat_prices)
    trades = implied.load(store)
    assert skipped == [] and trades
    assert {t.tx_type for t in trades} == {TxType.BUY}
    assert {t.raw["basis"] for t in trades} == {implied.BASIS_MF_COST}
