"""サンプルデータ（実在の銘柄・実際の価格）。

オーナーがアカウント管理で利用者を追加するとき、「サンプルデータを入れておく」を
選ぶとその人の DB に入る。画面を見せる・試してもらうためのもの。

銘柄は実在のもので、ふだんの登録と同じように価格ソースへ結ぶ。投信は投資信託協会、
株は Yahoo、暗号資産は CoinGecko、金は先物×為替、不動産は国交省の不動産価格指数
（査定額を起点に指数で延長）。作るときに過去 1 年の実際の価格を取り、その価格で
積立・買付をしたことにして口数と取得単価を決める。以後はアプリがふだんどおり
価格を取りに行くので、評価額と推移は実際の相場に沿って動き続ける。
価格が取れなかった銘柄は入れない（warn で知らせる）。

口座名は特定の金融機関を指さない一般名にする。銘柄は広く知られたものから選んで
いて、誰かの実際の保有を写したものではない。

取込の間隔は、1 年前から先月までは月 1 回（積立・入出金はこの日に起きる）、
直近 1 週間は毎日（自動取込の運用と同じく、前日比が前日との比較になる）。
預金・ポイントの増減は乱数（種は固定）。
"""

from __future__ import annotations

import random
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_DOWN, ROUND_HALF_UP, Decimal

from ..importers.base import make_name_key
from ..importers.matching import CASH_SECURITY_NAME
from . import re_index
from .models import (
    AssetClass,
    HoldingSnapshot,
    PriceSourceStatus,
    PriceSourceType,
    Security,
    Unit,
)
from .store import Store

WarnFn = Callable[[str], None]
LoadPricesFn = Callable[[Store, list[Security], date, date, WarnFn], None]

_SEED = 20261204
_MONTHS = 12
_MONTH_DAYS = 30   # 月次の取込の間隔（日）
_DAILY_DAYS = 7    # 直近は毎日取り込んだことにする日数
# 最初の取込日より何日前から価格を取るか（土日・祝日でも直前の値が引けるように）。
# CoinGecko の無料枠は過去 365 日までなので、12 か月×30 日＋これが 365 を超えないこと。
_LEAD_DAYS = 4

BROKER = "ネット証券"
BANK = "ネット銀行"
PENSION_ACCOUNT = "iDeCo"
CRYPTO_ACCOUNT = "暗号資産取引所"
METAL_ACCOUNT = "貴金属"
ESTATE_ACCOUNT = "不動産"
POINT_ACCOUNT = "共通ポイント"

_ACCOUNT_KINDS = {
    BROKER: "broker",
    BANK: "bank",
    PENSION_ACCOUNT: "pension",
    CRYPTO_ACCOUNT: "manual",
    METAL_ACCOUNT: "manual",
    ESTATE_ACCOUNT: "manual",
    POINT_ACCOUNT: "point",
}


@dataclass(frozen=True)
class _Holding:
    name: str
    account: str
    asset_class: AssetClass
    unit: Unit
    source: PriceSourceType
    ref: str
    currency: str = "JPY"
    divisor: int = 1
    code: str | None = None
    # 買い方は「積立」（初回額＋毎月額、円）か「数量を買う」（何回目の月次取込で）。
    initial_jpy: int = 0
    monthly_jpy: int = 0
    quantity: str | None = None
    bought_at: int = 0


