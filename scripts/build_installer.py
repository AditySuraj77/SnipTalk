"""
Reproducible Inno Setup 6 installer builder and verifier for SnipTalk.
"""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys

PROJECT_ROOT = Path(__file__).resolve().parent.parent
APP_VERSION = "1.0.0"


def find_iscc() -> Path:
    """Locates Inno Setup 6 compiler (ISCC.exe) on PATH or standard install directories."""
    for name in ("ISCC", "iscc"):
        found = shutil.which(name)
        if found:
            candidate = Path(found)
            if candidate.is_file():
                return candidate

    candidates: list[Path] = []
    pf86 = os.environ.get("ProgramFiles(x86)", "").strip()
    if pf86:
        candidates.append(Path(pf86) / "Inno Setup 6" / "ISCC.exe")

    pf = os.environ.get("ProgramFiles", "").strip()
    if pf:
        candidates.append(Path(pf) / "Inno Setup 6" / "ISCC.exe")

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Inno Setup 6" / "ISCC.exe")

    for candidate in candidates:
        if candidate.is_file():
            return candidate

    raise FileNotFoundError(
        "Inno Setup 6 (ISCC.exe) not found. Install via: "
        "winget install --id JRSoftware.InnoSetup --exact"
    )


def verify_setup_exe(setup_path: Path) -> str:
    """Verifies the compiled installer PE executable and returns its lowercase SHA256."""
    if not setup_path.is_file():
        raise RuntimeError(f"Missing installer executable: {setup_path}")
    size = setup_path.stat().st_size
    if size <= 1_000_000:
        raise RuntimeError(f"Installer executable unexpectedly small ({size} bytes): {setup_path}")
    with open(setup_path, "rb") as f:
        header = f.read(2)
        if header != b"MZ":
            raise RuntimeError(f"Invalid PE header ({header!r}) in {setup_path}")
        f.seek(0)
        digest = hashlib.sha256()
        while chunk := f.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def main() -> None:
    scripts_dir = str(Path(__file__).resolve().parent)
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from build_exe import run_frozen_smoke_test, verify_dist_bundle

    dist_dir = PROJECT_ROOT / "dist" / "SnipTalk"
    print("[1/4] Running frozen SnipTalk.exe --smoke-test...")
    run_frozen_smoke_test(dist_dir)

    print("[2/4] Auditing dist/SnipTalk bundle...")
    verify_dist_bundle(dist_dir)

    print("[3/4] Compiling installer via Inno Setup 6...")
    iscc = find_iscc()
    iss_path = PROJECT_ROOT / "installer" / "SnipTalk.iss"
    subprocess.run([str(iscc), str(iss_path)], cwd=PROJECT_ROOT, check=True)

    setup_exe = PROJECT_ROOT / "Output" / f"SnipTalk-Setup-{APP_VERSION}.exe"
    print("[4/4] Verifying installer executable...")
    sha256 = verify_setup_exe(setup_exe)
    size_mb = setup_exe.stat().st_size / (1024 * 1024)
    print(f"INSTALLER_OK: {setup_exe} ({size_mb:.1f} MB)")
    print(f"SHA256: {sha256}")


if __name__ == "__main__":
    main()
