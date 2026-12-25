"""AI エージェント向けの MCP サーバー（読み取り専用）。

Web アプリの /mcp に Streamable HTTP で載せる。Crypto-Summary の web/mcp_server.py と
同じ約束で作り、Claude に限らず MCP を話すエージェント（Codex CLI・Gemini CLI・
Cursor・VS Code など）から同じように使えることを優先する。

  - ツール名は小文字英数字と `_` だけで 40 文字以内（Codex は `-` や `.` を
    置き換え、Gemini は接頭辞込みで 63 文字に切り詰めるため）。
  - 引数は単純な型と列挙だけにし、`$ref` や null を許す型を使わない（省略可能な
    引数は空文字などの既定値で表す）。
  - 結果は常に JSON の文字列として本文（content の text）に入れる。
    structuredContent を読まないクライアントがあるため。
  - すべてのツールに readOnlyHint を付ける（付いていないと、書き込みとみなして
    毎回確認を求めるクライアントがある）。

中身は画面と同じ API ハンドラーを呼んで作る。MCP 専用の計算を持たないので、
エージェントが答える金額と画面の金額が食い違わない。ハンドラーは create_app の
中で定義されているので、create_app から「パス → ハンドラー」を引く関数を受け取る。

認証は設定画面で発行する MCP 接続トークン（mcp_tokens.py）。HTTP の入口で
`Authorization: Bearer` を確かめて 401 を返し、ツールの中でももう一度同じ
ヘッダーから持ち主を引いて、その人の DB だけを読む。DB の切り替えはログイン
ゲートと同じ userdb.use_store で行う。/mcp は Web アプリと同じプロセスで動くので、
SQLite の書き手は増えない。トークンが必須なので、SDK の DNS リバインディング対策
（Host ヘッダーの許可リスト）は使わない — 公開 URL の Host を列挙しなくても
動くようにするため。
"""

from __future__ import annotations

import json
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from pydantic import Field
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations

from ..core import crypto_summary_client
from ..core.models import ASSET_CLASS_META
from ..core.store import Store
from . import userdb
from .mcp_tokens import McpTokenStore

SERVER_NAME = "assetsummary"

#: 銘柄の取引履歴を 1 回に返す件数。
_TX_PAGE_SIZE = 100

# 先頭 512 文字だけで意味が通るように書く（そこまでしか読まないクライアントがある）。
INSTRUCTIONS = """\
Read-only access to the user's self-hosted Asset Summary: personal net worth across \
banks, brokers and other accounts (cash, stocks, funds, bonds, pensions, points, metals, \
real estate, crypto). Numbers are decimal strings - parse them, do not round. null means \
unknown. A non-empty "warnings" list means the figures are partial. Start with \
get_summary. Accounts are the names from list_accounts; securities are the ids in \
get_summary or search_securities.

Details:
- currency is JPY, USD, EUR or GBP; empty means the user's default currency.
- value is the current valuation, cost the acquisition cost, pl = value - cost over the \
holdings whose cost is known (pl_excluded_count tells how many are left out). \
day_change compares with the previous close; day_change_partial means some holdings \
have no previous price and are left out of it.
- in_total false marks asset classes the user excludes from the total.
- Crypto rows with ids like "cs:BTC" come from the linked Crypto-Summary ledger; pass \
that id to get_security for the per-exchange breakdown.
- Prices come from public sources and can lag; real estate is estimated from a price index.
- Nothing here can change data, trade or move funds.
"""

_READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)

Currency = Annotated[
    Literal["", "JPY", "USD", "EUR", "GBP"],
    Field(description="Valuation currency. Empty: the user's default currency."),
]
Range = Annotated[
    Literal["7d", "30d", "90d", "1y", "all"],
    Field(description="How far back the daily history goes. all: up to 5 years or the oldest record."),
]
# 資産クラスの一覧は models から作る（クラスを足したときに列挙が古くならないように）
AssetClassArg = Annotated[
    Literal.__getitem__(tuple(ASSET_CLASS_META)),  # type: ignore[misc]
    Field(description="Asset class id (the class field of get_summary's classes)."),
]


def _bearer(value: str | None) -> str:
    if not value or not value.startswith("Bearer "):
        return ""
    return value[len("Bearer "):].strip()


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), default=str)


