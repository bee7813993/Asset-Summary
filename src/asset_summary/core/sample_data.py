"""サンプルデータ（すべて架空の口座・銘柄）。

オーナーがアカウント管理で利用者を追加するとき、「サンプルデータを入れておく」を
選ぶとその人の DB に入る。画面を見せる・試してもらうためのもの。

MF PDF を取り込んできた人の DB と同じ形で作る: 口座・銘柄の属性と
スナップショットは取込（importers.matching / service）が書くものに揃える。

違うのは価格の持ち方だけ。架空の銘柄はどの価格ソースにも結べないので、
株・投信は「手動評価」にして日次の価格を daily_prices(source='manual') に置く。
こうすると通信なしで現在値・前日比・推移がすべて埋まり、未連携の警告も出ない。

取込の間隔は、1 年前から先月までは月 1 回（積立・入出金はこの日に起きる）、
直近 1 週間は毎日（自動取込の運用と同じく、前日比が前日との比較になる）。

乱数の種は固定なので、同じ日に作れば同じデータになる。日付は作った日を
「今日」として並べる。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_UP, Decimal

from ..importers.base import make_name_key
from ..importers.matching import CASH_SECURITY_NAME
from .models import (
    AssetClass,
    HoldingSnapshot,
    PriceSourceStatus,
    PriceSourceType,
    Security,
    Unit,
)
from .store import Store

_SEED = 20261204
_MONTHS = 12
_MONTH_DAYS = 30   # 月次の取込の間隔（日）
_DAILY_DAYS = 7    # 直近は毎日取り込んだことにする日数

BANK = "架空ネット銀行"
BROKER = "架空証券"
PENSION_ACCOUNT = "年金"  # 取込は年金セクションの口座名を '年金' に固定している
POINT_ACCOUNT = "架空ポイントクラブ"


@dataclass(frozen=True)
class _Fund:
    name: str
    nav0: float        # 1 年前の基準価額（1 万口あたり）
    drift: float       # 年率
    vol: float         # 年率
    initial_jpy: int   # 1 年前の保有額
    monthly_jpy: int   # 毎月の積立額


@dataclass(frozen=True)
class _Stock:
    name: str
    price0: float
    drift: float
    vol: float
    shares: int
    cost_ratio: float  # 取得単価 ÷ 買った日の株価
    bought_at: int     # 何回目の月次取込で買ったか（0 = 1 年前から保有）


_FUNDS = (
    _Fund("架空・全世界株式インデックス", 21800, 0.11, 0.15, 1_800_000, 50_000),
    _Fund("架空・米国株式インデックス", 27500, 0.13, 0.18, 1_100_000, 30_000),
    _Fund("架空・国内債券インデックス", 10450, 0.004, 0.02, 500_000, 10_000),
)

_STOCKS = (
    _Stock("架空商事", 3150, 0.09, 0.24, 100, 0.82, 0),
    _Stock("架空電機", 1480, 0.05, 0.30, 200, 1.06, 0),
    _Stock("架空食品", 2760, 0.07, 0.18, 100, 1.0, 7),
)


def _business_days(start: date, end: date) -> list[date]:
    days = []
    d = start
    while d <= end:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


def _walk(
    rng: random.Random, days: list[date], p0: float, drift: float, vol: float
) -> dict[date, Decimal]:
    """日次の幾何ブラウン運動（営業日 250 日 / 年）。円単位に丸める。"""
    dt = 1 / 250
    out: dict[date, Decimal] = {}
    p = p0
    for d in days:
        out[d] = _yen(p)
        p *= 1 + drift * dt + vol * (dt ** 0.5) * rng.gauss(0, 1)
    return out


def _price_on(series: dict[date, Decimal], day: date) -> Decimal:
    """その日以前の直近の営業日の値（取込日が土日に当たる場合）。"""
    while day not in series:
        day -= timedelta(days=1)
    return series[day]


def _yen(x: float | Decimal) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def snapshot_days(today: date) -> tuple[list[date], set[date]]:
    """取込日の一覧（古い順）と、そのうち月次の取込日（積立・入出金が起きる日）。"""
    monthly = {today - timedelta(days=_MONTH_DAYS * k) for k in range(1, _MONTHS + 1)}
    daily = {today - timedelta(days=k) for k in range(_DAILY_DAYS)}
    return sorted(monthly | daily), monthly


def is_empty(store: Store) -> bool:
    with store.connect() as conn:
        row = conn.execute("SELECT 1 FROM holding_snapshots LIMIT 1").fetchone()
    return row is None


def seed(store: Store, today: date | None = None) -> None:
    """空の DB にサンプルデータを書く。"""
    today = today or date.today()
    snap_dates, monthly = snapshot_days(today)
    rng = random.Random(_SEED)
    # 最初の取込日が土日でも直前の営業日の価格が引けるよう、数日手前から作る
    days = _business_days(snap_dates[0] - timedelta(days=7), today)

    bank = store.get_or_create_account(BANK, kind="bank", origin="mf")
    broker = store.get_or_create_account(BROKER, kind="broker", origin="mf")
    pension_acct = store.get_or_create_account(
        PENSION_ACCOUNT, kind="pension", origin="mf"
    )
    point_acct = store.get_or_create_account(POINT_ACCOUNT, kind="point", origin="mf")

    def security(
        name: str,
        asset_class: AssetClass,
        unit: Unit,
        divisor: int = 1,
        priced: bool = False,
    ) -> int:
        return store.create_security(
            Security(
                name=name,
                name_key=make_name_key(name),
                asset_class=asset_class,
                unit=unit,
                price_unit_divisor=divisor,
                price_source_type=(
                    PriceSourceType.MANUAL if priced else PriceSourceType.NONE
                ),
                price_source_status=(
                    PriceSourceStatus.MANUAL if priced
                    else PriceSourceStatus.NOT_REQUIRED
                ),
            )
        )

    snaps: list[HoldingSnapshot] = []
    prices: list[tuple[str, str, str]] = []

    def snap(account_id: int, security_id: int, day: date, **kw) -> None:
        snaps.append(
            HoldingSnapshot(
                account_id=account_id,
                security_id=security_id,
                as_of_date=day,
                origin="mf",
                **kw,
            )
        )

    def keep_prices(security_id: int, series: dict[date, Decimal]) -> None:
        prices.extend((str(security_id), d.isoformat(), str(p)) for d, p in series.items())

    # --- 投信: 月次の取込日に積立で口数が増える ---------------------------
    for f in _FUNDS:
        sid = security(f.name, AssetClass.FUND_JP, Unit.KUCHI, divisor=10000, priced=True)
        series = _walk(rng, days, f.nav0, f.drift, f.vol)
        keep_prices(sid, series)
        units = Decimal(0)
        cost = Decimal(0)
        for d in snap_dates:
            nav = _price_on(series, d)
            if d in monthly:
                buy = f.initial_jpy if units == 0 else f.monthly_jpy
                units += (Decimal(buy) * 10000 / nav).quantize(Decimal("1"))
                cost += Decimal(buy)
            value = _yen(units * nav / 10000)
            snap(
                broker.id, sid, d,
                quantity=units,
                avg_cost=(cost * 10000 / units).quantize(Decimal("0.01")),
                reported_price=nav,
                reported_value_jpy=value,
                reported_pl_jpy=value - cost,
            )

    # --- 国内株: 株数は固定。1 銘柄だけ途中で買う -------------------------
    month_list = sorted(monthly)
    for s in _STOCKS:
        sid = security(s.name, AssetClass.STOCK_JP, Unit.SHARE, priced=True)
        series = _walk(rng, days, s.price0, s.drift, s.vol)
        keep_prices(sid, series)
        bought_on = month_list[s.bought_at]
        avg = _yen(_price_on(series, bought_on) * Decimal(str(s.cost_ratio)))
        for d in snap_dates:
            if d < bought_on:
                continue
            px = _price_on(series, d)
            value = px * s.shares
            snap(
                broker.id, sid, d,
                quantity=Decimal(s.shares),
                avg_cost=avg,
                reported_price=px,
                reported_value_jpy=value,
                reported_pl_jpy=value - avg * s.shares,
            )

    # --- 預金: 普通預金は月次で上下、定期と証券口座の預り金はほぼ一定 -------
    cash_id = security(CASH_SECURITY_NAME, AssetClass.CASH, Unit.CURRENCY)
    ordinary = 1_650_000
    deposit = 80_000
    for d in snap_dates:
        if d in monthly:
            ordinary += rng.randrange(-60_000, 90_000, 1_000)
            deposit = rng.choice((70_000, 80_000, 85_000, 90_000))
        for acct, seq, label, amount in (
            (bank.id, 0, "普通預金", ordinary),
            (bank.id, 1, "定期預金", 1_000_000),
            (broker.id, 2, "預り金", deposit),
        ):
            snap(
                acct, cash_id, d,
                lot_seq=seq,
                lot_label=label,
                quantity=Decimal(amount),
                reported_value_jpy=Decimal(amount),
            )

    # --- 年金: 評価額のみ（quantity=1、avg_cost は拠出の総額） -------------
    pension_id = security("架空確定拠出年金", AssetClass.PENSION, Unit.UNIT)
    contributed = Decimal(1_380_000)
    value = 1_520_000.0
    for d in snap_dates:
        if d in monthly:
            contributed += 23_000
            value = value * (1 + rng.gauss(0.006, 0.02)) + 23_000
        snap(
            pension_acct.id, pension_id, d,
            quantity=Decimal(1),
            avg_cost=contributed,
            reported_value_jpy=_yen(value),
            reported_pl_jpy=_yen(value) - contributed,
        )

    # --- ポイント --------------------------------------------------------
    point_id = security("架空ポイント", AssetClass.POINT, Unit.POINT)
    points = 8_400
    for d in snap_dates:
        if d in monthly:
            points = max(0, points + rng.randrange(-1_500, 2_500, 10))
        snap(
            point_acct.id, point_id, d,
            lot_label="架空ポイント",
            quantity=Decimal(points),
            reported_value_jpy=Decimal(points),
        )

    for s in snaps:
        store.upsert_snapshot(s)
    with store.connect() as conn:
        conn.executemany(
            """INSERT INTO daily_prices (source, source_id, date, price, currency)
               VALUES ('manual', ?, ?, ?, 'JPY')
               ON CONFLICT(source, source_id, date) DO UPDATE SET price = excluded.price""",
            prices,
        )


def seed_if_empty(store: Store, today: date | None = None) -> bool:
    """スナップショットが 1 件も無ければサンプルを書く。書いたら True。"""
    if not is_empty(store):
        return False
    seed(store, today)
    return True
