"""
PyQt6 Main Window for SnipTalk Desktop Assistant.
Compact, clean, distraction-free desktop assistant with hardcoded Gemini 3.8 Live,
instant screen snipping (Ctrl+Shift+S), Spacebar barge-in, DuckDuckGo web search,
and full-duplex voice.
"""

import ctypes
import logging
import os
import re
import ssl
import sys
from PyQt6 import QtCore, QtGui, QtWidgets
from PyQt6.QtCore import Qt, pyqtSlot
from PyQt6.QtGui import QFont

from app_support import (
    APP_NAME,
    ApiKeyState,
    SingleInstanceGuard,
    clear_api_key,
    clear_registered_secrets,
    configure_logging,
    dpapi_decrypt,
    dpapi_encrypt,
    load_startup_api_key,
    read_env_file_key,
    redact_secrets,
    sanitize_api_key,
    save_api_key,
    shutdown_logging,
)
from snipping_tool import launch_snapshot_snipper
from gemini_live import GeminiLiveWorker, DEFAULT_MODEL

logger = logging.getLogger(__name__)

APP_USER_MODEL_ID = "SnipTalk.DesktopAssistant.1"
ICON_ICO_REL_PATH = os.path.join("assets", "sniptalk.ico")
ICON_PNG_REL_PATH = os.path.join("assets", "sniptalk.png")

_HTTP_AUTH_CODE_RE = re.compile(r"\b(?:401|403)\b")


def resource_path(relative_path: str) -> str:
    """Resolves asset paths in both source checkouts and PyInstaller _MEIPASS bundles."""
    base_dir = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base_dir, relative_path)


