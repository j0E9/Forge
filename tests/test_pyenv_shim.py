import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from tools import pyenv  # noqa: E402


@unittest.skipIf(os.name == "nt", "POSIX only")
class PythonShimTests(unittest.TestCase):
    def test_python_and_pip_work_when_only_python3_exists(self):
        with tempfile.TemporaryDirectory() as bin_dir, tempfile.TemporaryDirectory() as tmp:
            fake = Path(bin_dir) / "python3"
            # Like macOS's xcode-select launcher, refuse to run under any other name.
            fake.write_text('#!/bin/sh\ncase "$(basename "$0")" in python3) echo "py3 $*";; *) exit 72;; esac\n')
            fake.chmod(0o755)
            path = bin_dir + os.pathsep + "/bin" + os.pathsep + "/usr/bin"
            with patch.object(pyenv.tempfile, "gettempdir", return_value=tmp), \
                 patch.object(pyenv.shutil, "which",
                              side_effect=lambda n, path=None: str(fake) if n == "python3" else None):
                shim = pyenv._python_shim_dir(path)
            self.assertIsNotNone(shim)
            env = dict(os.environ, PATH=shim + os.pathsep + path)
            out = subprocess.run("python -V; pip list", shell=True, env=env, capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("py3 -V", out.stdout)
            self.assertIn("py3 -m pip list", out.stdout)


if __name__ == "__main__":
    unittest.main()