_HOLDINGS: tuple[_Holding, ...] = (
    # 投資信託（毎月の積立）
    _Holding("eMAXIS Slim 全世界株式（オール・カントリー）", BROKER, AssetClass.FUND_JP,
             Unit.KUCHI, PriceSourceType.TOUSHIN, "JP90C000H1T1:0331418A",
             divisor=10000, initial_jpy=1_800_000, monthly_jpy=50_000),
    _Holding("eMAXIS Slim 米国株式（S&P500）", BROKER, AssetClass.FUND_JP,
             Unit.KUCHI, PriceSourceType.TOUSHIN, "JP90C000GKC6:03311187",
             divisor=10000, initial_jpy=1_100_000, monthly_jpy=30_000),
    # 債券（債券インデックスの積立）
    _Holding("eMAXIS Slim 先進国債券インデックス（除く日本）", BROKER, AssetClass.BOND,
             Unit.KUCHI, PriceSourceType.TOUSHIN, "JP90C000END3:0331A172",
             divisor=10000, initial_jpy=500_000, monthly_jpy=10_000),
    # 国内株式
    _Holding("トヨタ自動車", BROKER, AssetClass.STOCK_JP, Unit.SHARE,
             PriceSourceType.YAHOO, "7203.T", code="7203", quantity="100"),
    _Holding("ソニーグループ", BROKER, AssetClass.STOCK_JP, Unit.SHARE,
             PriceSourceType.YAHOO, "6758.T", code="6758", quantity="100"),
    _Holding("三菱UFJフィナンシャル・グループ", BROKER, AssetClass.STOCK_JP, Unit.SHARE,
             PriceSourceType.YAHOO, "8306.T", code="8306", quantity="300", bought_at=7),
    # 外国株式（米ドル建て）
    _Holding("Apple", BROKER, AssetClass.STOCK_FOREIGN, Unit.SHARE,
             PriceSourceType.YAHOO, "AAPL", currency="USD", quantity="20", bought_at=3),
    # 暗号資産
    _Holding("Bitcoin (BTC)", CRYPTO_ACCOUNT, AssetClass.CRYPTO, Unit.UNIT,
             PriceSourceType.COINGECKO, "bitcoin", quantity="0.05"),
    _Holding("Ethereum (ETH)", CRYPTO_ACCOUNT, AssetClass.CRYPTO, Unit.UNIT,
             PriceSourceType.COINGECKO, "ethereum", quantity="0.5"),
    # 貴金属（1 g あたりの円建て価格）
    _Holding("金", METAL_ACCOUNT, AssetClass.METAL, Unit.GRAM,
             PriceSourceType.METAL, "XAU", quantity="50"),
    # 年金（iDeCo。投信に結んで口数で持つ。取得価額は拠出の総額）
    _Holding("eMAXIS Slim 先進国株式インデックス（除く日本）", PENSION_ACCOUNT,
             AssetClass.PENSION, Unit.KUCHI, PriceSourceType.TOUSHIN,
             "JP90C000ENC5:03319172", divisor=10000,
             initial_jpy=1_380_000, monthly_jpy=23_000),
)

# 不動産: 1 年前の査定額を起点に、国交省の不動産価格指数（東京都・マンション）で延長する
_ESTATE_NAME = "区分マンション（東京都）"
_ESTATE_INDEX = re_index.make_ref("tokyo", "condo")
_ESTATE_APPRAISAL = Decimal(18_000_000)


def _yen(x: Decimal) -> Decimal:
    return x.quantize(Decimal("1"), rounding=ROUND_HALF_UP)


def _cents(x: Decimal) -> Decimal:
    """取引所・先物由来の価格は浮動小数の端数を含むので、表示に使う桁へ丸める。"""
    return x.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def snapshot_days(today: date) -> tuple[list[date], set[date]]:
    """取込日の一覧（古い順）と、そのうち月次の取込日（積立・入出金が起きる日）。"""
    monthly = {today - timedelta(days=_MONTH_DAYS * k) for k in range(1, _MONTHS + 1)}
    daily = {today - timedelta(days=k) for k in range(_DAILY_DAYS)}
    return sorted(monthly | daily), monthly


def is_empty(store: Store) -> bool:
    with store.connect() as conn:
        row = conn.execute("SELECT 1 FROM holding_snapshots LIMIT 1").fetchone()
    return row is None


def _load_prices(
    store: Store, securities: list[Security], start: date, end: date, warn: WarnFn
) -> None:
    """過去の価格を取って store に入れる（ふだんの推移グラフと同じ取得経路）。"""
    from .price_history import (
        ensure_fx_history,
        ensure_price_history,
        ensure_re_index_history,
    )

    ensure_price_history(store, securities, start, end, warn=warn)
    currencies = {s.currency for s in securities if s.currency != "JPY"}
    if any(s.price_source_type == PriceSourceType.METAL for s in securities):
        currencies.add("USD")  # 金は米ドル建ての先物を円に直す
    ensure_fx_history(store, sorted(currencies), start, end, warn=warn)
    ensure_re_index_history(store, securities, end, warn=warn)


