"""Offline regression checks. No production credentials or database are used."""
import base64
import importlib
import os
import secrets
import unittest
from unittest.mock import patch


class ReleaseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.env = patch.dict(os.environ, {
            "SECRET_KEY": secrets.token_hex(32),
            "APP_ENC_KEY": base64.b64encode(secrets.token_bytes(32)).decode(),
            "DB_PASSWORD": secrets.token_urlsafe(24),
        })
        cls.env.start()
        cls.addClassCleanup(cls.env.stop)
        cls.db = patch("pymysql.connect", side_effect=AssertionError("Offline test attempted database access"))
        cls.db.start()
        cls.addClassCleanup(cls.db.stop)
        # Importing the application initializes the agent; keep test runs read-only.
        with patch("agent.agent.OnlineUtilityAgent._save"):
            cls.app = importlib.import_module("run").app
        cls.app.config.update(TESTING=True)

    def setUp(self):
        self.client = self.app.test_client()

    def test_pages_render(self):
        for path in ("/", "/login", "/student/diagnosis", "/student/plan", "/student/practice",
                     "/teacher", "/teacher/student/1", "/teacher/risk", "/admin",
                     "/admin/students", "/admin/teachers", "/admin/assign", "/admin/qbank",
                     "/admin/weekly_report", "/admin/agent_weights", "/admin/privacy"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(path).status_code, 200)

    def test_health_does_not_expose_paths(self):
        self.assertTrue(self.client.get("/api/ping").json["ok"])
        info = self.client.get("/api/whoami").json
        self.assertNotIn("cwd", info)
        self.assertNotIn("entry_file", info)
        self.assertTrue(info["has_qbank_admin_bp"])

    def test_unauthorized_password_reset_never_connects(self):
        for role in ("students", "teachers"):
            response = self.client.post(f"/api/admin/{role}/1/reset_password")
            self.assertEqual(response.status_code, 401)

    def test_encryption_round_trip_and_random_nonce(self):
        from common.crypto import encrypt_str, decrypt_str
        plain = "虚构测试账户"
        encrypted = encrypt_str(plain)
        self.assertEqual(decrypt_str(encrypted), plain)
        self.assertNotEqual(encrypted, encrypt_str(plain))

    def test_invalid_keys_fail_closed(self):
        from config import encryption_key
        for value in ("", "invalid!", base64.b64encode(b"short").decode()):
            with self.subTest(value=value), patch.dict(os.environ, APP_ENC_KEY=value):
                with self.assertRaises(RuntimeError):
                    encryption_key()

    def test_database_and_jdbc_share_configuration(self):
        from config import database_config, jdbc_url
        with patch.dict(os.environ, DB_HOST="db.example.invalid", DB_PORT="3307", DB_NAME="test_db", JDBC_URL=""):
            self.assertEqual(database_config()["port"], 3307)
            self.assertIn("db.example.invalid:3307/test_db", jdbc_url())

    def test_missing_database_password_fails_closed(self):
        from config import database_config
        with patch.dict(os.environ, DB_PASSWORD=""):
            with self.assertRaises(RuntimeError):
                database_config()


if __name__ == "__main__":
    unittest.main()