def set_windows_app_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Sets Windows AppUserModelID before QApplication creation for proper taskbar grouping/icon."""
    if sys.platform != "win32":
        return False
    windll = getattr(ctypes, "windll", None)
    if windll is None:
        return False
    try:
        func = windll.shell32.SetCurrentProcessExplicitAppUserModelID
        func.argtypes = [ctypes.c_wchar_p]
        func.restype = ctypes.c_long
        hr = func(app_id)
        if hr == 0:
            return True
        logger.warning("SetCurrentProcessExplicitAppUserModelID failed: HRESULT=%s", hr)
        return False
    except Exception as exc:
        logger.warning("Failed to set Windows AppUserModelID: %s", exc)
        return False


def _is_usable_icon(icon: QtGui.QIcon) -> bool:
    if icon.isNull():
        return False
    if QtGui.QGuiApplication.instance() is not None:
        return bool(icon.availableSizes()) and not icon.pixmap(32, 32).isNull()
    return True


def load_app_icon() -> QtGui.QIcon:
    """Loads the SnipTalk .ico asset with .png fallback, verifying decodability."""
    for rel_path in (ICON_ICO_REL_PATH, ICON_PNG_REL_PATH):
        path = resource_path(rel_path)
        if os.path.isfile(path):
            icon = QtGui.QIcon(path)
            if _is_usable_icon(icon):
                return icon
    logger.warning("SnipTalk icon asset not found or unreadable.")
    return QtGui.QIcon()


def _default_env_path() -> str:
    return os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")


def load_local_env(env_path: str | None = None):
    """Auto-loads GEMINI_API_KEY from .env into os.environ if unset (legacy helper)."""
    target = env_path or _default_env_path()
    key = read_env_file_key(target)
    if key and not os.environ.get("GEMINI_API_KEY"):
        os.environ["GEMINI_API_KEY"] = key


def save_local_env_key(key: str, value: str, env_path: str | None = None) -> None:
    """
    Non-destructively inserts or updates a key=value line in .env, preserving
    comments and unrelated environment variables.
    """
    clean_value = value.replace("\r", "").replace("\n", "").strip()
    target = env_path or _default_env_path()

    existing_lines: list[str] = []
    if os.path.exists(target):
        with open(target, "r", encoding="utf-8") as f:
            existing_lines = f.readlines()

    updated = False
    new_lines: list[str] = []
    for line in existing_lines:
        stripped = line.strip()
        if not updated and stripped and not stripped.startswith("#") and "=" in stripped:
            k, _ = stripped.split("=", 1)
            if k.strip() == key:
                new_lines.append(f"{key}={clean_value}\n")
                updated = True
                continue
        new_lines.append(line)

    if not updated:
        if new_lines and not new_lines[-1].endswith("\n"):
            new_lines[-1] = new_lines[-1] + "\n"
        new_lines.append(f"{key}={clean_value}\n")

    with open(target, "w", encoding="utf-8") as f:
        f.writelines(new_lines)


def format_friendly_error(message: str) -> tuple[str, str]:
    """Classifies raw worker errors into (category, user-friendly message) with secret redaction."""
    safe_msg = redact_secrets(message or "")
    lower = safe_msg.lower()

    if (
        "api key" in lower
        or "api_key" in lower
        or "unauthenticated" in lower
        or "permission_denied" in lower
        or _HTTP_AUTH_CODE_RE.search(lower)
    ):
        return (
            "auth",
            "Your Gemini API Key appears invalid or unauthorized.\n\n"
            "Click 'Change Key' to enter a valid API Key, then try again.",
        )

    if any(
        marker in lower
        for marker in (
            "audio device error",
            "audio output device error",
            "portaudioerror",
            "input device",
            "output device",
        )
    ):
        return (
            "audio",
            f"Microphone/Speaker issue detected:\n{safe_msg}\n\n"
            "Please check your audio device in Windows Settings and try again.",
        )

    if any(
        marker in lower
        for marker in ("connection lost", "connection closed", "timed out", "getaddrinfo")
    ):
        return (
            "network",
            "Could not stay connected to Gemini Live.\n\n"
            "Please check your internet connection and try again.",
        )

    return ("general", safe_msg)


class ApiKeyDialog(QtWidgets.QDialog):
    """Dark-themed modal dialog to enter or update the user's Gemini API key."""

    def __init__(self, parent: QtWidgets.QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(f"{APP_NAME} — Gemini API Key")
        self.setModal(True)
        self.setFixedWidth(360)
        self.setStyleSheet("""
            QDialog {
                background-color: #1e1e24;
            }
            QLabel {
                color: #ffffff;
                font-family: 'Segoe UI', sans-serif;
                font-size: 12px;
            }
            QLineEdit {
                background-color: #2b2b36;
                color: #ffffff;
                border: 1px solid #3f4454;
                border-radius: 6px;
                padding: 8px 10px;
                font-family: 'Segoe UI', sans-serif;
                font-size: 13px;
            }
            QLineEdit:focus {
                border: 1px solid #0098ff;
            }
            QCheckBox {
                color: #d0d4dc;
                font-family: 'Segoe UI', sans-serif;
                font-size: 12px;
                spacing: 6px;
            }
            QPushButton {
                font-family: 'Segoe UI', sans-serif;
                font-size: 12px;
                font-weight: bold;
                border-radius: 6px;
                padding: 7px 16px;
            }
        """)

        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)

        prompt_label = QtWidgets.QLabel("Enter your Gemini API Key (saved encrypted on this PC):")
        prompt_label.setWordWrap(True)
        layout.addWidget(prompt_label)

        hint_label = QtWidgets.QLabel("Get a key at aistudio.google.com/apikey")
        hint_label.setStyleSheet("color: #9aa0a6; font-size: 11px;")
        layout.addWidget(hint_label)

        self.key_input = QtWidgets.QLineEdit(self)
        self.key_input.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.key_input.setPlaceholderText("AIza...")
        layout.addWidget(self.key_input)

        self.show_checkbox = QtWidgets.QCheckBox("Show key", self)
        self.show_checkbox.toggled.connect(self._on_toggle_echo)
        layout.addWidget(self.show_checkbox)

        btn_row = QtWidgets.QHBoxLayout()
        btn_row.addStretch()

        self.btn_cancel = QtWidgets.QPushButton("Cancel", self)
        self.btn_cancel.setStyleSheet(
            "QPushButton { background-color: #424242; color: #ffffff; }"
            "QPushButton:hover { background-color: #555555; }"
        )
        self.btn_cancel.clicked.connect(self.reject)
        btn_row.addWidget(self.btn_cancel)

        self.btn_save = QtWidgets.QPushButton("Save", self)
        self.btn_save.setEnabled(False)
        self.btn_save.setDefault(True)
        self.btn_save.setStyleSheet(
            "QPushButton { background-color: #007acc; color: #ffffff; }"
            "QPushButton:hover { background-color: #0098ff; }"
            "QPushButton:disabled { background-color: #333d47; color: #66727d; }"
        )
        self.btn_save.clicked.connect(self.accept)
        btn_row.addWidget(self.btn_save)

        layout.addLayout(btn_row)

        self.key_input.textChanged.connect(self._on_text_changed)

    def _on_toggle_echo(self, checked: bool) -> None:
        mode = (
            QtWidgets.QLineEdit.EchoMode.Normal
            if checked
            else QtWidgets.QLineEdit.EchoMode.Password
        )
        self.key_input.setEchoMode(mode)

    def _on_text_changed(self, text: str) -> None:
        self.btn_save.setEnabled(bool(sanitize_api_key(text)))

    def api_key(self) -> str:
        return sanitize_api_key(self.key_input.text())


