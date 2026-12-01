"""
Per-user Windows DPAPI secret storage, secret-redacting rotating file logging,
and mutex-backed single-instance guard for SnipTalk.
"""

from dataclasses import dataclass
import ctypes
from ctypes import wintypes
import getpass
import hashlib
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import sys
import tempfile
import threading
import time
from PyQt6 import QtCore
from PyQt6.QtNetwork import QLocalServer, QLocalSocket

APP_NAME = "SnipTalk"
DPAPI_ENTROPY = b"SnipTalk-DPAPI-v1"
CRYPTPROTECT_UI_FORBIDDEN = 0x01
ERROR_ALREADY_EXISTS = 183
MAX_SECRET_FILE_BYTES = 65_536
LOG_MAX_BYTES = 2 * 1024 * 1024
LOG_BACKUP_COUNT = 3

logger = logging.getLogger(__name__)

_ACTIVE_SECRET_LOCK = threading.Lock()
_ACTIVE_SECRETS: set[str] = set()
_DPAPI_LIBS: tuple | None = None
_KERNEL32_SYNC_LIB = None

_AI_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{16,}")
_QUERY_KEY_RE = re.compile(
    r"([?&](?:key|api_key|x-goog-api-key)=)[^&\s]+",
    flags=re.IGNORECASE,
)


@dataclass(frozen=True)
class ApiKeyState:
    key: str
    source: str  # "dpapi" | "env" | "dotenv" | "none"


def get_app_data_dir() -> str:
    """Returns the per-user writable application data directory for SnipTalk."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA", "").strip() or os.path.join(
            os.path.expanduser("~"), "AppData", "Local"
        )
    else:
        base = os.environ.get("XDG_DATA_HOME", "").strip() or os.path.join(
            os.path.expanduser("~"), ".local", "share"
        )
    return os.path.join(base, APP_NAME)


def get_secrets_path() -> str:
    return os.path.join(get_app_data_dir(), "secrets.dat")


def get_logs_dir() -> str:
    return os.path.join(get_app_data_dir(), "logs")


def sanitize_api_key(api_key: str) -> str:
    """Strips line breaks and surrounding whitespace from an API key."""
    return (api_key or "").replace("\r", "").replace("\n", "").strip()


def register_redacted_secret(secret: str) -> None:
    clean = sanitize_api_key(secret)
    if len(clean) >= 8:
        with _ACTIVE_SECRET_LOCK:
            _ACTIVE_SECRETS.add(clean)


def clear_registered_secrets() -> None:
    with _ACTIVE_SECRET_LOCK:
        _ACTIVE_SECRETS.clear()


def redact_secrets(text: str) -> str:
    """Masks registered API keys, Google AI key shapes, and URL key query params."""
    if not text:
        return text
    out = str(text)
    with _ACTIVE_SECRET_LOCK:
        secrets = sorted(_ACTIVE_SECRETS, key=len, reverse=True)
    for sec in secrets:
        if sec in out:
            out = out.replace(sec, "[REDACTED]")
    out = _AI_KEY_RE.sub("[REDACTED_KEY]", out)
    out = _QUERY_KEY_RE.sub(r"\1[REDACTED]", out)
    return out


class _SecretRedactingFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        try:
            rendered = record.getMessage()
        except Exception:
            rendered = str(record.msg)
        redacted = redact_secrets(rendered)
        if redacted != rendered or record.args:
            record.msg = redacted
            record.args = ()
        return True


def shutdown_logging() -> None:
    """Flushes, closes, and detaches SnipTalk-managed logging handlers."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        if getattr(handler, "_sniptalk_managed", False):
            root.removeHandler(handler)
            try:
                handler.flush()
            except Exception:
                pass
            try:
                handler.close()
            except Exception:
                pass