def _price_on(series: dict[str, Decimal], day: date) -> Decimal | None:
    """その日以前の直近の値。それより前が無ければ、その日以後の最初の値。"""
    key = day.isoformat()
    before = [d for d in series if d <= key]
    if before:
        return series[max(before)]
    after = [d for d in series if d > key]
    return series[min(after)] if after else None


def seed(
    store: Store,
    today: date | None = None,
    warn: WarnFn | None = None,
    load_prices: LoadPricesFn | None = None,
) -> list[str]:
    """空の DB にサンプルを書く。価格が取れずに入れなかった銘柄の名前を返す。"""
    today = today or date.today()
    w = warn or (lambda _m: None)
    snap_dates, monthly = snapshot_days(today)
    month_list = sorted(monthly)
    start = snap_dates[0] - timedelta(days=_LEAD_DAYS)
    rng = random.Random(_SEED)

    accounts = {
        name: store.get_or_create_account(name, kind=kind, origin="mf").id
        for name, kind in _ACCOUNT_KINDS.items()
    }

    def create(h: _Holding) -> Security:
        sec = Security(
            name=h.name,
            name_key=make_name_key(h.name),
            code=h.code,
            asset_class=h.asset_class,
            currency=h.currency,
            unit=h.unit,
            price_unit_divisor=h.divisor,
            price_source_type=h.source,
            price_source_ref=h.ref,
            price_source_status=PriceSourceStatus.LINKED,
        )
        return sec.model_copy(update={"id": store.create_security(sec)})

    secs = [(h, create(h)) for h in _HOLDINGS]

    # 不動産は手動評価（査定額）＋指数。査定額を先に入れておくと、指数を取った後に
    # 他の銘柄と同じく price_series_for_security で日次の評価額が引ける。
    estate = Security(
        name=_ESTATE_NAME,
        name_key=make_name_key(_ESTATE_NAME),
        asset_class=AssetClass.REAL_ESTATE,
        unit=Unit.UNIT,
        price_source_type=PriceSourceType.MANUAL,
        price_source_ref=_ESTATE_INDEX,
        price_source_status=PriceSourceStatus.MANUAL,
    )
    estate = estate.model_copy(update={"id": store.create_security(estate)})
    store.upsert_daily_price(
        "manual", str(estate.id), snap_dates[0].isoformat(), _ESTATE_APPRAISAL
    )

    (load_prices or _load_prices)(
        store, [s for _h, s in secs] + [estate], start, today, w
    )
    fx_usd, _ = store.get_price_rows("fx", "USD")

    snaps: list[HoldingSnapshot] = []
    skipped: list[str] = []

    def snap(account: str, sec_id: int, day: date, **kw) -> None:
        snaps.append(HoldingSnapshot(
            account_id=accounts[account], security_id=sec_id, as_of_date=day,
            origin="mf", **kw,
        ))

    for h, sec in secs:
        series, _ccy = store.price_series_for_security(sec)
        if not series or (h.currency != "JPY" and not fx_usd):
            store.delete_security(sec.id)
            skipped.append(h.name)
            w(f"サンプル: {h.name} の価格を取得できなかったため入れていません")
            continue
        if h.quantity is None:
            _accumulate(h, sec, series, snap_dates, monthly, snap)
        else:
            _buy_once(h, sec, series, fx_usd, snap_dates, month_list, snap)

    # 不動産: 指数が取れなければ査定額のまま（階段にはなるが値は出る）
    estate_series, _ = store.price_series_for_security(estate)
    if not store.get_price_rows("re_index", re_index.parse_ref(_ESTATE_INDEX))[0]:
        w("サンプル: 不動産価格指数を取得できなかったため、不動産は査定額のままです")
    for d in snap_dates:
        value = _price_on(estate_series, d) or _ESTATE_APPRAISAL
        snap(ESTATE_ACCOUNT, estate.id, d,
             quantity=Decimal(1), avg_cost=_ESTATE_APPRAISAL,
             reported_value_jpy=_yen(value),
             reported_pl_jpy=_yen(value) - _ESTATE_APPRAISAL)

    # 預金: 普通預金は月次で上下、定期と証券口座の預り金はほぼ一定
    cash_id = store.create_security(Security(
        name=CASH_SECURITY_NAME, name_key=make_name_key(CASH_SECURITY_NAME),
        asset_class=AssetClass.CASH, unit=Unit.CURRENCY,
        price_source_status=PriceSourceStatus.NOT_REQUIRED,
    ))
    ordinary, deposit = 1_650_000, 80_000
    for d in snap_dates:
        if d in monthly:
            ordinary += rng.randrange(-60_000, 90_000, 1_000)
            deposit = rng.choice((70_000, 80_000, 85_000, 90_000))
        for account, seq, label, amount in (
            (BANK, 0, "普通預金", ordinary),
            (BANK, 1, "定期預金", 1_000_000),
            (BROKER, 2, "預り金", deposit),
        ):
            snap(account, cash_id, d, lot_seq=seq, lot_label=label,
                 quantity=Decimal(amount), reported_value_jpy=Decimal(amount))

    # ポイント
    point_id = store.create_security(Security(
        name="共通ポイント", name_key=make_name_key("共通ポイント"),
        asset_class=AssetClass.POINT, unit=Unit.POINT,
        price_source_status=PriceSourceStatus.NOT_REQUIRED,
    ))
    points = 8_400
    for d in snap_dates:
        if d in monthly:
            points = max(0, points + rng.randrange(-1_500, 2_500, 10))
        snap(POINT_ACCOUNT, point_id, d, lot_label="共通ポイント",
             quantity=Decimal(points), reported_value_jpy=Decimal(points))

    for s in snaps:
        store.upsert_snapshot(s)
    return skipped


