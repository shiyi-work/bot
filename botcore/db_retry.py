"""SQLite 写入遇到短暂锁竞争时，回滚后重试整笔事务。"""

import sqlite3
import time
from functools import wraps

from django.db import OperationalError, connection


def retry_sqlite_write(operation):
    """SQLite 竞争只在整笔事务已回滚后短暂重试，轮询已有回执事务时由轮询器重放。"""
    @wraps(operation)
    def wrapped(*args, **kwargs):
        if connection.vendor != "sqlite" or connection.in_atomic_block:
            return operation(*args, **kwargs)
        deadline = time.monotonic() + 0.5
        for delay in (0.01, 0.02, 0.04, 0.08, 0.16, 0):
            try:
                return operation(*args, **kwargs)
            except OperationalError as error:
                code = getattr(error.__cause__, "sqlite_errorcode", 0)
                if not isinstance(code, int) or (code & 0xFF) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED):
                    raise
                if not delay or time.monotonic() + delay > deadline:
                    raise
                time.sleep(delay)
    return wrapped
