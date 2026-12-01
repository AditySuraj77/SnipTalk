import hashlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import build_installer  # noqa: E402


class TestBuildInstaller(unittest.TestCase):
    def test_find_iscc_uses_which_and_env_fallbacks(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            fake_iscc = Path(tmpdir) / "Inno Setup 6" / "ISCC.exe"
            fake_iscc.parent.mkdir(parents=True, exist_ok=True)
            fake_iscc.write_bytes(b"MZ")

            # 1. PATH hit via shutil.which
            with patch("build_installer.shutil.which", return_value=str(fake_iscc)):
                self.assertEqual(build_installer.find_iscc(), fake_iscc)

            # 2. Fallback hit via LOCALAPPDATA when which returns None
            with patch("build_installer.shutil.which", return_value=None), patch.dict(
                os.environ, {"LOCALAPPDATA": tmpdir}, clear=True
            ):
                fake_local = Path(tmpdir) / "Programs" / "Inno Setup 6" / "ISCC.exe"
                fake_local.parent.mkdir(parents=True, exist_ok=True)
                fake_local.write_bytes(b"MZ")
                self.assertEqual(build_installer.find_iscc(), fake_local)

            # 3. Missing everywhere raises FileNotFoundError
            with patch("build_installer.shutil.which", return_value=None), patch.dict(
                os.environ, {}, clear=True
            ):
                with self.assertRaises(FileNotFoundError):
                    build_installer.find_iscc()

    def test_verify_setup_exe_validates_file_size_and_mz_header(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            missing = Path(tmpdir) / "missing.exe"
            with self.assertRaises(RuntimeError):
                build_installer.verify_setup_exe(missing)

            small = Path(tmpdir) / "small.exe"
            small.write_bytes(b"MZ" + b"\x00" * 100)
            with self.assertRaises(RuntimeError):
                build_installer.verify_setup_exe(small)

            bad_header = Path(tmpdir) / "bad_header.exe"
            bad_header.write_bytes(b"PK" + b"\x00" * 1_100_000)
            with self.assertRaises(RuntimeError):
                build_installer.verify_setup_exe(bad_header)

            valid = Path(tmpdir) / "SnipTalk-Setup-1.0.0.exe"
            payload = b"MZ" + b"\xab" * 1_050_000
            valid.write_bytes(payload)
            expected_sha = hashlib.sha256(payload).hexdigest()
            self.assertEqual(build_installer.verify_setup_exe(valid), expected_sha)


if __name__ == "__main__":
    unittest.main()