def _accumulate(
    h: _Holding,
    sec: Security,
    series: dict[str, Decimal],
    snap_dates: Iterable[date],
    monthly: set[date],
    snap: Callable[..., None],
) -> None:
    """積立: 月次の取込日にその日の基準価額で買い足す（初回はまとめて）。"""
    units = Decimal(0)
    cost = Decimal(0)
    for d in snap_dates:
        nav = _price_on(series, d)
        if nav is None:
            continue
        if d in monthly:
            buy = Decimal(h.initial_jpy if units == 0 else h.monthly_jpy)
            units += (buy * h.divisor / nav).quantize(Decimal("1"), rounding=ROUND_DOWN)
            cost += buy
        if units == 0:
            continue
        value = _yen(units * nav / h.divisor)
        # 年金の取得価額は拠出の総額、投信は 1 万口あたりの平均取得単価
        avg = cost if h.asset_class == AssetClass.PENSION else (
            cost * h.divisor / units).quantize(Decimal("0.01"))
        snap(h.account, sec.id, d, quantity=units, avg_cost=avg,
             reported_price=nav, reported_value_jpy=value,
             reported_pl_jpy=value - cost)


def _buy_once(
    h: _Holding,
    sec: Security,
    series: dict[str, Decimal],
    fx_usd: dict[str, Decimal],
    snap_dates: Iterable[date],
    month_list: list[date],
    snap: Callable[..., None],
) -> None:
    """決まった数量を、指定の月次取込日の価格で買って持ち続ける。"""
    qty = Decimal(h.quantity or "0")
    bought_on = month_list[h.bought_at]
    avg = _price_on(series, bought_on)
    if avg is None:
        return
    avg = _cents(avg)
    for d in snap_dates:
        if d < bought_on:
            continue
        px = _price_on(series, d)
        if px is None:
            continue
        rate = Decimal(1)
        if h.currency != "JPY":
            rate = _price_on(fx_usd, d) or Decimal(0)
            if not rate:
                continue
        value = _yen(qty * px * rate / h.divisor)
        snap(h.account, sec.id, d, quantity=qty, avg_cost=avg,
             reported_price=_cents(px), reported_value_jpy=value,
             reported_pl_jpy=_yen(value - qty * avg * rate / h.divisor))


def seed_if_empty(
    store: Store,
    today: date | None = None,
    warn: WarnFn | None = None,
    load_prices: LoadPricesFn | None = None,
) -> tuple[bool, list[str]]:
    """スナップショットが 1 件も無ければサンプルを書く。

    戻り値は (書いたか, 価格が取れずに入れなかった銘柄)。
    """
    if not is_empty(store):
        return False, []
    return True, seed(store, today, warn, load_prices)
