"""Per-workspace Python environment, like an activated virtualenv.

Problem this solves: install_dependency used sys.executable (the app's own Python - or,
in the frozen .exe, the app itself) while run_command/start_server ran the system
`python`. Packages were "installed" somewhere the code never ran. Now:
  * pip installs go into <workspace>/.venv (created on first install)
  * every command/server the agent runs gets that venv first on PATH
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

VENV_NAMES = (".venv", "venv", "env")


def _bin_dir(venv: Path) -> Path:
    return venv / ("Scripts" if os.name == "nt" else "bin")


def find_venv(root: Path) -> Path | None:
    for name in VENV_NAMES:
        v = Path(root) / name
        if (_bin_dir(v) / ("python.exe" if os.name == "nt" else "python")).is_file():
            return v
    return None


def venv_python(venv: Path) -> Path:
    return _bin_dir(venv) / ("python.exe" if os.name == "nt" else "python")


def system_python() -> list[str] | None:
    """A real Python interpreter on PATH (never the frozen app executable)."""
    frozen = Path(sys.executable).resolve() if getattr(sys, "frozen", False) else None
    for name in ("python", "python3"):
        exe = shutil.which(name)
        if exe and "WindowsApps" not in exe and (frozen is None or Path(exe).resolve() != frozen):
            return [exe]
    if os.name == "nt" and shutil.which("py"):
        return ["py", "-3"]
    if not getattr(sys, "frozen", False):
        return [sys.executable]
    return None


def ensure_venv(root: Path) -> tuple[Path | None, str]:
    v = find_venv(root)
    if v:
        return v, ""
    py = system_python()
    if not py:
        return None, "No Python interpreter found on PATH. Install Python 3 first."
    target = Path(root) / ".venv"
    p = subprocess.run(py + ["-m", "venv", str(target)], capture_output=True, text=True, timeout=300)
    if p.returncode != 0 or not venv_python(target).is_file():
        return None, f"Could not create virtualenv: {(p.stderr or p.stdout).strip()[-800:]}"
    return target, f"Created virtualenv {target}"


def _python_shim_dir(path: str) -> str | None:
    if os.name == "nt" or shutil.which("python", path=path):
        return None
    py3 = shutil.which("python3", path=path)
    if not py3:
        return None
    shim = Path(tempfile.gettempdir()) / f"forge-pyshim-{os.getuid()}"
    # Wrapper scripts, not symlinks: macOS's /usr/bin/python3 is an xcode-select launcher
    # that dispatches on its invoked name, so a symlink called `python` fails with
    # "xcode-select: Failed to locate 'python'" (exit 72).
    wrappers = {"python": f'#!/bin/sh\nexec "{py3}" "$@"\n',
                "pip": f'#!/bin/sh\nexec "{py3}" -m pip "$@"\n'}
    try:
        shim.mkdir(exist_ok=True)
        for name, body in wrappers.items():
            f = shim / name
            if f.is_symlink() or not f.is_file() or f.read_text() != body:
                f.unlink(missing_ok=True)
                f.write_text(body)
                f.chmod(0o755)
    except OSError:
        return None
    return str(shim)


def workspace_env(root: Path) -> dict:
    """os.environ with the workspace venv activated (if there is one)."""
    env = os.environ.copy()
    v = find_venv(root)
    path_entries = []
    if v:
        env["VIRTUAL_ENV"] = str(v)
        path_entries.append(str(_bin_dir(v)))
        env.pop("PYTHONHOME", None)

    if not getattr(sys, "frozen", False):
        path_entries.append(str(Path(sys.executable).absolute().parent))

    if sys.platform == "darwin":
        path_entries.extend([
            "/opt/homebrew/bin",
            "/opt/homebrew/sbin",
            "/usr/local/bin",
            "/usr/local/sbin",
        ])

    existing = env.get("PATH", "")
    env["PATH"] = os.pathsep.join(dict.fromkeys(
        entry for entry in path_entries + existing.split(os.pathsep) if entry
    ))
    # macOS ships only `python3`/`pip3`. In the packaged Forge.app (frozen) nothing above
    # provides `python`, so every `python file.py` the model runs failed with exit 127.
    shim = _python_shim_dir(env["PATH"])
    if shim:
        env["PATH"] = shim + os.pathsep + env["PATH"]
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env
