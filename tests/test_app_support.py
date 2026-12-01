import logging
import os
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtWidgets

import app_support
from app_support import (
    ApiKeyState,
    SingleInstanceGuard,
    clear_api_key,
    clear_registered_secrets,
    configure_logging,
    dpapi_decrypt,
    dpapi_encrypt,
    load_startup_api_key,
    read_dpapi_api_key,
    redact_secrets,
    save_api_key,
    shutdown_logging,
)


_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class TestAppSupport(unittest.TestCase):
    def tearDown(self):
        clear_registered_secrets()
        shutdown_logging()

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI requires Windows")
    def test_dpapi_save_read_clear_and_corrupt_fallback(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            secrets_path = os.path.join(tmpdir, "secrets.dat")
            saved_path = save_api_key("  AIzaSyTestSecretKey12345678\r\n ", secrets_path=secrets_path)
            self.assertEqual(saved_path, secrets_path)
            self.assertTrue(os.path.isfile(secrets_path))

            with open(secrets_path, "rb") as f:
                raw_blob = f.read()
            self.assertNotIn(b"AIzaSyTestSecretKey12345678", raw_blob)

            self.assertEqual(read_dpapi_api_key(secrets_path), "AIzaSyTestSecretKey12345678")

            # Corrupt blob degrades safely to empty string
            with open(secrets_path, "wb") as f:
                f.write(b"corrupted-not-dpapi")
            self.assertEqual(read_dpapi_api_key(secrets_path), "")

            # Clear removes file cleanly
            self.assertTrue(clear_api_key(secrets_path))
            self.assertFalse(os.path.exists(secrets_path))
            self.assertFalse(clear_api_key(secrets_path))

    def test_dpapi_rejects_non_windows_and_empty_inputs(self):
        with patch.object(sys, "platform", "linux"):
            with self.assertRaises(RuntimeError):
                dpapi_encrypt(b"secret")
            with self.assertRaises(RuntimeError):
                dpapi_decrypt(b"cipher")

        with self.assertRaises(ValueError):
            save_api_key("   \n ")

    def test_load_startup_api_key_precedence_and_frozen_skips_dotenv(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            secrets_path = os.path.join(tmpdir, "secrets.dat")
            env_path = os.path.join(tmpdir, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("GEMINI_API_KEY=dotenv_key_99999\n")

            old_env = os.environ.pop("GEMINI_API_KEY", None)
            try:
                # 1. Dev fallback reads .env without mutating os.environ
                state = load_startup_api_key(
                    secrets_path=secrets_path,
                    env_path=env_path,
                    allow_dev_env_fallback=True,
                )
                self.assertEqual(state, ApiKeyState("dotenv_key_99999", "dotenv"))
                self.assertIsNone(os.environ.get("GEMINI_API_KEY"))

                # 2. allow_dev_env_fallback=False suppresses .env even when not frozen
                state_disabled = load_startup_api_key(
                    secrets_path=secrets_path,
                    env_path=env_path,
                    allow_dev_env_fallback=False,
                )
                self.assertEqual(state_disabled, ApiKeyState("", "none"))

                # 3. Frozen executable skips .env even when allow_dev_env_fallback=None
                with patch.object(sys, "frozen", True, create=True):
                    state_frozen = load_startup_api_key(
                        secrets_path=secrets_path,
                        env_path=env_path,
                    )
                self.assertEqual(state_frozen, ApiKeyState("", "none"))

                # 4. Env var wins over .env
                os.environ["GEMINI_API_KEY"] = "env_key_55555"
                state_env = load_startup_api_key(
                    secrets_path=secrets_path,
                    env_path=env_path,
                    allow_dev_env_fallback=True,
                )
                self.assertEqual(state_env, ApiKeyState("env_key_55555", "env"))

                # 5. DPAPI wins over ambient env var
                if sys.platform == "win32":
                    save_api_key("dpapi_key_11111", secrets_path=secrets_path)
                    state_dpapi = load_startup_api_key(
                        secrets_path=secrets_path,
                        env_path=env_path,
                        allow_dev_env_fallback=True,
                    )
                    self.assertEqual(state_dpapi, ApiKeyState("dpapi_key_11111", "dpapi"))
            finally:
                if old_env is not None:
                    os.environ["GEMINI_API_KEY"] = old_env
                else:
                    os.environ.pop("GEMINI_API_KEY", None)

    def test_configure_logging_rotates_redacts_and_handles_none_stderr(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(sys, "stderr", None):
                configure_logging(
                    logs_dir=tmpdir,
                    level=logging.INFO,
                    max_bytes=250,
                    backup_count=2,
                    enable_file=True,
                )
                test_logger = logging.getLogger("sniptalk.test")
                for idx in range(12):
                    test_logger.info(
                        "Attempt %d failed url=https://example.com?key=AIzaSyDummySecret1234567890",
                        idx,
                    )
                shutdown_logging()

            log_files = sorted(os.listdir(tmpdir))
            self.assertIn("sniptalk.log", log_files)
            self.assertTrue(any(name.startswith("sniptalk.log.") for name in log_files))

            with open(os.path.join(tmpdir, "sniptalk.log"), "r", encoding="utf-8") as f:
                contents = f.read()
            self.assertNotIn("AIzaSyDummySecret1234567890", contents)
            self.assertIn("[REDACTED", contents)

        self.assertEqual(
            redact_secrets("https://generativelanguage.googleapis.com?key=secret_token_abc"),
            "https://generativelanguage.googleapis.com?key=[REDACTED]",
        )

    def test_single_instance_guard_blocks_second_and_emits_activate(self):
        server_name = f"SnipTalk-Test-{os.getpid()}-{time.monotonic_ns()}"
        primary = SingleInstanceGuard(server_name=server_name)
        secondary = SingleInstanceGuard(server_name=server_name)
        self.addCleanup(secondary.close)
        self.addCleanup(primary.close)

        activated = []
        primary.activate_requested.connect(lambda: activated.append(True))

        self.assertTrue(primary.try_acquire())
        self.assertFalse(secondary.try_acquire())

        deadline = time.monotonic() + 2.0
        while not activated and time.monotonic() < deadline:
            _APP.processEvents()
            time.sleep(0.02)

        self.assertEqual(activated, [True])


if __name__ == "__main__":
    unittest.main()