class MainWindow(QtWidgets.QMainWindow):
    def __init__(
        self,
        app_icon: QtGui.QIcon | None = None,
        enable_global_hotkey: bool = True,
        api_key_state: ApiKeyState | None = None,
        secrets_path: str | None = None,
    ):
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.setFixedSize(380, 326)
        icon = app_icon if app_icon is not None else load_app_icon()
        if not icon.isNull():
            self.setWindowIcon(icon)

        # Clean Dark Theme Styling
        self.setStyleSheet("""
            QMainWindow {
                background-color: #1e1e24;
            }
            QLabel {
                color: #ffffff;
                font-family: 'Segoe UI', sans-serif;
            }
            QPushButton {
                font-family: 'Segoe UI', sans-serif;
                font-size: 13px;
                font-weight: bold;
                border-radius: 8px;
                padding: 10px 16px;
            }
        """)

        self._secrets_path = secrets_path
        self._api_key_state = (
            api_key_state
            if api_key_state is not None
            else load_startup_api_key(secrets_path=secrets_path, allow_dev_env_fallback=False)
        )

        self.worker: GeminiLiveWorker | None = None
        self._retiring_workers: list[GeminiLiveWorker] = []
        self.hotkey_listener = None
        self.is_connected = False
        self.is_muted = False
        self.current_overlay = None
        self._snip_pending = False

        self._init_ui()
        if enable_global_hotkey:
            self._init_global_hotkey()

    def _init_ui(self):
        central_widget = QtWidgets.QWidget(self)
        self.setCentralWidget(central_widget)
        layout = QtWidgets.QVBoxLayout(central_widget)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(12)

        # Header Title
        self.title_label = QtWidgets.QLabel(APP_NAME)
        self.title_label.setFont(QFont("Segoe UI", 16, QFont.Weight.Bold))
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.title_label)

        # Status Badge
        status_container = QtWidgets.QHBoxLayout()
        status_container.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.status_dot = QtWidgets.QLabel("●")
        self.status_dot.setStyleSheet("color: #757575; font-size: 16px;")
        self.status_text = QtWidgets.QLabel("Disconnected")
        self.status_text.setStyleSheet("color: #aaaaaa; font-size: 13px; font-weight: bold;")

        status_container.addWidget(self.status_dot)
        status_container.addWidget(self.status_text)
        layout.addLayout(status_container)

        # Volume Meter Bar
        self.vu_meter = QtWidgets.QProgressBar()
        self.vu_meter.setFixedHeight(6)
        self.vu_meter.setTextVisible(False)
        self.vu_meter.setRange(0, 100)
        self.vu_meter.setValue(0)
        self.vu_meter.setStyleSheet("""
            QProgressBar {
                background-color: #2b2b36;
                border: none;
                border-radius: 3px;
            }
            QProgressBar::chunk {
                background-color: #00e676;
                border-radius: 3px;
            }
        """)
        layout.addWidget(self.vu_meter)

        layout.addSpacing(2)

        # Primary Action: Snip & Send Screen Button
        self.btn_snip = QtWidgets.QPushButton("✂  Snip & Send Screen (Ctrl+Shift+S)")
        self.btn_snip.setEnabled(False)
        self.btn_snip.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_snip.setStyleSheet("""
            QPushButton {
                background-color: #007acc;
                color: white;
            }
            QPushButton:hover {
                background-color: #0098ff;
            }
            QPushButton:disabled {
                background-color: #333d47;
                color: #66727d;
            }
        """)
        self.btn_snip.clicked.connect(self.trigger_snip)
        layout.addWidget(self.btn_snip)

        # Control Row: Connect & Mute
        ctrl_layout = QtWidgets.QHBoxLayout()
        ctrl_layout.setSpacing(10)

        self.btn_connect = QtWidgets.QPushButton("Start Call")
        self.btn_connect.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_connect.setStyleSheet("""
            QPushButton {
                background-color: #2e7d32;
                color: white;
            }
            QPushButton:hover {
                background-color: #388e3c;
            }
            QPushButton:disabled {
                background-color: #2d2d2d;
                color: #777777;
            }
        """)
        self.btn_connect.clicked.connect(self.toggle_connection)
        ctrl_layout.addWidget(self.btn_connect)

        self.btn_mute = QtWidgets.QPushButton("Mute Mic")
        self.btn_mute.setEnabled(False)
        self.btn_mute.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_mute.setStyleSheet("""
            QPushButton {
                background-color: #424242;
                color: white;
            }
            QPushButton:hover {
                background-color: #616161;
            }
            QPushButton:disabled {
                background-color: #2d2d2d;
                color: #555555;
            }
        """)
        self.btn_mute.clicked.connect(self.toggle_mute)
        ctrl_layout.addWidget(self.btn_mute)

        layout.addLayout(ctrl_layout)

        # API Key Management Row
        key_layout = QtWidgets.QHBoxLayout()
        key_layout.setSpacing(8)

        self.api_key_status_label = QtWidgets.QLabel("")
        self.api_key_status_label.setStyleSheet("color: #aaaaaa; font-size: 12px;")
        key_layout.addWidget(self.api_key_status_label)
        key_layout.addStretch()

        self.btn_change_key = QtWidgets.QPushButton("Change Key")
        self.btn_change_key.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_change_key.setStyleSheet("""
            QPushButton {
                background-color: #2f3542;
                color: #ffffff;
                font-size: 12px;
                padding: 6px 10px;
                border-radius: 6px;
            }
            QPushButton:hover {
                background-color: #3d4556;
            }
            QPushButton:disabled {
                background-color: #262932;
                color: #5d6370;
            }
        """)
        self.btn_change_key.clicked.connect(self.on_change_api_key)
        key_layout.addWidget(self.btn_change_key)

        self.btn_clear_key = QtWidgets.QPushButton("Clear Key")
        self.btn_clear_key.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.btn_clear_key.setStyleSheet("""
            QPushButton {
                background-color: #3a2d32;
                color: #ffffff;
                font-size: 12px;
                padding: 6px 10px;
                border-radius: 6px;
            }
            QPushButton:hover {
                background-color: #523942;
            }
            QPushButton:disabled {
                background-color: #262932;
                color: #5d6370;
            }
        """)
        self.btn_clear_key.clicked.connect(self.on_clear_api_key)
        key_layout.addWidget(self.btn_clear_key)

        layout.addLayout(key_layout)

        # Spacebar Shortcut for instant manual interruption
        self.space_shortcut = QtGui.QShortcut(QtGui.QKeySequence(Qt.Key.Key_Space), self)
        self.space_shortcut.activated.connect(self.on_space_pressed)

        # Footnote
        footnote = QtWidgets.QLabel("Press Spacebar to interrupt Gemini at any time.")
        footnote.setStyleSheet("color: #777777; font-size: 11px;")
        footnote.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(footnote)

        self._refresh_api_key_ui()

    def _refresh_api_key_ui(self) -> None:
        source_text = {
            "dpapi": ("API Key: Saved", "#81c784"),
            "dotenv": ("API Key: Dev (.env)", "#81c784"),
            "env": ("API Key: Env Var", "#81c784"),
            "none": ("API Key: Not Set", "#ffb74d"),
        }
        label_text, color = source_text.get(
            self._api_key_state.source, ("API Key: Not Set", "#ffb74d")
        )
        self.api_key_status_label.setText(label_text)
        self.api_key_status_label.setStyleSheet(f"color: {color}; font-size: 12px; font-weight: bold;")

        call_active = self.is_connected or (self.worker is not None)
        self.btn_change_key.setEnabled(not call_active)
        self.btn_clear_key.setEnabled(bool(self._api_key_state.key) and not call_active)

    def _build_dark_message_box(
        self,
        title: str,
        text: str,
        icon: QtWidgets.QMessageBox.Icon,
    ) -> QtWidgets.QMessageBox:
        msg_box = QtWidgets.QMessageBox(self)
        msg_box.setWindowTitle(title)
        msg_box.setIcon(icon)
        msg_box.setText(text)
        msg_box.setStyleSheet("""
            QMessageBox {
                background-color: #2b2b36;
            }
            QLabel {
                color: #ffffff !important;
                font-family: 'Segoe UI', sans-serif;
                font-size: 13px;
            }
            QPushButton {
                background-color: #3f51b5;
                color: #ffffff;
                font-weight: bold;
                border-radius: 6px;
                padding: 6px 20px;
                min-width: 70px;
            }
            QPushButton:hover {
                background-color: #5c6bc0;
            }
        """)
        return msg_box

    def _confirm_dark(self, title: str, text: str) -> bool:
        box = self._build_dark_message_box(title, text, QtWidgets.QMessageBox.Icon.Question)
        box.setStandardButtons(
            QtWidgets.QMessageBox.StandardButton.Yes | QtWidgets.QMessageBox.StandardButton.No
        )
        box.setDefaultButton(QtWidgets.QMessageBox.StandardButton.No)
        return box.exec() == QtWidgets.QMessageBox.StandardButton.Yes

    def _warn_dark(self, title: str, text: str) -> None:
        box = self._build_dark_message_box(title, text, QtWidgets.QMessageBox.Icon.Warning)
        box.exec()

    def _prompt_and_save_api_key(self) -> str:
        if self.isMinimized() or not self.isVisible():
            self._restore_window()

        dialog = ApiKeyDialog(self)
        if dialog.exec() != QtWidgets.QDialog.DialogCode.Accepted:
            return ""

        clean_key = dialog.api_key()
        if not clean_key:
            return ""

        try:
            save_api_key(clean_key, secrets_path=self._secrets_path)
        except Exception as exc:
            logger.warning("Failed to persist encrypted API key: %s", exc)
            self._warn_dark(
                f"{APP_NAME} — Save Error",
                "Could not save API Key securely to local storage.",
            )
            return ""

        self._api_key_state = ApiKeyState(clean_key, "dpapi")
        self._refresh_api_key_ui()
        return clean_key

    @pyqtSlot()
    def on_change_api_key(self):
        if self.is_connected or self.worker is not None:
            return
        self._prompt_and_save_api_key()

    @pyqtSlot()
    def on_clear_api_key(self):
        if self.is_connected or self.worker is not None or not self._api_key_state.key:
            return
        prompt = (
            "Remove the saved Gemini API Key from this PC?"
            if self._api_key_state.source == "dpapi"
            else "Clear the active Gemini API Key for this session?"
        )
        if not self._confirm_dark(f"{APP_NAME} — Clear API Key", prompt):
            return

        if self._api_key_state.source == "dpapi":
            clear_api_key(self._secrets_path)
        clear_registered_secrets()
        self._api_key_state = ApiKeyState("", "none")
        self._refresh_api_key_ui()

    def _init_global_hotkey(self):
        """Starts a background listener for global Ctrl+Shift+S shortcut."""
        try:
            from pynput import keyboard

            def on_activate():
                QtCore.QMetaObject.invokeMethod(
                    self, "trigger_snip", Qt.ConnectionType.QueuedConnection
                )

            self.hotkey_listener = keyboard.GlobalHotKeys({
                "<ctrl>+<shift>+s": on_activate
            })
            self.hotkey_listener.daemon = True
            self.hotkey_listener.start()
        except Exception as exc:
            self.hotkey_listener = None
            logger.warning("Global hotkey listener could not be started: %s", exc)

    def _reset_ui_disconnected(self, status_text: str):
        self.is_connected = False
        self.is_muted = False
        self.btn_connect.setEnabled(True)
        self.btn_connect.setText("Start Call")
        self.btn_connect.setStyleSheet("""
            QPushButton { background-color: #2e7d32; color: white; }
            QPushButton:hover { background-color: #388e3c; }
            QPushButton:disabled { background-color: #2d2d2d; color: #777777; }
        """)
        self.btn_snip.setEnabled(False)
        self.btn_mute.setEnabled(False)
        self.btn_mute.setText("Mute Mic")
        self.btn_mute.setStyleSheet("""
            QPushButton { background-color: #424242; color: white; }
            QPushButton:hover { background-color: #616161; }
            QPushButton:disabled { background-color: #2d2d2d; color: #555555; }
        """)
        self.vu_meter.setValue(0)
        self.on_status_changed(status_text)
        self._refresh_api_key_ui()

    @pyqtSlot()
    def _on_worker_finished(self):
        worker = self.sender()
        if isinstance(worker, GeminiLiveWorker):
            if worker in self._retiring_workers:
                self._retiring_workers.remove(worker)
            if self.worker is worker:
                self.worker = None
                self._reset_ui_disconnected("Disconnected")
            worker.deleteLater()

    def _retire_worker(self, worker: GeminiLiveWorker):
        worker.request_stop()
        if worker.isRunning():
            if worker not in self._retiring_workers:
                self._retiring_workers.append(worker)
            try:
                worker.finished.disconnect(self._on_worker_finished)
            except (TypeError, RuntimeError):
                pass
            worker.finished.connect(self._on_worker_finished)
            if not worker.isRunning():
                if worker in self._retiring_workers:
                    self._retiring_workers.remove(worker)
                worker.deleteLater()
        else:
            worker.deleteLater()

    @pyqtSlot()
    def toggle_connection(self):
        if not self.is_connected:
            if self.worker is not None:
                return
            api_key = self._api_key_state.key or self._prompt_and_save_api_key()
            if not api_key:
                return

            self.worker = GeminiLiveWorker(api_key, model_id=DEFAULT_MODEL)
            self.worker.status_changed.connect(self.on_status_changed)
            self.worker.gemini_speaking_state.connect(self.on_gemini_speaking)
            self.worker.error_occurred.connect(self.on_error)
            self.worker.audio_level.connect(self.on_audio_level)
            self.worker.finished.connect(self._on_worker_finished)
            self.worker.start()

            self.is_connected = True
            self.btn_connect.setText("End Call")
            self.btn_connect.setStyleSheet("""
                QPushButton { background-color: #c62828; color: white; }
                QPushButton:hover { background-color: #d32f2f; }
                QPushButton:disabled { background-color: #2d2d2d; color: #777777; }
            """)
            self.btn_snip.setEnabled(True)
            self.btn_mute.setEnabled(True)
            self.btn_mute.setText("Mute Mic")
            self.is_muted = False
            self._refresh_api_key_ui()
        else:
            worker = self.worker
            if worker is None:
                self._reset_ui_disconnected("Disconnected")
                return

            if worker.isRunning():
                self.is_connected = False
                self.btn_connect.setEnabled(False)
                self.btn_connect.setText("Disconnecting...")
                self.btn_snip.setEnabled(False)
                self.btn_mute.setEnabled(False)
                self.vu_meter.setValue(0)
                self.on_status_changed("Disconnecting...")
                self._refresh_api_key_ui()
                worker.request_stop()
                if not worker.isRunning():
                    self.worker = None
                    worker.deleteLater()
                    self._reset_ui_disconnected("Disconnected")
            else:
                self.worker = None
                worker.deleteLater()
                self._reset_ui_disconnected("Disconnected")

    @pyqtSlot()
    def toggle_mute(self):
        if not self.worker:
            return
        self.is_muted = not self.is_muted
        self.worker.set_muted(self.is_muted)
        if self.is_muted:
            self.btn_mute.setText("Unmute Mic")
            self.btn_mute.setStyleSheet("QPushButton { background-color: #e65100; color: white; }")
            self.vu_meter.setValue(0)
        else:
            self.btn_mute.setText("Mute Mic")
            self.btn_mute.setStyleSheet("""
                QPushButton { background-color: #424242; color: white; }
                QPushButton:hover { background-color: #616161; }
                QPushButton:disabled { background-color: #2d2d2d; color: #555555; }
            """)

    @pyqtSlot()
    def on_space_pressed(self):
        if self.is_connected and self.worker and self.worker.can_interrupt():
            self.worker.interrupt_gemini()

    @pyqtSlot()
    def trigger_snip(self):
        """Hides the assistant window first, then launches the full-screen snipper overlay."""
        if not self.is_connected or self.current_overlay or self._snip_pending:
            return

        self._snip_pending = True
        self.hide()
        QtCore.QTimer.singleShot(180, self._perform_snapshot_and_show_overlay)

    def _perform_snapshot_and_show_overlay(self):
        if not self.is_connected or self.current_overlay:
            self._snip_pending = False
            self._restore_window()
            return

        self.current_overlay = launch_snapshot_snipper(
            callback_on_snip=self.on_snip_ready,
            callback_on_cancel=self.on_snip_cancelled,
        )
        if self.current_overlay is None:
            self._snip_pending = False
            self._restore_window()

    def _restore_window(self):
        """Restores and brings the main window back into focus."""
        self.showNormal()
        self.activateWindow()
        self.raise_()

    @pyqtSlot()
    def activate_from_external_launch(self) -> None:
        """Handles single-instance relaunch activation without disrupting active snips or modals."""
        if self._snip_pending or self.current_overlay is not None:
            if self.current_overlay is not None:
                self.current_overlay.raise_()
            return
        self._restore_window()
        modal = QtWidgets.QApplication.activeModalWidget()
        if modal is not None:
            modal.raise_()
            modal.activateWindow()

    def on_snip_ready(self, jpeg_bytes: bytes):
        self._snip_pending = False
        self.current_overlay = None
        self._restore_window()
        if self.worker and self.is_connected:
            self.worker.send_image_snip(jpeg_bytes)

    def on_snip_cancelled(self):
        self._snip_pending = False
        self.current_overlay = None
        self._restore_window()

    @pyqtSlot(str)
    def on_status_changed(self, status: str):
        self.status_text.setText(status)
        if "Connected" in status:
            self.status_dot.setStyleSheet("color: #00e676; font-size: 16px;")
        elif "Speaking" in status:
            self.status_dot.setStyleSheet("color: #2979ff; font-size: 16px;")
        elif any(
            k in status
            for k in ("Connecting", "Analyzing", "Refreshing", "Searching", "Disconnecting")
        ):
            self.status_dot.setStyleSheet("color: #ffab00; font-size: 16px;")
        elif "Error" in status:
            self.status_dot.setStyleSheet("color: #ff1744; font-size: 16px;")
        else:
            self.status_dot.setStyleSheet("color: #757575; font-size: 16px;")

    @pyqtSlot(bool)
    def on_gemini_speaking(self, is_speaking: bool):
        # Status badge ownership lives exclusively in on_status_changed.
        _ = is_speaking

    @pyqtSlot(float)
    def on_audio_level(self, level: float):
        if not self.is_muted and self.is_connected:
            self.vu_meter.setValue(int(level * 100))

    @pyqtSlot(str)
    def on_error(self, message: str):
        safe_raw = redact_secrets(message)
        logger.error("Gemini Live Error: %s", safe_raw)

        worker = self.worker
        self.worker = None
        if worker is not None:
            self._retire_worker(worker)

        self._reset_ui_disconnected("Error")

        if self.isMinimized() or not self.isVisible():
            self._restore_window()

        category, friendly_text = format_friendly_error(safe_raw)
        msg_box = self._build_dark_message_box(
            f"{APP_NAME} Alert",
            friendly_text,
            QtWidgets.QMessageBox.Icon.Warning,
        )
        change_btn = None
        if category == "auth":
            change_btn = msg_box.addButton("Change Key", QtWidgets.QMessageBox.ButtonRole.ActionRole)
            msg_box.addButton(QtWidgets.QMessageBox.StandardButton.Close)
            msg_box.setDefaultButton(change_btn)
        msg_box.exec()

        if change_btn is not None and msg_box.clickedButton() is change_btn:
            self.on_change_api_key()

    def closeEvent(self, event):
        if self.hotkey_listener is not None:
            try:
                self.hotkey_listener.stop()
            except Exception as exc:
                logger.warning("Failed to stop hotkey listener: %s", exc)
            self.hotkey_listener = None

        if self.worker is not None:
            worker = self.worker
            try:
                worker.finished.connect(self._on_worker_finished)
            except (TypeError, RuntimeError):
                pass
            worker.stop(3000)
            if worker.isRunning():
                if worker not in self._retiring_workers:
                    self._retiring_workers.append(worker)
            else:
                worker.deleteLater()
            self.worker = None

        for worker in list(self._retiring_workers):
            try:
                worker.finished.connect(self._on_worker_finished)
            except (TypeError, RuntimeError):
                pass
            worker.stop(3000)
            if not worker.isRunning():
                if worker in self._retiring_workers:
                    self._retiring_workers.remove(worker)
                worker.deleteLater()

        event.accept()


