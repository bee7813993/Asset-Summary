# AI エージェント連携（MCP）

Asset Summary は [MCP（Model Context Protocol）](https://modelcontextprotocol.io/) の
サーバーを内蔵しています。Claude・Codex・Gemini・Cursor・VS Code など、MCP に対応した
AI エージェントから、総資産・資産クラス別・口座別・銘柄ごとの評価額と損益、推移、
タグ別・Myポートフォリオの集計を参照できます。

- 受け口: Web アプリと同じポートの `/mcp`（Streamable HTTP）
- 認証: 設定画面で発行する **MCP 接続トークン**を `Authorization: Bearer <トークン>` で送る
- できること: **読み取りだけ**です。取込・登録・削除・設定の変更をするツールはありません

Crypto-Summary（CS）の MCP と同じ作りです。両方を使うなら、エージェントに 2 つの
サーバーとして登録してください（AS は資産全体、CS は暗号資産の取引の細部）。

---

## 1. トークンを発行する

1. Web 画面の「設定」を開き、「AI エージェント連携（MCP）」のカードへ進む
2. 名前（どのエージェント用か。例: `Codex CLI（ノート PC）`）を入れて「トークンを発行」
3. 表示されたトークンをコピーして、エージェントの設定に書く

- トークンは**発行した直後にしか表示されません**。サーバーはハッシュしか持たないので、
  あとから見ることはできません。なくしたら失効させて発行し直してください。
- **エージェントごとに 1 本**発行してください。使わなくなったエージェントのぶんだけを
  「失効」で止められます。一覧の「最終利用」で、使われているかを確かめられます。
- ログインなしの構成でも `/mcp` はトークン必須です。

### ログインありの構成（利用者ごとの DB）

- トークンは発行した人の DB だけを読めます。オーナーのトークンはオーナーの DB、
  アカウント管理で追加した人のトークンはその人の DB です。他の人のトークンは一覧にも出ません。
- アカウント管理でその人を削除すると、その人のトークンはその時点から通らなくなります
  （「戻す」と再び使えます）。
- 暗号資産の欄（CS 連携）は、トークンを発行したときにログインしていた人として CS に
  問い合わせます。画面で見るのと同じ残高が合算されます。
- ログインなしの構成で発行したトークンは、あとからログインを有効にすると使えなくなります
  （ログインありで発行し直してください）。逆も同じです。

---

## 2. 接続先 URL

```
http://<AS を開いているアドレス>/mcp
```

カードの「接続先 URL」に、いま画面を開いている URL から組み立てたものが出ます。
エージェントを動かす PC から見たアドレスを使ってください。同じ PC なら
`http://127.0.0.1:8010/mcp` です。サブパスで配信している場合は
`https://example.com/asset/mcp` のように接頭辞が付きます。

`/mcp/` のように末尾にスラッシュを付けないでください。`/mcp` へのリダイレクト（307）に
なり、POST のリダイレクトを追わないクライアントでは失敗します。

---

## 3. エージェント別の設定

どのエージェントも「Streamable HTTP の URL」と「`Authorization` ヘッダー」の 2 つを
渡すだけです。トークンは設定ファイルに直接書かず、環境変数から読ませると、設定を
共有・コミットしたときに漏れません（以下の例の `AS_MCP_TOKEN`）。

サーバー名は `assetsummary` を勧めます。Gemini CLI は名前に `_` があると権限の設定が
効かなくなり、Gemini API は `-` を使えないためです。

### Claude Code

```bash
claude mcp add --transport http assetsummary http://127.0.0.1:8010/mcp --header "Authorization: Bearer <トークン>" --scope user
```

`--scope project` にすると `.mcp.json` に書かれてリポジトリに入るので、トークンを
書くときは `user`（全プロジェクト共通・自分だけ）にしてください。

### Codex CLI（OpenAI）

`~/.codex/config.toml`:

```toml
[mcp_servers.assetsummary]
url = "http://127.0.0.1:8010/mcp"
bearer_token_env_var = "AS_MCP_TOKEN"
```

コマンドで足すなら:

```bash
codex mcp add assetsummary --url http://127.0.0.1:8010/mcp --bearer-token-env-var AS_MCP_TOKEN
```

### Gemini CLI

`~/.gemini/settings.json`:

```json
{
  "mcpServers": {
    "assetsummary": {
      "httpUrl": "http://127.0.0.1:8010/mcp",
      "headers": { "Authorization": "Bearer $AS_MCP_TOKEN" }
    }
  }
}
```

キーは **`httpUrl`** です。`url` と書くと旧方式（SSE）で接続しようとして失敗します。

### Cursor

`~/.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "assetsummary": {
      "url": "http://127.0.0.1:8010/mcp",
      "headers": { "Authorization": "Bearer ${env:AS_MCP_TOKEN}" }
    }
  }
}
```

### VS Code（GitHub Copilot のエージェントモード）

`.vscode/mcp.json`（トップレベルのキーは `servers`）:

```json
{
  "inputs": [
    { "type": "promptString", "id": "as-token", "description": "Asset Summary MCP token", "password": true }
  ],
  "servers": {
    "assetsummary": {
      "type": "http",
      "url": "http://127.0.0.1:8010/mcp",
      "headers": { "Authorization": "Bearer ${input:as-token}" }
    }
  }
}
```

### その他

| エージェント | 書き方の要点 |
|---|---|
| Cline | `"type": "streamableHttp"` を必ず書く（省くと SSE になる）。`url` と `headers` |
| LM Studio | Cursor と同じ `mcp.json` 形式（`url` + `headers`） |
| Open WebUI | 接続の種類に Streamable HTTP、認証に Bearer を選んでトークンを入れる |
| 自作（OpenAI Agents SDK / Google ADK など） | Streamable HTTP のクライアントに `Authorization` ヘッダーを渡す |

### 確認済みの範囲

| 接続元 | 確認 |
|---|---|
| MCP Python SDK 2.3 のクライアント | 初期化・ツール一覧・ツールの呼び出しを、サンプルデータの DB で確認 |
| 上記以外 | 各エージェントの公式ドキュメントと CS での確認に沿って書いたもの（AS では未確認） |

### クラウドから接続するもの（claude.ai など）

claude.ai のカスタムコネクタなどは**各社のクラウドから**接続してきます。`127.0.0.1` は
使えず、インターネットから届く公開 URL が必要です。claude.ai では「Request headers」に
`Authorization: Bearer <トークン>` を入れると、このトークン方式のまま使えます。
ChatGPT（Web）は OAuth か認証なしのサーバーにしか接続できないため、対応していません。

公開 URL が平文の http だと、トークンも資産データも経路上で読める状態になります。
公開するなら TLS を終端するリバースプロキシを前に置いてください（README の
「リバースプロキシの配下に置く」「クラウド VM」）。

---

## 4. ツール一覧

すべて読み取り専用です（`readOnlyHint: true`）。結果は JSON の文字列で返り、中身は
画面が使う API（DESIGN.md「Web UI / API」）と同じです。数値は文字列で、`null` は
「判らない」です。`warnings` が空でなければ、数字の一部が欠けています。

| ツール | 内容 | 主な引数 | 元にした API |
|---|---|---|---|
| `get_summary` | 総資産・損益・前日比、資産クラス別の内訳、銘柄ごとの保有 | `currency` | `GET /api/summary` |
| `list_accounts` | 口座ごとの評価額・損益・前日比・構成比 | `currency` | `GET /api/accounts` |
| `get_account_holdings` | 1 口座の保有 | `account`, `currency` | `GET /api/account-holdings` |
| `get_class_holdings` | 1 資産クラスの保有（銘柄 × 口座） | `asset_class`, `currency` | `GET /api/class-holdings` |
| `get_portfolio_history` | 評価額と取得原価の日次推移 | `range`, `scope`, `currency` | `GET /api/portfolio-history` |
| `search_securities` | 登録済みの銘柄（保有していないものも） | `query`, `asset_class` | `GET /api/securities` |
| `get_security` | 1 銘柄の口座別の保有・推移・タグ。`cs:BTC` のような id なら CS のコイン詳細 | `security_id`, `range`, `currency` | `GET /api/security/{id}` / `GET /api/crypto-summary/asset/{sym}` |
| `list_security_transactions` | 1 銘柄の取引履歴（100 件ずつ）。`origin` が `implied` の行は、取引履歴に無い保有数の変化から補ったみなし取引 | `security_id`, `page`, `order` | `GET /api/securities/{id}/transactions` |
| `get_tag_breakdown` | タグ別の集計（配分率で按分） | `currency` | `GET /api/tag-summary` |
| `get_tag_holdings` | 1 タグの保有と計上率 | `tag`, `currency` | `GET /api/tags/{id}/holdings` |
| `list_portfolios` | Myポートフォリオの一覧 | `currency` | `GET /api/portfolios` |
| `get_portfolio` | 1 ポートフォリオの保有とタグ別の内訳 | `portfolio`, `currency` | `GET /api/portfolios/{id}` |

- `currency` は `JPY` / `USD` / `EUR` / `GBP`。空ならその人の既定の通貨（設定画面の「既定の通貨」）。
- `account` は `list_accounts` の `name`（表示名）です。登録時の口座名や、大文字・小文字の
  違う名前も同じ口座として受け付けます。見つからないときは候補の一覧を添えたエラーを返します。
- `get_summary` は、画面の `/api/summary` にある銘柄 × 口座の行（`holdings`）を省きます。
  同じ情報が `holdings_by_security` の `accounts` にあり、結果が倍の長さになるためです。
- `scope` は `total` / `class:<資産クラス>` / `account:<口座名>` / `security:<銘柄 id>` /
  `tag:<タグ名か id>` / `portfolio:<ポートフォリオ名か id>`。
- `range` は `7d` / `30d` / `90d` / `1y` / `all`。

---

## 5. 動作確認

トークンが通るかは、ツール一覧を取るだけで確かめられます。

```bash
curl -s http://127.0.0.1:8010/mcp -H "Authorization: Bearer $AS_MCP_TOKEN" -H "Accept: application/json, text/event-stream" -H "Content-Type: application/json" -d '{"jsonrpc":"2.0","id":1,"method":"tools/list"}'
```

トークンが無い・違う・失効済み（持ち主が削除された場合も）なら `401` が返ります。

特定のベンダーに依存しない確認には MCP Inspector（Node.js 22.19 以上）が使えます。

```bash
npx @modelcontextprotocol/inspector --cli http://127.0.0.1:8010/mcp --transport http --header "Authorization: Bearer $AS_MCP_TOKEN" --method tools/list
```

---

## 6. 仕組みのメモ

- MCP Python SDK（`mcp` 2.x）の `MCPServer` を使い、ステートレス・JSON 応答で動かしています。
  要求ごとに完結するので、サーバーを再起動してもエージェント側の接続は切れません。
- `/mcp` は Web アプリと同じプロセスで動きます。SQLite に書くプロセスは増えません
  （バインドマウント越しの DB を 2 つのプロセスから書くと壊れることがあるため）。
- ツールは画面と同じ API のハンドラーを呼んで値を作ります。MCP 専用の計算は持たないので、
  エージェントが答える金額は画面の金額と一致します。
- `/mcp` はマウントではなくルートとして置いています（マウントだと `/mcp` → `/mcp/` の
  リダイレクトが入り、POST のリダイレクトを追わないクライアントが失敗するため）。
- ログインゲートは `/mcp` を素通しし、代わりに入口でトークンを確かめます。ツールの中でも
  もう一度トークンから持ち主を引き、ログインゲートと同じ仕組み（`web/userdb.py`）でその人の
  DB に切り替えます。
- トークンが必須なので、SDK の DNS リバインディング対策（Host ヘッダーの許可リスト）は
  使っていません。公開 URL のホスト名を設定に並べなくても動きます。
- トークンの保存先はオーナーの DB の隣の `<DB 名>.mcp_tokens.json`（既定
  `data/assets.mcp_tokens.json`）です。中身は SHA-256 のハッシュと名前・日時・持ち主
  （ログインありならメールアドレス、なしなら `local`）と、CS に名乗るための Google の sub です。
  同じフォルダに検証用の DB を置いても、トークンは共有されません。
- `mcp` パッケージが入っていない環境では `/mcp` を作らず、画面のカードも出ません
  （`pip install -e .` で入れ直すと有効になります）。