class _BearerGate:
    """MCP の入口。有効なトークンが無い要求（持ち主が使えなくなったものも）は 401。"""

    def __init__(
        self, app: ASGIApp, tokens: McpTokenStore, resolve: Callable[[str], Store | None]
    ) -> None:
        self.app = app
        self.tokens = tokens
        self.resolve = resolve

    def _valid(self, scope: Scope) -> bool:
        info = self.tokens.lookup(_bearer(Headers(scope=scope).get("authorization")))
        if info is None:
            return False
        try:
            self.resolve(info["owner"])
        except LookupError:
            return False
        return True

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and not self._valid(scope):
            response = JSONResponse(
                {
                    "error": "invalid_token",
                    "error_description": (
                        "Asset Summary の MCP 接続トークンが必要です。"
                        "設定画面の「AI エージェント連携（MCP）」で発行し、"
                        "Authorization: Bearer <トークン> で送ってください。"
                    ),
                },
                status_code=401,
                headers={"WWW-Authenticate": 'Bearer realm="asset-summary"'},
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def build_mcp(
    *,
    tokens: McpTokenStore,
    resolve: Callable[[str], Store | None],
    store: Store,
    endpoint: Callable[[str], Callable[..., Any]],
    cs_identity: Callable[[str | None], AbstractContextManager[None]],
) -> tuple[MCPServer, ASGIApp]:
    """MCP サーバーと、/mcp に置く ASGI アプリを作る。

    resolve(owner) はトークンの持ち主の Store を返す（オーナーの DB なら None）。
    もう使えない持ち主なら LookupError を投げること。
    endpoint(path) は GET のハンドラーを返す（無ければ例外 — 起動時に気づくため）。
    cs_identity(sub) はその間だけ Crypto-Summary に名乗る利用者を差し替える。
    返したサーバーの session_manager.run() は、Web アプリの lifespan で回すこと。
    """
    server = MCPServer(
        SERVER_NAME,
        title="Asset Summary",
        instructions=INSTRUCTIONS,
        log_level="WARNING",
    )

    # 画面と同じハンドラー。ここで全部引いておき、パスが変わったら起動時に落とす。
    api_summary = endpoint("/api/summary")
    api_accounts = endpoint("/api/accounts")
    api_account_holdings = endpoint("/api/account-holdings")
    api_class_holdings = endpoint("/api/class-holdings")
    api_history = endpoint("/api/portfolio-history")
    api_securities = endpoint("/api/securities")
    api_security = endpoint("/api/security/{security_id}")
    api_cs_asset = endpoint("/api/crypto-summary/asset/{sym}")
    api_security_txs = endpoint("/api/securities/{security_id}/transactions")
    api_tag_summary = endpoint("/api/tag-summary")
    api_tag_holdings = endpoint("/api/tags/{tag_id}/holdings")
    api_portfolios = endpoint("/api/portfolios")
    api_portfolio = endpoint("/api/portfolios/{portfolio_id}")

    def tool(*, title: str):
        def register(fn: Callable[..., str]) -> Callable[..., str]:
            server.add_tool(fn, title=title, annotations=_READ_ONLY, structured_output=False)
            return fn
        return register

    def as_user(ctx: Context, fn: Callable[[], Any]) -> str:
        """トークンの持ち主の DB と CS の名乗りに切り替えて fn を呼び、JSON にする。"""
        info = tokens.lookup(_bearer((ctx.headers or {}).get("authorization")))
        if info is None:
            raise ToolError("MCP 接続トークンが無効です")
        try:
            target = resolve(info["owner"])
        except LookupError as e:
            raise ToolError(str(e) or "このトークンの持ち主はもう使えません") from e
        with ExitStack() as stack:
            if target is not None:
                stack.enter_context(userdb.use_store(target))
            stack.enter_context(cs_identity(info["cs_sub"]))
            try:
                return _dump(fn())
            except HTTPException as e:
                raise ToolError(str(e.detail)) from e

    def cur(currency: str) -> str | None:
        return currency or None

    # -- 名前の解決（エージェントは表示名を少し違えて渡しがち） ---------------------

    def _pick(kind: str, wanted: str, candidates: list[tuple[Any, list[str]]]) -> Any:
        """名前の一覧から 1 つを選ぶ。完全一致 → 大文字・小文字を無視した一致の順。

        candidates は (返す値, その候補として受け付ける名前の一覧)。最初の名前を
        候補の表示に使う。
        """
        w = wanted.strip()
        folded = w.casefold()
        for match in (
            lambda n: n == w,
            lambda n: n.casefold() == folded,
        ):
            hits = {value for value, names in candidates if any(match(n) for n in names)}
            if len(hits) == 1:
                return hits.pop()
            if len(hits) > 1:
                break
        names = ", ".join(names[0] for _, names in candidates) or "なし"
        raise ToolError(f"{kind}「{w}」が見つからないか、1 つに決まりません（候補: {names}）")

    def account_name(wanted: str) -> str:
        """口座の指定を、保有行の account（表示名）にそろえる。"""
        candidates: list[tuple[Any, list[str]]] = []
        for acct in store.list_accounts():
            display = acct.display_name or acct.name
            candidates.append((display, [display, acct.name]))
        if crypto_summary_client.is_enabled():
            name = crypto_summary_client.CS_ACCOUNT_NAME
            candidates.append((name, [name]))
        return _pick("口座", wanted, candidates)

    def tag_id(wanted: str) -> int:
        tags = store.list_tags()
        if wanted.strip().isdigit() and any(t["id"] == int(wanted) for t in tags):
            return int(wanted)
        return _pick("タグ", wanted, [(t["id"], [t["name"]]) for t in tags])

    def portfolio_id(wanted: str) -> int:
        items = store.list_portfolios()
        if wanted.strip().isdigit() and any(p["id"] == int(wanted) for p in items):
            return int(wanted)
        return _pick("ポートフォリオ", wanted, [(p["id"], [p["name"]]) for p in items])

    def history_scope(scope: str) -> str:
        """推移の scope。口座・タグ・ポートフォリオは名前でも受け付ける。"""
        s = scope.strip() or "total"
        kind, sep, ref = s.partition(":")
        if not sep or not ref.strip():
            return s
        if kind == "account":
            return f"account:{account_name(ref)}"
        if kind == "tag":
            return f"tag:{tag_id(ref)}"
        if kind == "portfolio":
            return f"portfolio:{portfolio_id(ref)}"
        return s

    # -- ツール ---------------------------------------------------------------

    @tool(title="Net worth summary")
    def get_summary(ctx: Context, currency: Currency = "") -> str:
        """Total net worth with profit/loss and day-over-day change, the breakdown by asset class, and every holding.

        Returns total_value, total_cost, total_pl, total_pl_pct, total_day_change(_pct),
        classes[] (class, label, value, weight, pl, day_change, in_total, holding_count)
        and holdings_by_security[] (one row per security, summed over accounts, with the
        per-account split in accounts[]). unpriced lists holdings without a price.
        """
        def run() -> Any:
            res = api_summary(request=None, currency=cur(currency))
            # 銘柄×口座の行（holdings）は holdings_by_security の accounts と同じ情報。
            # 結果が倍の長さになるので省く（口座ごとは get_account_holdings で見られる）。
            res.pop("holdings", None)
            return res
        return as_user(ctx, run)

    @tool(title="Accounts")
    def list_accounts(ctx: Context, currency: Currency = "") -> str:
        """Accounts (banks, brokers, pension plans, wallets...) with their value, profit/loss, day change and weight.

        name is what the other tools take as account. Accounts with no holdings are listed
        with value "0". Crypto held through Crypto-Summary is not here: it appears as the
        account "Crypto-Summary" in get_account_holdings and in holdings rows.
        """
        return as_user(ctx, lambda: api_accounts(currency=cur(currency)))

    @tool(title="Holdings in an account")
    def get_account_holdings(
        ctx: Context,
        account: Annotated[str, Field(description="Account name from list_accounts.")],
        currency: Currency = "",
    ) -> str:
        """Holdings in one account, with quantity, price, value, cost, profit/loss and day change per holding, and the account totals."""
        return as_user(
            ctx,
            lambda: api_account_holdings(
                request=None, account=account_name(account), currency=cur(currency)
            ),
        )

    @tool(title="Holdings in an asset class")
    def get_class_holdings(
        ctx: Context, asset_class: AssetClassArg, currency: Currency = ""
    ) -> str:
        """Holdings of one asset class across all accounts (one row per security and account), with the class totals."""
        return as_user(
            ctx,
            lambda: api_class_holdings(
                request=None, asset_class=asset_class, currency=cur(currency)
            ),
        )

    @tool(title="Net worth history")
    def get_portfolio_history(
        ctx: Context,
        range: Range = "90d",
        scope: Annotated[
            str,
            Field(description=(
                '"total", "class:<asset class>", "account:<account name>", '
                '"security:<security id>", "tag:<tag name or id>" or '
                '"portfolio:<portfolio name or id>".'
            )),
        ] = "total",
        currency: Currency = "",
    ) -> str:
        """Daily valuation and acquisition cost over time, for everything or one scope.

        points[] has t (date), value and cost; for a single security also quantity.
        Days before the first record of a holding are not filled in.
        """
        return as_user(
            ctx,
            lambda: api_history(
                request=None, currency=cur(currency), range_key=range,
                scope=history_scope(scope),
            ),
        )

    @tool(title="Search securities")
    def search_securities(
        ctx: Context,
        query: Annotated[str, Field(description="Part of the name or the code. Empty: all.")] = "",
        asset_class: Annotated[
            str, Field(description="Asset class id to filter by. Empty: all classes.")
        ] = "",
    ) -> str:
        """Registered securities (funds, stocks, bonds, cash accounts, pensions, metals, real estate...), held or not.

        Each has id (for get_security), code, name, asset_class, currency and its price
        source. inactive marks ones no longer held.
        """
        return as_user(
            ctx,
            lambda: api_securities(asset_class=asset_class or None, q=query or None),
        )

    @tool(title="Security detail")
    def get_security(
        ctx: Context,
        security_id: Annotated[
            str, Field(description='Security id (a number), or a Crypto-Summary id like "cs:BTC".')
        ],
        range: Range = "90d",
        currency: Currency = "",
    ) -> str:
        """One security: its holdings per account, totals, price and valuation history, and tags.

        For "cs:<symbol>" ids, returns the coin's balance per exchange and wallet from
        Crypto-Summary instead.
        """
        sid = security_id.strip()

        def run() -> Any:
            prefix = crypto_summary_client.EXTERNAL_KEY_PREFIX
            if sid.startswith(prefix):
                return api_cs_asset(
                    request=None, sym=sid[len(prefix):], currency=cur(currency),
                    range_key=range,
                )
            if not sid.isdigit():
                raise ToolError(
                    f"security_id は数字か cs:<シンボル> で指定してください（{security_id!r}）"
                )
            return api_security(security_id=int(sid), currency=cur(currency), range_key=range)

        return as_user(ctx, run)

    @tool(title="Security transactions")
    def list_security_transactions(
        ctx: Context,
        security_id: Annotated[int, Field(description="Security id from get_summary or search_securities.")],
        page: Annotated[int, Field(description="1 is the first page.", ge=1)] = 1,
        order: Annotated[
            Literal["desc", "asc"], Field(description="desc: newest first.")
        ] = "desc",
    ) -> str:
        """Buy/sell, deposit and other transactions of one security, 100 per page.

        total is the number of transactions; ask for the next page while page * 100 < total.
        origin "implied" marks a trade assumed from a change in the holding between two imports
        because no recorded transaction explains it: its date is the import date, its unit price is
        an estimate (null for sales), and importing the broker's history replaces it.
        """
        return as_user(
            ctx,
            lambda: api_security_txs(
                security_id=security_id, limit=_TX_PAGE_SIZE,
                offset=(page - 1) * _TX_PAGE_SIZE, order=order,
            ),
        )

    @tool(title="Breakdown by tag")
    def get_tag_breakdown(ctx: Context, currency: Currency = "") -> str:
        """Net worth split by the user's tags (e.g. region or strategy), each holding apportioned by its tag ratios."""
        return as_user(ctx, lambda: api_tag_summary(request=None, currency=cur(currency)))

    @tool(title="Holdings with a tag")
    def get_tag_holdings(
        ctx: Context,
        tag: Annotated[str, Field(description="Tag name or id from get_tag_breakdown.")],
        currency: Currency = "",
    ) -> str:
        """Holdings that carry one tag, with the share of each counted toward it."""
        return as_user(
            ctx,
            lambda: api_tag_holdings(request=None, tag_id=tag_id(tag), currency=cur(currency)),
        )

    @tool(title="Portfolios")
    def list_portfolios(ctx: Context, currency: Currency = "") -> str:
        """The user's portfolios (named groups of tags or holdings) with their value and profit/loss."""
        return as_user(ctx, lambda: api_portfolios(request=None, currency=cur(currency)))

    @tool(title="Portfolio detail")
    def get_portfolio(
        ctx: Context,
        portfolio: Annotated[str, Field(description="Portfolio name or id from list_portfolios.")],
        currency: Currency = "",
    ) -> str:
        """One portfolio: its holdings and the breakdown by tag."""
        return as_user(
            ctx,
            lambda: api_portfolio(
                request=None, portfolio_id=portfolio_id(portfolio), currency=cur(currency)
            ),
        )

    # -- 受け口 ---------------------------------------------------------------

    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        # 要求ごとに完結させる（セッションを持たない）。再起動しても接続が切れず、
        # 1 往復で済むので SSE を扱わないクライアントにも優しい。
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    # Starlette の Mount を使うと /mcp が /mcp/ へのリダイレクトになり、POST の
    # リダイレクトを追わないクライアントが失敗する。SDK が作ったルートの中身
    # （ASGI アプリ）だけを取り出して、Web アプリの /mcp に直接置く。
    return server, _BearerGate(starlette_app.routes[0].endpoint, tokens, resolve)
