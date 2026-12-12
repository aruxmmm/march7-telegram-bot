import asyncio
import importlib
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.request import urlopen
from urllib.error import HTTPError


class DatabaseSQLiteTests(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._old_db_path = os.environ.get("DB_PATH")
        self._old_db_url = os.environ.get("DATABASE_URL")
        os.environ["DB_PATH"] = str(Path(self._tmpdir.name) / "test.db")
        os.environ["DATABASE_URL"] = ""
        # 避免 dotenv 在测试期间重新注入真实环境配置
        import dotenv
        self._patcher = patch.object(dotenv, "load_dotenv", return_value=False)
        self._patcher.start()
        if "core.database" in sys.modules:
            self.db = importlib.reload(sys.modules["core.database"])
        else:
            import core.database as db
            self.db = db

    def tearDown(self):
        self._patcher.stop()
        if self._old_db_path is None:
            os.environ.pop("DB_PATH", None)
        else:
            os.environ["DB_PATH"] = self._old_db_path
        if self._old_db_url is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = self._old_db_url
        importlib.reload(self.db)
        self._tmpdir.cleanup()

    def test_sqlite_crud_and_ping(self):
        self.assertFalse(self.db.USING_POSTGRES)
        self.assertTrue(self.db.ping_db())

        uid = 999001
        self.db.update_user_state(uid, affinity=95, emotion="兴奋")
        self.assertEqual(self.db.get_user_state(uid), {"affinity": 95, "emotion": "兴奋"})

        self.db.update_user_state(uid, emotion="开心")
        self.assertEqual(self.db.get_user_state(uid), {"affinity": 95, "emotion": "开心"})

        self.db.set_user_model(uid, "gemini_fast")
        self.assertEqual(self.db.get_user_model(uid), "gemini_fast")
        self.assertIn(uid, self.db.load_all_users_from_db())

        self.db.append_user_memory_prompt(uid, "你好三月七", "march7")
        self.assertIn("你好三月七", self.db.get_user_memory_prompt(uid, "march7"))

    def test_bot_settings_persist_channel_and_source_cursor(self):
        self.db.set_bot_setting("official_feed_target_chat_id", "-1001234567890")
        self.db.set_bot_setting("official_feed_last_post_id", "14091")
        self.assertEqual(self.db.get_bot_setting("official_feed_target_chat_id"), "-1001234567890")
        self.assertEqual(self.db.get_bot_setting("official_feed_last_post_id"), "14091")
        self.assertEqual(self.db.get_bot_setting("missing_setting", "fallback"), "fallback")


class StateModelFallbackTests(unittest.TestCase):
    def test_get_model_name_loads_from_db_when_cache_misses(self):
        import core.state as state

        uid = 888002
        state.user_model.pop(uid, None)
        with patch.object(state, "db_get_user_model", return_value="groq_smart") as mock_db:
            self.assertEqual(state.get_model_name(uid), "groq_smart")
            self.assertEqual(state.get_model_name(uid), "groq_smart")
            mock_db.assert_called_once_with(uid)
        state.user_model.pop(uid, None)


class HealthCheckRouteTests(unittest.TestCase):
    def test_healthcheck_routes_and_throttled_keepalive(self):
        import telegram.ext._updater as _updater
        import main

        orig_app_cls = _updater.WebhookAppClass
        orig_patched = getattr(_updater, "_march7_health_patched", False)

        ping_calls = []

        def fake_ping():
            ping_calls.append(True)
            return True

        async def run_test():
            import socket
            from tornado.httpserver import HTTPServer

            _updater.WebhookAppClass = orig_app_cls
            _updater._march7_health_patched = False
            with patch("core.database.ping_db", side_effect=fake_ping), patch.dict(
                os.environ, {"DB_KEEPALIVE_INTERVAL_SECONDS": "3600"}
            ):
                main._enable_webhook_health_routes()
                queue = asyncio.Queue()
                app = _updater.WebhookAppClass("/tok", None, queue)
                server = HTTPServer(app)
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", 0))
                sock.listen(5)
                sock.setblocking(False)
                port = sock.getsockname()[1]
                server.add_sockets([sock])

                try:
                    def fetch(path):
                        try:
                            with urlopen(f"http://127.0.0.1:{port}{path}", timeout=5) as r:
                                return r.status, r.read().decode()
                        except HTTPError as e:
                            return e.code, e.read().decode()

                    st1, body1 = await asyncio.to_thread(fetch, "/healthcheck")
                    self.assertEqual((st1, body1), (200, "ok"))
                    await asyncio.sleep(0.05)
                    self.assertEqual(len(ping_calls), 1)

                    # 节流期内再次访问不会重复 ping
                    st2, body2 = await asyncio.to_thread(fetch, "/")
                    self.assertEqual((st2, body2), (200, "ok"))
                    await asyncio.sleep(0.05)
                    self.assertEqual(len(ping_calls), 1)

                    # ?db=1 同步探测
                    st3, body3 = await asyncio.to_thread(fetch, "/healthcheck?db=1")
                    self.assertEqual((st3, body3), (200, "ok (db=up)"))
                    self.assertEqual(len(ping_calls), 2)
                finally:
                    server.stop()
                    await server.close_all_connections()

        async def run_degraded():
            import socket
            from tornado.httpserver import HTTPServer

            _updater.WebhookAppClass = orig_app_cls
            _updater._march7_health_patched = False
            with patch("core.database.ping_db", return_value=False):
                main._enable_webhook_health_routes()
                app = _updater.WebhookAppClass("/tok", None, asyncio.Queue())
                server = HTTPServer(app)
                sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                sock.bind(("127.0.0.1", 0))
                sock.listen(5)
                sock.setblocking(False)
                port = sock.getsockname()[1]
                server.add_sockets([sock])
                try:
                    def fetch():
                        try:
                            with urlopen(f"http://127.0.0.1:{port}/healthcheck?db=1", timeout=5) as r:
                                return r.status, r.read().decode()
                        except HTTPError as e:
                            return e.code, e.read().decode()

                    st, body = await asyncio.to_thread(fetch)
                    self.assertEqual((st, body), (503, "degraded (db=down)"))
                finally:
                    server.stop()
                    await server.close_all_connections()

        try:
            asyncio.run(run_test())
            asyncio.run(run_degraded())
        finally:
            _updater.WebhookAppClass = orig_app_cls
            _updater._march7_health_patched = orig_patched


if __name__ == "__main__":
    unittest.main()
