"""
Reproducible build, security audit, and frozen smoke-test runner for SnipTalk.exe.
"""

import fnmatch
import os
from pathlib import Path
import subprocess
import sys
import tempfile

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def verify_dist_bundle(dist_dir: Path) -> None:
    """Verifies required binaries/assets are present and no secrets/tests leaked."""
    exe_path = dist_dir / "SnipTalk.exe"
    if not exe_path.is_file():
        raise RuntimeError(f"Missing executable: {exe_path}")

    rel_paths: list[str] = []
    basenames: list[str] = []
    for root, _, files in os.walk(dist_dir):
        for fname in files:
            full = Path(root) / fname
            rel = full.relative_to(dist_dir).as_posix()
            rel_paths.append(rel)
            basenames.append(fname)

            lower_name = fname.lower()
            parts = set(Path(rel).parts)
            if lower_name == ".env" or lower_name.startswith(".env."):
                raise RuntimeError(f"Forbidden secret file in bundle: {rel}")
            if lower_name == "secrets.dat" or lower_name.endswith(".log"):
                raise RuntimeError(f"Forbidden runtime state/log file in bundle: {rel}")
            if "tests" in parts or "scripts" in parts or lower_name.startswith("test_"):
                raise RuntimeError(f"Forbidden test/script file in bundle: {rel}")

    required_suffixes = [
        "assets/sniptalk.ico",
        "assets/sniptalk.png",
        "_sounddevice_data/portaudio-binaries/libportaudio64bit.dll",
        "certifi/cacert.pem",
        "PyQt6/Qt6/plugins/platforms/qwindows.dll",
        "PyQt6/Qt6/plugins/platforms/qoffscreen.dll",
        "PyQt6/Qt6/plugins/imageformats/qjpeg.dll",
    ]
    for suffix in required_suffixes:
        if not any(rel == suffix or rel.endswith("/" + suffix) for rel in rel_paths):
            raise RuntimeError(f"Missing required bundled asset/plugin: {suffix}")

    if not any(fnmatch.fnmatch(name.lower(), "primp*.pyd") for name in basenames):
        raise RuntimeError("Missing required bundled binary: primp*.pyd")


def run_frozen_smoke_test(dist_dir: Path) -> None:
    """Runs SnipTalk.exe --smoke-test in an isolated environment and verifies output."""
    exe_path = dist_dir / "SnipTalk.exe"
    with tempfile.TemporaryDirectory() as tmp_appdata:
        env = os.environ.copy()
        env.pop("GEMINI_API_KEY", None)
        env["LOCALAPPDATA"] = tmp_appdata

        proc = subprocess.run(
            [str(exe_path), "--smoke-test"],
            cwd=dist_dir,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
        combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
        if proc.returncode != 0 or "SNIPTALK_SMOKE_OK" not in combined:
            raise RuntimeError(
                f"Frozen smoke test failed (rc={proc.returncode}):\n{combined.strip()}"
            )


def main() -> None:
    print("[1/4] Running unit tests...")
    subprocess.run(
        [sys.executable, "-u", "-B", "-m", "unittest", "discover", "-s", "tests", "-v"],
        cwd=PROJECT_ROOT,
        check=True,
    )

    print("[2/4] Building SnipTalk.exe via PyInstaller...")
    subprocess.run(
        [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "SnipTalk.spec"],
        cwd=PROJECT_ROOT,
        check=True,
    )

    dist_dir = PROJECT_ROOT / "dist" / "SnipTalk"
    print("[3/4] Auditing dist/SnipTalk bundle...")
    verify_dist_bundle(dist_dir)

    print("[4/4] Running frozen SnipTalk.exe --smoke-test...")
    run_frozen_smoke_test(dist_dir)
    print(f"BUILD_OK: {dist_dir / 'SnipTalk.exe'}")


if __name__ == "__main__":
    main()