def configure_logging(
    logs_dir: str | None = None,
    level: int = logging.INFO,
    max_bytes: int = LOG_MAX_BYTES,
    backup_count: int = LOG_BACKUP_COUNT,
    enable_file: bool = True,
) -> logging.Logger:
    """
    Configures secret-redacting console (when stderr is available) and rotating
    file logging under %LOCALAPPDATA%\\SnipTalk\\logs\\sniptalk.log.
    """
    shutdown_logging()
    root = logging.getLogger()
    root.setLevel(level)

    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s")
    secret_filter = _SecretRedactingFilter()

    if sys.stderr is not None:
        stream_handler = logging.StreamHandler(sys.stderr)
        stream_handler.setFormatter(formatter)
        stream_handler.addFilter(secret_filter)
        stream_handler._sniptalk_managed = True  # type: ignore[attr-defined]
        root.addHandler(stream_handler)

    if enable_file:
        target_dir = logs_dir or get_logs_dir()
        try:
            os.makedirs(target_dir, exist_ok=True)
            log_path = os.path.join(target_dir, "sniptalk.log")
            file_handler = RotatingFileHandler(
                log_path,
                maxBytes=max_bytes,
                backupCount=backup_count,
                encoding="utf-8",
            )
            file_handler.setFormatter(formatter)
            file_handler.addFilter(secret_filter)
            file_handler._sniptalk_managed = True  # type: ignore[attr-defined]
            root.addHandler(file_handler)
        except OSError as exc:
            logger.warning("Could not initialize rotating file log in %s: %s", target_dir, exc)

    logging.getLogger("primp").setLevel(logging.WARNING)
    logging.getLogger("ddgs").setLevel(logging.WARNING)
    return root


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_ubyte)),
    ]


def _get_dpapi_libs():
    global _DPAPI_LIBS
    if sys.platform != "win32":
        raise RuntimeError("Windows DPAPI is unavailable on this platform.")
    if _DPAPI_LIBS is not None:
        return _DPAPI_LIBS

    crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DATA_BLOB),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DATA_BLOB),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DATA_BLOB),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL

    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    _DPAPI_LIBS = (crypt32, kernel32)
    return _DPAPI_LIBS


def _bytes_to_blob(data: bytes) -> tuple[_DATA_BLOB, ctypes.Array | None]:
    if not data:
        return _DATA_BLOB(0, None), None
    buf = ctypes.create_string_buffer(data, len(data))
    ptr = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    return _DATA_BLOB(len(data), ptr), buf


def _zero_buffer(buf: ctypes.Array | None) -> None:
    if buf is not None:
        ctypes.memset(buf, 0, len(buf))


def dpapi_encrypt(plaintext: bytes, entropy: bytes = DPAPI_ENTROPY) -> bytes:
    """Encrypts bytes using Windows DPAPI (per current Windows user)."""
    if not plaintext:
        raise ValueError("Plaintext cannot be empty.")
    crypt32, kernel32 = _get_dpapi_libs()

    in_blob, in_buf = _bytes_to_blob(plaintext)
    ent_blob, ent_buf = _bytes_to_blob(entropy)
    ent_ptr = ctypes.byref(ent_blob) if ent_buf is not None else None
    out_blob = _DATA_BLOB()

    try:
        ok = crypt32.CryptProtectData(
            ctypes.byref(in_blob),
            None,
            ent_ptr,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        if out_blob.cbData > 0 and out_blob.pbData:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return b""
    finally:
        _zero_buffer(in_buf)
        _zero_buffer(ent_buf)
        if out_blob.pbData:
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def dpapi_decrypt(ciphertext: bytes, entropy: bytes = DPAPI_ENTROPY) -> bytes:
    """Decrypts DPAPI-protected bytes for the current Windows user."""
    if not ciphertext:
        raise ValueError("Ciphertext cannot be empty.")
    crypt32, kernel32 = _get_dpapi_libs()

    in_blob, in_buf = _bytes_to_blob(ciphertext)
    ent_blob, ent_buf = _bytes_to_blob(entropy)
    ent_ptr = ctypes.byref(ent_blob) if ent_buf is not None else None
    out_blob = _DATA_BLOB()

    try:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(in_blob),
            None,
            ent_ptr,
            None,
            None,
            CRYPTPROTECT_UI_FORBIDDEN,
            ctypes.byref(out_blob),
        )
        if not ok:
            raise ctypes.WinError(ctypes.get_last_error())
        if out_blob.cbData > 0 and out_blob.pbData:
            return ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return b""
    finally:
        _zero_buffer(in_buf)
        _zero_buffer(ent_buf)
        if out_blob.pbData:
            if out_blob.cbData > 0:
                ctypes.memset(out_blob.pbData, 0, out_blob.cbData)
            kernel32.LocalFree(ctypes.cast(out_blob.pbData, wintypes.HLOCAL))


