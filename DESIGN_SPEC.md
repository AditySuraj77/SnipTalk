# Technical Design Specification: SnipTalk Windows Installer (`SnipTalk-Setup-1.0.0.exe`)

**Document Version:** 13.0.1 (Goldfish-Resolved — Milestone 4: Shareable Per-User Windows Installer via Inno Setup 6)  
**Baseline:** `v12.0.1` implemented in `D:\snipping tool\` ([`main.py`](main.py), [`app_support.py`](app_support.py), [`SnipTalk.spec`](SnipTalk.spec), [`scripts/build_exe.py`](scripts/build_exe.py), [`assets/sniptalk.ico`](assets/sniptalk.ico), `dist/SnipTalk/SnipTalk.exe`)  
**Status:** Goldfish-Verified (Pending User Confirmation to Implement)  
**Target Platform:** Windows 10/11 (x64), Inno Setup 6 (`JRSoftware.InnoSetup` 6.7.3)

---

## 1. Scope, File Manifest & Non-Goals

### File Operations (Milestone 4 — All inside `D:\snipping tool\`)
| Path | Action | Purpose |
|---|---|---|
| `installer/SnipTalk.iss` | **Create** | Inno Setup 6 script packaging `dist\SnipTalk\*` into `Output\SnipTalk-Setup-1.0.0.exe` |
| `scripts/build_installer.py` | **Create** | Reproducible installer builder: verifies `dist\SnipTalk\SnipTalk.exe`, locates `ISCC.exe`, compiles `SnipTalk.iss`, verifies `MZ` header & size, and prints SHA256 checksum |
| `tests/test_build_installer.py` | **Create** | Offline unit tests for `find_iscc()` and `verify_setup_exe()` |

### Explicitly Out of Scope
* Paid EV/OV Authenticode code-signing certificate (documented as SmartScreen "More info -> Run anyway" user guidance for unsigned beta distribution).
* Auto-updater / GitHub Releases API polling.

---

## 2. Inno Setup Script (`installer/SnipTalk.iss`)

### 2.1 Preprocessor & `[Setup]` Directives
* `#define AppVersion "1.0.0"`
* `AppId={{8F4C7B2E-3A91-4D8E-9C12-5B7A2D4F6E10}` (double `{`, single `}` per Inno escaping rules — fixed GUID so future upgrades overwrite in-place)
* `AppName=SnipTalk`
* `AppVersion={#AppVersion}`
* `AppVerName=SnipTalk {#AppVersion}`
* `AppPublisher=SnipTalk`
* `DefaultDirName={localappdata}\Programs\SnipTalk`
* `DefaultGroupName=SnipTalk`
* `PrivilegesRequired=lowest` (per-user install without Windows UAC Admin prompt)
* `ArchitecturesAllowed=x64os`
* `ArchitecturesInstallIn64BitMode=x64os`
* `DisableProgramGroupPage=yes`
* `OutputDir=..\Output`
* `OutputBaseFilename=SnipTalk-Setup-{#AppVersion}`
* `SetupIconFile=..\assets\sniptalk.ico`
* `UninstallDisplayIcon={app}\SnipTalk.exe`
* `UninstallDisplayName=SnipTalk`
* `Compression=lzma2/normal`
* `SolidCompression=yes`
* `WizardStyle=modern`
* `CloseApplications=yes`
* `CloseApplicationsFilter=*.exe,*.dll,*.pyd` (ensures Restart Manager tracks `.pyd` binaries such as `primp` and `PyQt6`)
* `RestartApplications=no`
* `VersionInfoVersion={#AppVersion}.0`
* `VersionInfoProductName=SnipTalk`
* `VersionInfoDescription=SnipTalk Installer`

