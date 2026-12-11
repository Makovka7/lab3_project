"""Собственное хранилище сервиса: SQLite (файл или память). Одно соединение и блокировка делают транзакции простыми."""
import json
import sqlite3
import threading
from contextlib import contextmanager


class Database:
    def __init__(self, path=":memory:"):
        self.path = path
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        self._depth = 0

    def init(self, schema: str):
        with self.lock:
            self.conn.executescript(schema)

    @contextmanager
    def tx(self):
        """Транзакция. Вложенный вызов использует внешнюю транзакцию. При исключении всё откатывается."""
        with self.lock:
            outer = self._depth == 0
            if outer:
                self.conn.execute("BEGIN IMMEDIATE")
            self._depth += 1
            try:
                yield self
            except BaseException:
                self._depth -= 1
                if outer:
                    self.conn.execute("ROLLBACK")
                raise
            else:
                self._depth -= 1
                if outer:
                    self.conn.execute("COMMIT")

    def execute(self, sql, params=()):
        with self.lock:
            return self.conn.execute(sql, params)

    def query(self, sql, params=()):
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql, params=()):
        rows = self.query(sql, params)
        return rows[0] if rows else None


def dumps(value) -> str:
    return json.dumps(value, ensure_ascii=False)


def loads(value):
    return json.loads(value) if value else None