def save_api_key(api_key: str, secrets_path: str | None = None) -> str:
    """Atomically writes a DPAPI-encrypted JSON payload containing the Gemini API key."""
    clean = sanitize_api_key(api_key)
    if not clean:
        raise ValueError("API key cannot be empty.")

    target = secrets_path or get_secrets_path()
    parent = os.path.dirname(os.path.abspath(target))
    os.makedirs(parent, exist_ok=True)

    payload_bytes = json.dumps({"gemini_api_key": clean}).encode("utf-8")
    encrypted = dpapi_encrypt(payload_bytes)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=parent,
            prefix="secrets_",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(encrypted)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass

    register_redacted_secret(clean)
    return target


def read_dpapi_api_key(secrets_path: str | None = None) -> str:
    """Reads and decrypts the stored Gemini API key, returning '' if absent or unreadable."""
    target = secrets_path or get_secrets_path()
    if not os.path.isfile(target):
        return ""

    try:
        with open(target, "rb") as f:
            raw = f.read(MAX_SECRET_FILE_BYTES + 1)
        if not raw or len(raw) > MAX_SECRET_FILE_BYTES:
            logger.warning("Stored secret file at %s has invalid size; ignoring.", target)
            return ""
        decrypted = dpapi_decrypt(raw)
        data = json.loads(decrypted.decode("utf-8"))
        if not isinstance(data, dict):
            logger.warning("Stored secret file at %s has invalid format; ignoring.", target)
            return ""
        clean = sanitize_api_key(str(data.get("gemini_api_key", "")))
        if clean:
            register_redacted_secret(clean)
        return clean
    except (OSError, RuntimeError, ValueError, TypeError, AttributeError):
        logger.warning("Could not decrypt stored API key at %s; user will be prompted again.", target)
        return ""


def clear_api_key(secrets_path: str | None = None) -> bool:
    """Deletes the DPAPI secret file if present. Returns True if removed."""
    target = secrets_path or get_secrets_path()
    try:
        if os.path.isfile(target):
            os.remove(target)
            return True
        return False
    except OSError as exc:
        logger.warning("Failed to remove stored API key at %s: %s", target, exc)
        return False


def read_env_file_key(env_path: str) -> str:
    """Reads GEMINI_API_KEY from a .env file without mutating os.environ."""
    if not env_path or not os.path.isfile(env_path):
        return ""
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for line in f:
                stripped = line.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    k, v = stripped.split("=", 1)
                    if k.strip() == "GEMINI_API_KEY":
                        return sanitize_api_key(v.strip().strip("'\""))
    except (OSError, UnicodeDecodeError) as exc:
        logger.warning("Failed to read .env file %s: %s", env_path, exc)
    return ""


def load_startup_api_key(
    secrets_path: str | None = None,
    env_path: str | None = None,
    allow_dev_env_fallback: bool | None = None,
) -> ApiKeyState:
    """
    Resolves startup API key with precedence dpapi > env > dev .env without mutating os.environ.
    """
    dpapi_key = read_dpapi_api_key(secrets_path)
    if dpapi_key:
        return ApiKeyState(dpapi_key, "dpapi")

    env_key = sanitize_api_key(os.environ.get("GEMINI_API_KEY", ""))
    if env_key:
        register_redacted_secret(env_key)
        return ApiKeyState(env_key, "env")

    use_dotenv = (not getattr(sys, "frozen", False)) if allow_dev_env_fallback is None else bool(allow_dev_env_fallback)
    if use_dotenv and env_path:
        dotenv_key = read_env_file_key(env_path)
        if dotenv_key:
            register_redacted_secret(dotenv_key)
            return ApiKeyState(dotenv_key, "dotenv")

    return ApiKeyState("", "none")