### 2.2 `[Languages]`, `[Tasks]`, `[InstallDelete]`, `[Files]`, `[Icons]`, `[Run]`
* `[Languages]`: `Name: "english"; MessagesFile: "compiler:Default.isl"`
* `[Tasks]`: `Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"` (checked by default)
* `[InstallDelete]`:
  * `Type: filesandordirs; Name: "{app}\_internal"` (cleanly removes stale PyInstaller runtime binaries on `1.x` in-place upgrades while preserving `%LOCALAPPDATA%\SnipTalk\secrets.dat` and `logs\`)
* `[Files]`:
  * `Source: "..\dist\SnipTalk\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs`
* `[Icons]`:
  * `Name: "{userprograms}\SnipTalk"; Filename: "{app}\SnipTalk.exe"; IconFilename: "{app}\SnipTalk.exe"`
  * `Name: "{userdesktop}\SnipTalk"; Filename: "{app}\SnipTalk.exe"; IconFilename: "{app}\SnipTalk.exe"; Tasks: desktopicon`
* `[Run]`:
  * `Filename: "{app}\SnipTalk.exe"; Description: "{cm:LaunchProgram,SnipTalk}"; Flags: nowait postinstall skipifsilent runasoriginaluser`

---

## 3. Installer Build & Verification Script (`scripts/build_installer.py`)

* `PROJECT_ROOT = Path(__file__).resolve().parent.parent`
* `APP_VERSION = "1.0.0"`
* `def find_iscc() -> Path:`
  * Checks `shutil.which("ISCC")` or `shutil.which("iscc")`.
  * Appends candidate paths only when the corresponding environment variable (`ProgramFiles(x86)`, `ProgramFiles`, `LOCALAPPDATA`) is non-empty:
    * `Path(pf86) / "Inno Setup 6" / "ISCC.exe"`
    * `Path(pf) / "Inno Setup 6" / "ISCC.exe"`
    * `Path(local) / "Programs" / "Inno Setup 6" / "ISCC.exe"`
  * Raises `FileNotFoundError("Inno Setup 6 (ISCC.exe) not found. Install via: winget install --id JRSoftware.InnoSetup --exact")` if none exist.
* `def verify_setup_exe(setup_path: Path) -> str:`
  * Raises `RuntimeError` (never `assert`) if `not setup_path.is_file()`, `setup_path.stat().st_size <= 1_000_000`, or first 2 bytes `!= b"MZ"`.
  * Computes and returns lowercase hex SHA256 digest.
* `def main() -> None:`
  1. Imports `verify_dist_bundle, run_frozen_smoke_test` from `build_exe` (adding `scripts/` to `sys.path` if needed).
  2. Runs `run_frozen_smoke_test(dist_dir)` then `verify_dist_bundle(dist_dir)` immediately before packaging (confirming `SnipTalk.exe` works and zero secrets/logs/tests exist in `dist\SnipTalk`).
  3. Locates `iscc = find_iscc()`.
  4. Runs `subprocess.run([str(iscc), str(PROJECT_ROOT / "installer" / "SnipTalk.iss")], cwd=PROJECT_ROOT, check=True)`.
  5. Verifies `setup_exe = PROJECT_ROOT / "Output" / f"SnipTalk-Setup-{APP_VERSION}.exe"` via `verify_setup_exe(setup_exe)` and prints path, size in MB, and SHA256.

---

## 4. Verification Plan

1. Install Inno Setup 6 (`winget install --id JRSoftware.InnoSetup --exact --accept-source-agreements --accept-package-agreements`).
2. Create `tests/test_build_installer.py` covering:
   * `find_iscc()` (`shutil.which` hit, non-empty env fallback hit, `FileNotFoundError` under cleared `os.environ`).
   * `verify_setup_exe()` (valid `MZ` + `> 1_000_000` bytes returning lowercase SHA256, missing file `RuntimeError`, undersized `RuntimeError`, non-`MZ` header `RuntimeError`).
3. Run `python -u -B -m py_compile scripts/build_installer.py` and `python -u -B -m unittest discover -s tests -v` inside `D:\snipping tool`.
4. Run `python scripts/build_installer.py` inside `D:\snipping tool` → verify `D:\snipping tool\Output\SnipTalk-Setup-1.0.0.exe` builds and passes verification.