def configure_frozen_ssl_certs() -> None:
    """Falls back to bundled certifi CA bundle in frozen builds only if OS CAs are empty."""
    if not getattr(sys, "frozen", False) or os.environ.get("SSL_CERT_FILE"):
        return
    try:
        if ssl.create_default_context().get_ca_certs():
            return
    except Exception:
        pass
    try:
        import certifi

        ca_path = certifi.where()
        if ca_path and os.path.isfile(ca_path):
            os.environ["SSL_CERT_FILE"] = ca_path
    except Exception as exc:
        logger.warning("Failed to configure certifi fallback: %s", exc)


def run_smoke_test() -> int:
    """Non-GUI runtime self-check used to validate the frozen PyInstaller bundle."""
    try:
        os.environ["QT_QPA_PLATFORM"] = os.environ.get("QT_QPA_PLATFORM") or "offscreen"
        _ = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

        icon = load_app_icon()
        if icon.isNull():
            raise RuntimeError("SnipTalk app icon failed to load.")

        pm = QtGui.QPixmap(16, 16)
        pm.fill(QtGui.QColor("#007acc"))
        byte_array = QtCore.QByteArray()
        buf = QtCore.QBuffer(byte_array)
        buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
        saved_ok = pm.save(buf, "JPEG", quality=90)
        buf.close()
        if not saved_ok or byte_array.size() == 0:
            raise RuntimeError("Qt JPEG imageformat plugin (qjpeg) failed.")

        from PyQt6.QtNetwork import QLocalServer, QLocalSocket  # noqa: F401
        from google import genai
        from google.genai import types
        import httpx  # noqa: F401
        import websockets  # noqa: F401
        from pynput import keyboard  # noqa: F401
        from ddgs import DDGS  # noqa: F401
        from ddgs.engines.bing import Bing  # noqa: F401
        import sounddevice as sd

        _ = types.LiveConnectConfig(response_modalities=["AUDIO"])
        _ = genai.Client
        pa_ver = sd.get_portaudio_version()
        if not pa_ver or pa_ver[0] <= 0:
            raise RuntimeError(f"Invalid PortAudio version: {pa_ver}")
        sd.query_devices()

        if sys.platform == "win32":
            if dpapi_decrypt(dpapi_encrypt(b"smoke")) != b"smoke":
                raise RuntimeError("DPAPI round-trip verification failed.")

        logger.info("SNIPTALK_SMOKE_OK")
        if sys.stdout is not None:
            print("SNIPTALK_SMOKE_OK")
            sys.stdout.flush()
        return 0
    except Exception as exc:
        logger.exception("SnipTalk smoke test failed: %s", exc)
        if sys.stderr is not None:
            print(f"SNIPTALK_SMOKE_FAIL: {exc}", file=sys.stderr)
            sys.stderr.flush()
        return 1


def main():
    configure_logging(enable_file=False)
    configure_frozen_ssl_certs()
    if "--smoke-test" in sys.argv[1:]:
        sys.exit(run_smoke_test())

    set_windows_app_id()
    app = QtWidgets.QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationDisplayName(APP_NAME)

    instance_guard = SingleInstanceGuard()
    if not instance_guard.try_acquire():
        logger.info("Another SnipTalk instance is already running; exiting.")
        sys.exit(0)

    configure_logging(enable_file=True)

    env_path = _default_env_path() if not getattr(sys, "frozen", False) else None
    key_state = load_startup_api_key(env_path=env_path)

    icon = load_app_icon()
    if not icon.isNull():
        app.setWindowIcon(icon)

    window = MainWindow(app_icon=icon, api_key_state=key_state)
    instance_guard.activate_requested.connect(window.activate_from_external_launch)
    app.aboutToQuit.connect(instance_guard.close)
    app.aboutToQuit.connect(shutdown_logging)
    window.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
