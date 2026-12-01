import os
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt6 import QtGui, QtWidgets

from app_support import ApiKeyState, clear_registered_secrets, read_dpapi_api_key, save_api_key
import main
from main import (
    APP_NAME,
    APP_USER_MODEL_ID,
    ApiKeyDialog,
    MainWindow,
    configure_frozen_ssl_certs,
    format_friendly_error,
    load_app_icon,
    load_local_env,
    resource_path,
    run_smoke_test,
    save_local_env_key,
    set_windows_app_id,
)


_APP = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])


class TestMainHelpers(unittest.TestCase):
    def tearDown(self):
        clear_registered_secrets()

    def test_save_local_env_key_preserves_comments_and_other_keys(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("# Keep this comment\n# GEMINI_API_KEY=commented\nOTHER_VAR=hello")  # no trailing newline

            save_local_env_key("GEMINI_API_KEY", "abc123\r\nmalicious", env_path=env_path)

            with open(env_path, "r", encoding="utf-8") as f:
                content = f.read()

            self.assertIn("# Keep this comment\n", content)
            self.assertIn("# GEMINI_API_KEY=commented\n", content)
            self.assertIn("OTHER_VAR=hello\n", content)
            self.assertIn("GEMINI_API_KEY=abc123malicious\n", content)

            # Updating existing key replaces in-place without duplicating
            save_local_env_key("GEMINI_API_KEY", "new_key_456", env_path=env_path)
            with open(env_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

            active_key_lines = [l for l in lines if l.startswith("GEMINI_API_KEY=")]
            self.assertEqual(active_key_lines, ["GEMINI_API_KEY=new_key_456\n"])

    def test_load_local_env_reads_key_when_unset(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = os.path.join(tmpdir, ".env")
            with open(env_path, "w", encoding="utf-8") as f:
                f.write("# GEMINI_API_KEY=ignored\nGEMINI_API_KEY='loaded_secret'\n")

            old = os.environ.pop("GEMINI_API_KEY", None)
            try:
                load_local_env(env_path=env_path)
                self.assertEqual(os.environ.get("GEMINI_API_KEY"), "loaded_secret")
            finally:
                if old is not None:
                    os.environ["GEMINI_API_KEY"] = old
                else:
                    os.environ.pop("GEMINI_API_KEY", None)

    def test_resource_path_uses_meipass_when_present(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with patch.object(sys, "_MEIPASS", tmpdir, create=True):
                resolved = resource_path(os.path.join("assets", "sniptalk.ico"))
            self.assertEqual(resolved, os.path.join(tmpdir, "assets", "sniptalk.ico"))

    def test_set_windows_app_id_handles_non_win32_and_win32_call(self):
        with patch.object(sys, "platform", "linux"):
            self.assertFalse(set_windows_app_id())

        fake_func = MagicMock(return_value=0)
        fake_windll = SimpleNamespace(
            shell32=SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=fake_func)
        )
        with patch.object(sys, "platform", "win32"), patch.object(
            main.ctypes, "windll", fake_windll, create=True
        ):
            self.assertTrue(set_windows_app_id())
            fake_func.assert_called_once_with(APP_USER_MODEL_ID)

        fake_func_fail = MagicMock(return_value=-2147467259)
        fake_windll_fail = SimpleNamespace(
            shell32=SimpleNamespace(SetCurrentProcessExplicitAppUserModelID=fake_func_fail)
        )
        with patch.object(sys, "platform", "win32"), patch.object(
            main.ctypes, "windll", fake_windll_fail, create=True
        ):
            self.assertFalse(set_windows_app_id())

    def test_load_app_icon_prefers_ico_and_falls_back_when_ico_missing_or_corrupt(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            assets_dir = os.path.join(tmpdir, "assets")
            os.makedirs(assets_dir, exist_ok=True)
            ico_path = os.path.join(assets_dir, "sniptalk.ico")
            png_path = os.path.join(assets_dir, "sniptalk.png")

            pm = QtGui.QPixmap(16, 16)
            pm.fill(QtGui.QColor("#007acc"))
            self.assertTrue(pm.save(png_path, "PNG"))

            with patch.object(main, "resource_path", side_effect=lambda rel: os.path.join(tmpdir, rel)):
                icon_from_png = load_app_icon()
                self.assertFalse(icon_from_png.isNull())
                self.assertFalse(icon_from_png.pixmap(16, 16).isNull())

                with open(ico_path, "wb") as f:
                    f.write(b"not-a-valid-ico")
                icon_corrupt_fallback = load_app_icon()
                self.assertFalse(icon_corrupt_fallback.isNull())
                self.assertFalse(icon_corrupt_fallback.pixmap(16, 16).isNull())

                os.remove(ico_path)
                os.remove(png_path)
                icon_missing = load_app_icon()
                self.assertTrue(icon_missing.isNull())

    def test_main_window_branding_and_icon(self):
        pm = QtGui.QPixmap(32, 32)
        pm.fill(QtGui.QColor("#0098ff"))
        test_icon = QtGui.QIcon(pm)

        with tempfile.TemporaryDirectory() as tmpdir:
            secrets_path = os.path.join(tmpdir, "secrets.dat")
            window = MainWindow(
                app_icon=test_icon,
                enable_global_hotkey=False,
                api_key_state=ApiKeyState("", "none"),
                secrets_path=secrets_path,
            )
            self.addCleanup(window.close)
            self.assertEqual(window.windowTitle(), APP_NAME)
            self.assertEqual(window.title_label.text(), APP_NAME)
            self.assertFalse(window.windowIcon().isNull())
            self.assertEqual(window.api_key_status_label.text(), "API Key: Not Set")
            self.assertFalse(window.btn_clear_key.isEnabled())

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI requires Windows")
    def test_main_window_api_key_status_change_and_clear(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            secrets_path = os.path.join(tmpdir, "secrets.dat")
            window = MainWindow(
                app_icon=QtGui.QIcon(),
                enable_global_hotkey=False,
                api_key_state=ApiKeyState("", "none"),
                secrets_path=secrets_path,
            )
            self.addCleanup(window.close)

            fake_dialog = MagicMock(spec=ApiKeyDialog)
            fake_dialog.exec.return_value = QtWidgets.QDialog.DialogCode.Accepted
            fake_dialog.api_key.return_value = "AIzaSyFreshUserKey987654321"

            with patch.object(main, "ApiKeyDialog", return_value=fake_dialog):
                window.on_change_api_key()

            self.assertEqual(window.api_key_status_label.text(), "API Key: Saved")
            self.assertTrue(window.btn_clear_key.isEnabled())
            self.assertEqual(read_dpapi_api_key(secrets_path), "AIzaSyFreshUserKey987654321")

            with patch.object(window, "_confirm_dark", return_value=True):
                window.on_clear_api_key()

            self.assertEqual(window.api_key_status_label.text(), "API Key: Not Set")
            self.assertFalse(window.btn_clear_key.isEnabled())
            self.assertEqual(read_dpapi_api_key(secrets_path), "")

    def test_format_friendly_error_categories_and_redaction(self):
        cat, msg = format_friendly_error(
            "Connection lost after 5 attempts: HTTP 401 Unauthorized?key=AIzaSySecretKeyABCDEFGH1234"
        )
        self.assertEqual(cat, "auth")
        self.assertIn("Change Key", msg)
        self.assertNotIn("AIzaSySecretKeyABCDEFGH1234", msg)

        cat_audio, msg_audio = format_friendly_error("Audio output device error: error -1401")
        self.assertEqual(cat_audio, "audio")
        self.assertIn("Microphone/Speaker", msg_audio)

        cat_net, msg_net = format_friendly_error("Connection lost after 5 attempts: timed out")
        self.assertEqual(cat_net, "network")
        self.assertIn("internet connection", msg_net)

    def test_activate_from_external_launch_skips_restore_while_snipping(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            window = MainWindow(
                app_icon=QtGui.QIcon(),
                enable_global_hotkey=False,
                api_key_state=ApiKeyState("", "none"),
                secrets_path=os.path.join(tmpdir, "secrets.dat"),
            )
            self.addCleanup(window.close)
            window._snip_pending = True

            with patch.object(window, "_restore_window") as restore_mock:
                window.activate_from_external_launch()
                restore_mock.assert_not_called()

            window._snip_pending = False
            with patch.object(window, "_restore_window") as restore_mock:
                window.activate_from_external_launch()
                restore_mock.assert_called_once()

    def test_configure_frozen_ssl_certs(self):
        # 1. Non-frozen no-op
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SSL_CERT_FILE", None)
            configure_frozen_ssl_certs()
            self.assertNotIn("SSL_CERT_FILE", os.environ)

        # 2. Frozen with empty OS CAs sets SSL_CERT_FILE from certifi
        with tempfile.NamedTemporaryFile(delete=False) as tf:
            fake_ca = tf.name
        self.addCleanup(lambda: os.path.exists(fake_ca) and os.remove(fake_ca))

        fake_ctx = MagicMock()
        fake_ctx.get_ca_certs.return_value = []
        with patch.object(sys, "frozen", True, create=True), patch.dict(
            os.environ, {}, clear=False
        ), patch("main.ssl.create_default_context", return_value=fake_ctx), patch(
            "certifi.where", return_value=fake_ca
        ):
            os.environ.pop("SSL_CERT_FILE", None)
            configure_frozen_ssl_certs()
            self.assertEqual(os.environ.get("SSL_CERT_FILE"), fake_ca)

        # 3. Frozen with non-empty OS CAs or pre-existing SSL_CERT_FILE preserves state
        fake_ctx_populated = MagicMock()
        fake_ctx_populated.get_ca_certs.return_value = [{"subject": ()}]
        with patch.object(sys, "frozen", True, create=True), patch.dict(
            os.environ, {}, clear=False
        ), patch("main.ssl.create_default_context", return_value=fake_ctx_populated):
            os.environ.pop("SSL_CERT_FILE", None)
            configure_frozen_ssl_certs()
            self.assertNotIn("SSL_CERT_FILE", os.environ)

        with patch.object(sys, "frozen", True, create=True), patch.dict(
            os.environ, {"SSL_CERT_FILE": "custom.pem"}, clear=False
        ):
            configure_frozen_ssl_certs()
            self.assertEqual(os.environ.get("SSL_CERT_FILE"), "custom.pem")

    def test_run_smoke_test_succeeds(self):
        with patch.dict(os.environ, {}, clear=False):
            self.assertEqual(run_smoke_test(), 0)


if __name__ == "__main__":
    unittest.main()