def _get_kernel32_sync_lib():
    global _KERNEL32_SYNC_LIB
    if _KERNEL32_SYNC_LIB is not None:
        return _KERNEL32_SYNC_LIB
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = wintypes.HANDLE
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL
    _KERNEL32_SYNC_LIB = kernel32
    return _KERNEL32_SYNC_LIB


def make_instance_server_name() -> str:
    try:
        user = os.environ.get("USERNAME") or getpass.getuser()
    except Exception:
        user = "default"
    digest = hashlib.sha256(f"{APP_NAME}:{user.lower()}".encode("utf-8")).hexdigest()[:16]
    return f"SnipTalk-SingleInstance-{digest}"


class SingleInstanceGuard(QtCore.QObject):
    """
    Kernel-mutex/lockfile + QLocalServer guard ensuring only one SnipTalk
    instance runs per user session and raising the active window on relaunch.
    """

    activate_requested = QtCore.pyqtSignal()

    def __init__(self, server_name: str | None = None, parent: QtCore.QObject | None = None):
        super().__init__(parent)
        self.server_name = server_name or make_instance_server_name()
        self._server: QLocalServer | None = None
        self._mutex_handle: int | None = None
        self._lock_file: QtCore.QLockFile | None = None

    def _acquire_os_lock(self) -> bool:
        if sys.platform == "win32":
            try:
                kernel32 = _get_kernel32_sync_lib()
                handle = kernel32.CreateMutexW(None, False, f"Local\\{self.server_name}")
                last_err = ctypes.get_last_error()
                if handle:
                    if last_err == ERROR_ALREADY_EXISTS:
                        kernel32.CloseHandle(handle)
                        return False
                    self._mutex_handle = int(handle)
                    return True
                logger.warning("CreateMutexW failed (err=%s); failing open.", last_err)
                return True
            except Exception as exc:
                logger.warning("Single-instance mutex check failed (%s); failing open.", exc)
                return True

        lock_path = os.path.join(tempfile.gettempdir(), f"{self.server_name}.lock")
        lock = QtCore.QLockFile(lock_path)
        lock.setStaleLockTime(0)
        if lock.tryLock(0):
            self._lock_file = lock
            return True
        if lock.error() == QtCore.QLockFile.LockError.LockFailedError:
            return False
        logger.warning("Single-instance lock error (%s); failing open.", lock.error())
        return True

    def _notify_existing_instance(self) -> None:
        for attempt in range(3):
            sock = QLocalSocket()
            sock.connectToServer(self.server_name)
            if sock.waitForConnected(250):
                sock.write(b"SHOW\n")
                sock.waitForBytesWritten(250)
                sock.disconnectFromServer()
                sock.deleteLater()
                return
            sock.deleteLater()
            if attempt < 2:
                time.sleep(0.1)

    def try_acquire(self) -> bool:
        if not self._acquire_os_lock():
            self._notify_existing_instance()
            return False

        QLocalServer.removeServer(self.server_name)
        server = QLocalServer(self)
        if not server.listen(self.server_name):
            logger.warning("SingleInstanceGuard could not listen on %s: %s", self.server_name, server.errorString())
            server.deleteLater()
            return True

        server.newConnection.connect(self._on_new_connection)
        self._server = server
        return True

    def _on_new_connection(self) -> None:
        if self._server is None:
            return
        should_activate = False
        while self._server.hasPendingConnections():
            client = self._server.nextPendingConnection()
            if client is not None:
                client.waitForReadyRead(50)
                _ = bytes(client.readAll())
                client.close()
                client.deleteLater()
                should_activate = True
        if should_activate:
            self.activate_requested.emit()

    def close(self) -> None:
        if self._server is not None:
            try:
                self._server.close()
                self._server.deleteLater()
            except Exception:
                pass
            self._server = None
            QLocalServer.removeServer(self.server_name)

        if self._lock_file is not None:
            try:
                self._lock_file.unlock()
            except Exception:
                pass
            self._lock_file = None

        if self._mutex_handle is not None and sys.platform == "win32":
            try:
                _get_kernel32_sync_lib().CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None
