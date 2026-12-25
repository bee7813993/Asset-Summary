"""保有数の変化から取引を補う（みなし取引）。

## 何が困るのか

マネーフォワード ME の取込は毎日でも、証券会社の取引履歴はときどきしか取り込まない。
その間に買い増した分は「数量が増えた」としか記録されず、取得原価の突合では
「取引履歴より前から持っていた分」に混ざってしまう。

## 考え方

取込ごとの保有数のうち、取引履歴で説明できない残り r を見る。

    r(d) = 取込日 d の保有数 − その日までの取引履歴が示す保有数

r がずっと同じなら、保有数の動きは取引履歴ですべて説明できている。r が変わった日には
取引履歴に無い売買があったので、その差をその日の買付・売却とみなす。

みなし取引は**保存しない**。取引履歴とスナップショットから毎回作り直すので、あとから
取引履歴を取り込めば r が動かなくなり、みなし取引はひとりでに消える（一部だけ取り込んだ
なら、説明できない分だけが残る）。手動で登録した取引でも同じ。

## 取込と約定日のずれ

朝の取込には当日の約定がまだ入っていない。受渡日まで保有数に出さない証券会社もある。
そのまま引き算すると、ずれている数日だけ r が動いて「買って、すぐ売った」ように見える。
そこで取込日 d の保有数は、d の LAG_DAYS 日前から LEAD_DAYS 日後までの**どこかまでの**取引を
反映したものと考え、r が変わったとみなす回数がいちばん少なくなるように選ぶ。反映済みの
取引が後の取込で未反映に戻ることはない（反映の位置は進むだけ）。

## 単価

MF の平均取得単価は移動平均なので、買付の代金は取込の前後の「数量 × 平均取得単価」の差に
等しい。平均取得単価の丸めで大きくずれることがあるため、取込日の価格とかけ離れていれば
その日の価格を使う。売却の代金はどこにも残らないので単価を付けない（実現損益も出さない）。

数量だけが変わって取得原価の合計が変わらないときは、売買ではなく分割・併合とみなす。
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Iterable, Mapping, Sequence

from .cost_basis import (
    QTY_EPSILON,
    ZERO,
    _has_transfer,
    _quantity_step,
    _tx_key,
    _virtual_transfer,
    acquisition_cost,
    in_trade_order,
)
from .models import (
    IMPLIED_ORIGIN,
    AssetClass,
    HoldingSnapshot,
    Security,
    Transaction,
    TxType,
)
from .transfers import EARLY_DAYS, Resolution, resolve

if TYPE_CHECKING:
    from .store import Store

# 取引が保有数に反映されるまでの遅れ（投信の受渡日＋連休まで見込む）
LAG_DAYS = 14
# 約定日が取込日より後でもよい日数（国内約定日と現地約定日、記録の日付のずれ）
LEAD_DAYS = 3
# この日数のうちに数量も取得原価も元へ戻った変化は、取込の読み違いとみなす
GLITCH_DAYS = 14
# 分割・併合とみなす数量の変化と、そのときの取得原価の合計のずれの上限
SPLIT_MIN_CHANGE = Decimal("0.1")
SPLIT_COST_TOLERANCE = Decimal("0.01")

# 売買という形を取らない資産（残高・記載評価額で持つ。年金の口数は逆算値で日々揺れる）
NO_TRADE_CLASSES = frozenset(
    {AssetClass.CASH, AssetClass.POINT, AssetClass.PENSION, AssetClass.REAL_ESTATE}
)

# みなし買付の単価の出どころ（Transaction.raw["basis"]）
BASIS_MF_COST = "mf_cost"    # MF の平均取得単価の動きから逆算した
BASIS_PRICE = "price"        # 取込日の価格で代用した

Key = tuple[int, int]        # (口座, 銘柄)


@dataclass(frozen=True)
class _Day:
    """口座×銘柄の、ある取込日の合計（ロットは合算する）。"""

    date: date
    quantity: Decimal
    cost: Decimal | None     # Σ 数量 × 平均取得単価（divisor 適用前）。不明なら None
    price: Decimal | None    # 取込日の価格（MF の記載値）
    from_mf: bool


@dataclass
class _Guess:
    """説明できない残り r の候補ひとつと、それが成り立つ取引の反映位置。"""

    r: Decimal
    start: int               # この r になった日の反映位置（取引を何件反映したか）
    floor: int               # 以後の取込で、これより前の位置には戻らない
    last: int                # 直近の取込日の反映位置
    ahead: int = 0           # まだ約定していない取引を反映済みとみなした取込日の数


# ----------------------------------------------------------------------
# 取込日ごとの合計
# ----------------------------------------------------------------------


def mf_days(snapshots: Iterable[HoldingSnapshot]) -> dict[int, list[date]]:
    """口座ごとの、MF の取込があった日（昇順）。"""
    out: dict[int, set[date]] = {}
    for s in snapshots:
        if s.origin == "mf":
            out.setdefault(s.account_id, set()).add(s.as_of_date)
    return {account_id: sorted(days) for account_id, days in out.items()}


def _daily_totals(snaps: Sequence[HoldingSnapshot]) -> list[_Day]:
    by_day: dict[date, list[HoldingSnapshot]] = {}
    for s in snaps:
        by_day.setdefault(s.as_of_date, []).append(s)
    current: dict[int, HoldingSnapshot] = {}
    out: list[_Day] = []
    for d in sorted(by_day):
        rows = by_day[d]
        for s in rows:
            current[s.lot_seq] = s
        held = [s for s in current.values() if s.quantity > QTY_EPSILON]
        cost: Decimal | None = ZERO
        for s in held:
            if s.avg_cost is None:
                cost = None
                break
            cost += s.quantity * s.avg_cost
        out.append(
            _Day(
                date=d,
                quantity=sum((s.quantity for s in held), ZERO),
                cost=cost,
                price=next(
                    (s.reported_price for s in rows
                     if s.reported_price is not None and s.reported_price > ZERO),
                    None,
                ),
                from_mf=all(s.origin == "mf" for s in rows),
            )
        )
    return out


def _drop_glitches(days: list[_Day]) -> list[_Day]:
    """数日で完全に元へ戻った変化を除く。

    1 日だけ行を読み落とす・名前の揺れで別銘柄になる、といった取込の揺れでは、
    数量も取得原価の合計も元の値にぴったり戻る。本当に売って買い直したのなら
    平均取得単価が変わる。持っていない状態（0）どうしは取得原価で見分けられないので、
    1 回の取込にだけ現れたものに限って除く。
    """
    out: list[_Day] = []
    i = 0
    while i < len(days):
        a = days[i]
        out.append(a)
        nxt = i + 1
        for j in range(i + 2, len(days)):
            b = days[j]
            if (b.date - a.date).days > GLITCH_DAYS:
                break
            if b.quantity != a.quantity or b.cost is None or b.cost != a.cost:
                continue
            if all(x.quantity == a.quantity for x in days[i + 1:j]):
                continue
            if a.quantity == ZERO and j - i > 2:
                continue
            nxt = j
        i = nxt
    return out


# ----------------------------------------------------------------------
# 取引履歴の数量
# ----------------------------------------------------------------------


class _Ledger:
    """数量を動かす取引の列。k 件目までを反映した保有数を q = α·r + β で持つ。"""

    def __init__(self, txs: list[Transaction]):
        self.txs = txs
        self._build()

    def _build(self) -> None:
        self.dates = [t.trade_date for t in self.txs]
        self.alpha, self.beta = [Decimal(1)], [ZERO]
        for t in self.txs:
            mult, delta = _quantity_step(t) or (Decimal(1), ZERO)
            self.alpha.append(self.alpha[-1] * mult)
            self.beta.append(self.beta[-1] * mult + delta)

    def insert(self, k: int, tx: Transaction) -> None:
        self.txs.insert(k, tx)
        self._build()

    def unexplained(self, quantity: Decimal, k: int) -> Decimal:
        return (quantity - self.beta[k]) / self.alpha[k]

    def upto(self, day: date) -> int:
        return bisect_right(self.dates, day)

    def window(self, day: date) -> range:
        """その日の取込が、取引を何件目まで反映していてよいか。"""
        lo = bisect_left(self.dates, day - timedelta(days=LAG_DAYS))
        hi = bisect_right(self.dates, day + timedelta(days=LEAD_DAYS))
        return range(lo, hi + 1)


def _closest(positions: Iterable[int], at: int) -> int:
    """その日までの取引をすべて反映した位置にいちばん近いもの（先走りは後回し）。"""
    return min(positions, key=lambda k: (k > at, abs(k - at)))


# ----------------------------------------------------------------------
# 口座×銘柄ひとつ
# ----------------------------------------------------------------------


def _infer_group(
    key: Key,
    sec: Security,
    days: list[_Day],
    ledger: _Ledger,
    account_days: Sequence[date],
    undecided_outs: set[date],
) -> list[Transaction]:
    out: list[Transaction] = []
    guesses: list[_Guess] = []
    settled: Decimal | None = None     # 1 つ前の区間の r（決まったもの）
    start = 0                          # いまの区間の最初の日
    before: tuple[_Day, int] | None = None   # 区間の直前の日と、その反映位置

    def settle(last_day: _Day) -> _Guess:
        """区間を通して成り立った候補から、いちばん自然なものを選ぶ。

        履歴が保有数を上回る（r < 0）もの、約定より前に反映されていたことになるものは
        後回し。残りは、その日までの取引をすべて反映した位置に近いもの。
        """
        at = ledger.upto(last_day.date)
        return min(
            guesses,
            key=lambda g: (g.r < -QTY_EPSILON, g.ahead, g.last > at, abs(g.last - at)),
        )

    def emit(chosen: _Guess) -> None:
        """区間の始まりを、その前の区間との差のぶんの売買とみなす。"""
        if settled is None or before is None:
            return
        day, (prev, prev_k) = days[start], before
        change = (chosen.r - settled) * ledger.alpha[chosen.start]
        moved = day.quantity - prev.quantity
        # MF の保有数が同じ向きに動いていなければ、売買ではなく取引履歴の側の食い違い
        # （二重取込・銘柄の照合違いなど）。手で直した記録も売買ではない
        if abs(change) <= QTY_EPSILON or change * moved <= ZERO:
            return
        if not (day.from_mf and prev.from_mf):
            return
        if change < ZERO and day.quantity <= QTY_EPSILON and day.date in undecided_outs:
            return      # 移管かもしれない。どちらかは利用者に決めてもらう
        between = ledger.txs[prev_k:chosen.start]
        out.append(_trade(key, sec, prev, day, change, between, account_days))

    for i, day in enumerate(days):
        at = ledger.upto(day.date)
        options = {k: ledger.unexplained(day.quantity, k) for k in ledger.window(day.date)}
        alive: list[_Guess] = []
        for g in guesses:
            fits = [k for k, r in options.items()
                    if k >= g.floor and abs(r - g.r) <= QTY_EPSILON]
            if fits:
                last = _closest(fits, at)
                alive.append(
                    replace(g, floor=min(fits), last=last, ahead=g.ahead + (last > at))
                )
        if alive:
            guesses = alive
            continue

        floor = 0
        if guesses:
            prev = days[i - 1]
            chosen = settle(prev)
            emit(chosen)
            settled, before, floor = chosen.r, (prev, chosen.last), chosen.floor
            ratio = _split_ratio(prev, day) if chosen.last == at else None
            if ratio is not None:
                tx = _split(key, sec, prev, day, ratio, account_days)
                out.append(tx)
                ledger.insert(at, tx)
                # 分割は残りの数え方を変えない（同じ r のまま、倍率だけが掛かる）
                guesses = [_Guess(chosen.r, at + 1, at + 1, at + 1)]
                start = i
                before = None
                continue
        guesses = []
        for k in sorted(options, key=lambda k: (k > at, abs(k - at))):
            if k < floor:
                continue
            same = next((g for g in guesses if abs(g.r - options[k]) <= QTY_EPSILON), None)
            if same is None:
                guesses.append(_Guess(options[k], k, k, k, int(k > at)))
            else:
                same.floor = min(same.floor, k)
        start = i
    if guesses:
        emit(settle(days[-1]))
    return out


def _split_ratio(prev: _Day, day: _Day) -> Decimal | None:
    """数量だけが変わり取得原価の合計が変わらない → 分割・併合の比率（新 ÷ 旧）。"""
    if not (prev.from_mf and day.from_mf) or not (prev.cost and day.cost):
        return None
    ratio = day.quantity / prev.quantity
    if abs(ratio - 1) < SPLIT_MIN_CHANGE:
        return None
    if abs(day.cost / prev.cost - 1) > SPLIT_COST_TOLERANCE:
        return None
    return ratio


def _buy_price(
    prev: _Day, day: _Day, quantity: Decimal, between: Sequence[Transaction], divisor: int
) -> tuple[Decimal | None, str | None]:
    """みなし買付の単価（divisor 適用前）と、その出どころ。"""
    derived: Decimal | None = None
    buys = [acquisition_cost(t, divisor) for t in between
            if t.tx_type in (TxType.BUY, TxType.REINVEST)]
    # 同じ間に取引履歴の買付があれば、その代金を除く。売却や分割が混ざると分けられない
    if prev.cost is not None and day.cost is not None and len(buys) == len(between) and all(buys):
        spent = day.cost - prev.cost - sum(buys, ZERO) * divisor
        if spent > ZERO:
            derived = spent / quantity
    if derived is not None and day.price is not None:
        # 間が空くほど、買った日の価格は取込日の価格から離れていてよい
        near = (day.date - prev.date).days <= 7
        lo, hi = (Decimal("0.8"), Decimal("1.25")) if near else (Decimal("0.5"), Decimal("2"))
        if not lo <= derived / day.price <= hi:
            derived = None
    if derived is not None:
        return (derived, BASIS_MF_COST)
    if day.price is not None:
        return (day.price, BASIS_PRICE)
    return (None, None)


def _seen_from(prev: _Day, day: _Day, account_days: Sequence[date]) -> str:
    """売買のあった期間の始まり: この口座の、ひとつ前の取込日。"""
    i = bisect_left(account_days, day.date)
    return max(prev.date, account_days[i - 1] if i else prev.date).isoformat()


def _trade(
    key: Key,
    sec: Security,
    prev: _Day,
    day: _Day,
    change: Decimal,
    between: Sequence[Transaction],
    account_days: Sequence[date],
) -> Transaction:
    buying = change > ZERO
    price, basis = (
        _buy_price(prev, day, change, between, sec.price_unit_divisor)
        if buying else (None, None)
    )
    gross = change * price / Decimal(sec.price_unit_divisor) if price is not None else None
    return Transaction(
        dedup_key=f"{IMPLIED_ORIGIN}:{key[0]}:{key[1]}:{day.date.isoformat()}",
        account_id=key[0],
        security_id=key[1],
        trade_date=day.date,
        tx_type=TxType.BUY if buying else TxType.SELL,
        quantity=change,
        unit_price=price,
        gross_amount=gross,
        net_amount=-gross if gross is not None else None,
        currency=sec.currency,
        origin=IMPLIED_ORIGIN,
        raw={"from": _seen_from(prev, day, account_days), "basis": basis},
    )


def _split(
    key: Key, sec: Security, prev: _Day, day: _Day, ratio: Decimal, account_days: Sequence[date]
) -> Transaction:
    return Transaction(
        dedup_key=f"{IMPLIED_ORIGIN}:{key[0]}:{key[1]}:{day.date.isoformat()}",
        account_id=key[0],
        security_id=key[1],
        trade_date=day.date,
        tx_type=TxType.SPLIT,
        split_ratio=ratio,
        currency=sec.currency,
        origin=IMPLIED_ORIGIN,
        raw={"from": _seen_from(prev, day, account_days), "basis": None},
    )


# ----------------------------------------------------------------------
# 全体
# ----------------------------------------------------------------------


def infer(
    transactions: Sequence[Transaction],
    snapshots: Sequence[HoldingSnapshot],
    securities: Mapping[int, Security],
    *,
    account_days: Mapping[int, Sequence[date]] | None = None,
    moves: Resolution | None = None,
) -> list[Transaction]:
    """取引履歴で説明できない保有数の変化を、買付・売却・分割とみなした取引にする。

    transactions は取引履歴だけ（みなし取引を混ぜない）。snapshots を1銘柄ぶんに
    絞って渡すときは、account_days（mf_days を全銘柄のスナップショットで求めたもの）も
    渡す — その口座の取込が前からあったかどうかで、はじめて現れた保有が「買った」のか
    「取込を始める前から持っていた」のかが決まる。

    moves は口座間の移管（transfers.resolve）。移管で出入りした数量は売買にしない。
    """
    account_days = account_days if account_days is not None else mf_days(snapshots)
    moves = moves or Resolution()
    absorbed = {k for link in moves.links for k in link.absorbed}
    txs: dict[Key, list[Transaction]] = {}
    for t in transactions:
        if t.security_id is None or _quantity_step(t) is None or _tx_key(t) in absorbed:
            continue
        txs.setdefault((t.account_id, t.security_id), []).append(t)
    groups: dict[Key, list[HoldingSnapshot]] = {}
    for s in snapshots:
        groups.setdefault((s.account_id, s.security_id), []).append(s)
    undecided_in = {
        (c.arrival.account_id, out.security_id)
        for out, cands in moves.unresolved for c in cands
    }

    result: list[Transaction] = []
    for key, snaps in sorted(groups.items()):
        sec = securities.get(key[1])
        if sec is None or sec.asset_class in NO_TRADE_CLASSES:
            continue
        days = _daily_totals(snaps)
        known = list(txs.get(key, []))
        for link in moves.links:
            if link.security_id != key[1]:
                continue
            if link.to_account_id == key[0]:
                # 移管先の記録が移管元より数日早いことがある。現れた日に合わせる
                first = days[0].date
                early = link.date - timedelta(days=EARLY_DAYS) <= first < link.date
                move = replace(link, date=first) if early else link
                kind = TxType.TRANSFER_IN
            elif link.from_account_id == key[0]:
                move, kind = link, TxType.TRANSFER_OUT
            else:
                continue
            if not _has_transfer(known, link, kind):
                known.append(_virtual_transfer(move, kind))
        ledger = _Ledger(in_trade_order(known))

        # この口座の取込は前からあったのに、はじめて現れた銘柄 → その間に買った。
        # 口座の取込がこの日から始まったのなら、いつから持っていたかは判らない
        recorded = account_days.get(key[0], ())
        i = bisect_left(recorded, days[0].date)
        if i and days[0].quantity > QTY_EPSILON and key not in undecided_in:
            eve = _Day(recorded[i - 1], ZERO, ZERO, None, True)
            if any(ledger.beta[k] == ZERO for k in ledger.window(eve.date)):
                days.insert(0, eve)

        result.extend(
            _infer_group(
                key, sec, _drop_glitches(days), ledger, recorded,
                {out.date for out, _c in moves.unresolved if out.key[:2] == (key[1], key[0])},
            )
        )
    return result


def load(store: "Store", security_id: int | None = None) -> list[Transaction]:
    """DB の内容からみなし取引を作る（security_id を渡すとその銘柄だけ）。"""
    transactions = store.list_transactions(security_id=security_id)
    snapshots = store.all_snapshots()
    days = mf_days(snapshots)
    if security_id is not None:
        snapshots = [s for s in snapshots if s.security_id == security_id]
    return infer(
        transactions,
        snapshots,
        store.securities_by_id(),
        account_days=days,
        moves=resolve(
            transactions, snapshots, store.list_transfer_links(security_id=security_id)
        ),
    )
