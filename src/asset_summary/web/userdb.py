"""ログインした利用者ごとに、使う DB を切り替える仕組み。

DB は利用者ごとに分かれている。オーナーは AS_DB_PATH（既定 data/assets.db）、
オーナーがアカウント管理画面で追加した利用者は users/<番号>.db（web/users.py）。

切り替えは contextvars で行う。Store は操作ごとに接続を開き直す作りなので、
connect() の時点で接続先を選べば、各ルートに手を入れずに済む。ログインゲートが
オーナー以外のリクエストに限って、その人の Store をここに立てる。

注意点は、リクエストの文脈を持たない別スレッドでは切り替えが効かないこと。
銘柄間を並列に処理するワーカー（core.prices / core.price_history）は、
呼び出し元の文脈を複製して引き継いでいる。
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from ..core.store import Store

_active: ContextVar[Store | None] = ContextVar("as_user_store", default=None)


class ScopedStore(Store):
    """利用者のリクエスト中だけ、接続先をその人の DB へ向ける Store。"""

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


def is_scoped() -> bool:
    """いまのリクエストがオーナー以外（追加した利用者）のものか。"""
    return _active.get() is not None
