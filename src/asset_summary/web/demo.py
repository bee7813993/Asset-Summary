"""デモ用アカウント: 指定した Google アカウントには本物ではなくサンプルの DB を見せる。

AS は単一 DB の作りで、ログインは許可リストによる入場ゲートにすぎない。
そのままでは入れた人全員が同じ（本物の）資産を見ることになるため、
AS_DEMO_EMAILS に挙げたアカウントのリクエストに限り、Store の接続先を
デモ用 DB へ差し替える。

差し替えは contextvars で行う。Store は操作ごとに接続を開き直す作りなので、
connect() の時点で接続先を選べば、各ルートに手を入れずに済む。
注意点は、リクエストの文脈を持たない別スレッドでは差し替えが効かないこと。
銘柄間を並列に処理するワーカー（core.prices / core.price_history）は、
呼び出し元の文脈を複製して引き継いでいる。
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

from ..core.store import Store

_active: ContextVar[Store | None] = ContextVar("as_demo_store", default=None)

DEMO_DB_FILENAME = "demo.db"


def demo_emails() -> set[str]:
    raw = os.environ.get("AS_DEMO_EMAILS", "")
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


def is_demo_email(email: str | None) -> bool:
    if not email:
        return False
    return email.strip().lower() in demo_emails()


def demo_db_path(main_db_path: str | os.PathLike[str]) -> Path:
    """デモ用 DB の場所。AS_DEMO_DB_PATH が無ければ本物の DB の隣。"""
    raw = os.environ.get("AS_DEMO_DB_PATH", "").strip()
    if raw:
        return Path(raw)
    return Path(main_db_path).resolve().parent / DEMO_DB_FILENAME


class ScopedStore(Store):
    """デモ利用者のリクエスト中だけ、接続先をデモ用 DB へ向ける Store。"""

    def connect(self) -> sqlite3.Connection:
        target = _active.get()
        if target is not None and target is not self:
            return target.connect()
        return super().connect()


@contextmanager
def use_store(store: Store) -> Iterator[None]:
    token = _active.set(store)
    try:
        yield
    finally:
        _active.reset(token)


def active() -> bool:
    """いまのリクエストがデモ利用者のものか。"""
    return _active.get() is not None
