"""アカウント管理: オーナーが画面から追加した利用者の台帳。

オーナー（AS_OWNER_EMAIL）は台帳に載せない。.env で決まり、DB は AS_DB_PATH。
ここに載るのはオーナーが追加した利用者で、各人の DB は users/<番号>.db。

- 削除はログインを止めるだけで、DB は残す（同じメールで追加し直せば戻る）。
- DB ごと消す purge は、ログインを止めた利用者にだけできる（使用中の DB を消さない）。
- DB のファイル名はメールではなく番号にする（メールが変わっても、名前に
  個人情報を含めないためにも）。

台帳は利用者の DB とは別の小さな SQLite（_users.db）。ログインゲートが
リクエストのたびに引くので、WAL にはしない。WAL だと読むだけでも -wal/-shm を
作っては消すことになり、Docker のバインドマウント越しではその付随ファイルの
扱いが不安定なため。書き込み（追加・削除・ログイン記録）はまれ。
"""

from __future__ import annotations

import gc
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from ..core.store import Store

USERS_DB_FILENAME = "_users.db"
USERS_DIR = "users"

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id            INTEGER PRIMARY KEY,
    email         TEXT NOT NULL UNIQUE,
    active        INTEGER NOT NULL DEFAULT 1,
    created_at    TEXT NOT NULL,
    last_login_at TEXT,
    removed_at    TEXT
);
"""


class UserError(Exception):
    """入力や状態が不正（HTTP 400/409 に対応させる）。"""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def normalize_email(email: str | None) -> str:
    return (email or "").strip().lower()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


class UserRegistry:
    def __init__(self, base_dir: str | os.PathLike[str]):
        self.base_dir = Path(base_dir)
        self.path = self.base_dir / USERS_DB_FILENAME
        self.db_dir = self.base_dir / USERS_DIR
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self._stores: dict[int, Store] = {}
        self._lock = threading.Lock()
        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=DELETE")
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.path, timeout=30)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=30000")
        return conn

    # ------------------------------------------------------------------
    # 読み出し
    # ------------------------------------------------------------------

    def list(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM users ORDER BY active DESC, created_at"
            ).fetchall()
        return [dict(r) for r in rows]

    def get(self, user_id: int) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        return dict(row) if row else None

    def active_by_email(self, email: str | None) -> dict[str, Any] | None:
        key = normalize_email(email)
        if not key:
            return None
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM users WHERE email = ? AND active = 1", (key,)
            ).fetchone()
        return dict(row) if row else None

    # ------------------------------------------------------------------
    # 変更
    # ------------------------------------------------------------------

    def add(self, email: str | None, owner_email: str | None) -> tuple[dict[str, Any], bool]:
        """利用者を追加する。削除済みの同じメールなら復帰させる。

        戻り値は (利用者, 復帰したか)。
        """
        key = normalize_email(email)
        if not _EMAIL_RE.match(key):
            raise UserError("メールアドレスの形式が正しくありません")
        if key == normalize_email(owner_email):
            raise UserError("オーナー自身は追加できません")
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (key,)).fetchone()
            if row is not None and row["active"]:
                raise UserError("すでに追加されています", status=409)
            if row is not None:
                conn.execute(
                    "UPDATE users SET active = 1, removed_at = NULL WHERE id = ?",
                    (row["id"],),
                )
                user_id, reactivated = row["id"], True
            else:
                cur = conn.execute(
                    "INSERT INTO users (email, created_at) VALUES (?, ?)", (key, _now())
                )
                user_id, reactivated = cur.lastrowid, False
        user = self.get(user_id)
        assert user is not None
        return user, reactivated

    def remove(self, user_id: int) -> dict[str, Any]:
        """ログインを止める（DB は残す）。"""
        user = self.get(user_id)
        if user is None:
            raise UserError("利用者が見つかりません", status=404)
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET active = 0, removed_at = ? WHERE id = ?",
                (_now(), user_id),
            )
        return self.get(user_id) or user

    def purge(self, user_id: int) -> None:
        """台帳から消し、その人の DB ファイルも消す（ログインを止めた人だけ）。"""
        user = self.get(user_id)
        if user is None:
            raise UserError("利用者が見つかりません", status=404)
        if user["active"]:
            raise UserError("先に削除（ログインの停止）をしてください", status=409)
        with self._lock:
            self._stores.pop(user_id, None)
        # Store は操作ごとに開いた接続を閉じずに手放し、接続は循環参照の中に
        # 残って循環 GC で閉じられる。Windows では開いたままのファイルを消せない
        # ので、ここで回収してから消す（ログインは止めてあるので新たには開かれない）。
        gc.collect()
        db = self.db_path(user_id)
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(str(db) + suffix).unlink(missing_ok=True)
        with self._connect() as conn:
            conn.execute("DELETE FROM users WHERE id = ?", (user_id,))

    def touch_login(self, email: str | None) -> None:
        key = normalize_email(email)
        with self._connect() as conn:
            conn.execute(
                "UPDATE users SET last_login_at = ? WHERE email = ? AND active = 1",
                (_now(), key),
            )

    # ------------------------------------------------------------------
    # 利用者の DB
    # ------------------------------------------------------------------

    def db_path(self, user_id: int) -> Path:
        return self.db_dir / f"{int(user_id)}.db"

    def store_for(self, user_id: int) -> Store:
        """その人の Store（初回にファイルとスキーマを作る）。使い回す。"""
        with self._lock:
            store = self._stores.get(user_id)
            if store is None:
                store = Store(self.db_path(user_id))
                self._stores[user_id] = store
            return store
