"""The local connection check: skips the ping only for a visibly healthy socket."""

from unittest import mock

from django.db import connection
from django.test import TransactionTestCase, override_settings

from config.db_backend.base import DatabaseWrapper


@override_settings(DB_HEALTH_CHECK_MAX_IDLE_S=180)
class LocalHealthCheckTest(TransactionTestCase):
    def setUp(self):
        options = {**connection.settings_dict, "CONN_HEALTH_CHECKS": True, "CONN_MAX_AGE": 600}
        self.db = DatabaseWrapper(options, alias="default")
        self.addCleanup(self.db.close)
        self.pid = self._pid()

    def _pid(self):
        with self.db.cursor() as cursor:
            cursor.execute("SELECT pg_backend_pid()")
            return cursor.fetchone()[0]

    def _next_request_pings(self) -> bool:
        self.db.close_if_unusable_or_obsolete()  # what request_started does
        with mock.patch.object(self.db, "is_usable", wraps=self.db.is_usable) as ping:
            self.current = self._pid()
        return ping.called

    def test_recent_open_connection_is_reused_without_a_ping(self):
        self.assertFalse(self._next_request_pings())
        self.assertEqual(self.current, self.pid)

    def test_connection_closed_by_the_server_is_replaced_before_use(self):
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_terminate_backend(%s, 5000)", [self.pid])
        self.assertTrue(self._next_request_pings())
        self.assertNotEqual(self.current, self.pid)

    def test_long_idle_connection_is_pinged(self):
        self.db._last_cursor_at -= 181
        self.assertTrue(self._next_request_pings())
        self.assertEqual(self.current, self.pid)

    @override_settings(DB_HEALTH_CHECK_MAX_IDLE_S=0)
    def test_zero_restores_the_stock_ping(self):
        self.assertTrue(self._next_request_pings())

    def test_any_doubt_falls_back_to_the_ping(self):
        with mock.patch("config.db_backend.base.select.poll", side_effect=OSError):
            self.assertTrue(self._next_request_pings())
