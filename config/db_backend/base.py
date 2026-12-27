"""Postgres backend that skips Django's per-request ``SELECT 1`` when it is safe.

``CONN_HEALTH_CHECKS`` pings the server before the first query of every request.
The database is a cross-region round trip away (~28 ms measured 2026-12), so that
ping is a flat tax on every API call, and it never shows up in ``db_queries``.

A connection the server (or the pooler) has closed is already visible locally: the
FIN/RST makes the idle socket readable. So for a recently used connection we look
at the socket instead of asking the server. Anything unusual falls back to the real
ping: a readable socket, a long-idle connection, or an unexpected state.

TCP keepalives (``production.py``) cover the one case a local look cannot see, a
path that died without a FIN/RST. ``DB_HEALTH_CHECK_MAX_IDLE_S`` bounds how long a
connection may sit idle and still skip the ping; ``0`` restores stock behavior.
"""

import select
import time

from django.conf import settings
from django.db.backends.postgresql import base
from psycopg.pq import TransactionStatus


class DatabaseWrapper(base.DatabaseWrapper):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._last_cursor_at = None

    def create_cursor(self, name=None):
        self._last_cursor_at = time.monotonic()
        return super().create_cursor(name)

    def close_if_health_check_failed(self):
        if (
            self.connection is not None
            and self.health_check_enabled
            and not self.health_check_done
            and self._looks_alive_locally()
        ):
            self.health_check_done = True
            return
        super().close_if_health_check_failed()

    def _looks_alive_locally(self) -> bool:
        """True only when a recently used, idle socket shows no sign of a close."""
        max_idle = getattr(settings, "DB_HEALTH_CHECK_MAX_IDLE_S", 0)
        if max_idle <= 0 or self._last_cursor_at is None or self.errors_occurred:
            return False
        if time.monotonic() - self._last_cursor_at > max_idle:
            return False
        try:
            if self.connection.closed or self.connection.info.transaction_status != TransactionStatus.IDLE:
                return False
            poller = select.poll()
            # No events requested beyond readability; POLLHUP/POLLERR are always
            # reported. Any event at all means "ask the server".
            poller.register(self.connection.fileno(), select.POLLIN)
            return not poller.poll(0)
        except Exception:  # noqa: BLE001 — any doubt means do the real ping
            return False
