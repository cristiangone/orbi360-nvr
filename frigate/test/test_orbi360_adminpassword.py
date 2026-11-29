import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from frigate.orbi360 import adminpassword


def fake_hash(password, iterations):
    return f"pbkdf2_sha256${iterations}$salt${password}"


class TestResetOption(unittest.TestCase):
    def test_removes_the_option_and_the_empty_auth_section(self):
        text = "mqtt:\n  enabled: false\nauth:\n  reset_admin_password: true\ncameras: {}\n"
        new, changed = adminpassword.remove_reset_option(text)
        self.assertTrue(changed)
        self.assertEqual(new, "mqtt:\n  enabled: false\ncameras: {}\n")

    def test_keeps_other_auth_settings(self):
        text = "auth:\n  reset_admin_password: true\n  session_length: 3600\n"
        new, changed = adminpassword.remove_reset_option(text)
        self.assertTrue(changed)
        self.assertEqual(new, "auth:\n  session_length: 3600\n")

    def test_leaves_a_config_without_the_option_alone(self):
        text = "auth:\n  reset_admin_password: false\n"
        self.assertEqual(adminpassword.remove_reset_option(text), (text, False))


class TestSetPassword(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "frigate.db")
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "CREATE TABLE user (username VARCHAR(30) PRIMARY KEY, role VARCHAR(20),"
                " password_hash VARCHAR(120) NOT NULL, password_changed_at DATETIME,"
                " notification_tokens TEXT)"
            )

    def tearDown(self):
        self.tmp.cleanup()

    def rows(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            return db.execute(
                "SELECT username, role, password_hash, password_changed_at IS NOT NULL FROM user"
            ).fetchall()

    def test_updates_the_admin_user(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute(
                "INSERT INTO user VALUES ('admin', 'admin', 'old', NULL, '[\"t\"]')"
            )
        adminpassword.set_admin_password("nueva", self.db, 1000, fake_hash)
        self.assertEqual(
            self.rows(), [("admin", "admin", "pbkdf2_sha256$1000$salt$nueva", 1)]
        )

    def test_creates_admin_when_missing(self):
        adminpassword.set_admin_password("nueva", self.db, 1000, fake_hash)
        self.assertEqual(
            self.rows(), [("admin", "admin", "pbkdf2_sha256$1000$salt$nueva", 1)]
        )


if __name__ == "__main__":
    unittest.main()
