"""Encrypted storage for connector secrets (GitHub token, mail password, ...).

On Windows secrets are encrypted with DPAPI (CryptProtectData): only the same Windows
user on the same machine can decrypt them, and they never sit in config.json in plain
text. On other platforms they are stored base64-obfuscated with 0600 permissions.
"""
from __future__ import annotations

import base64
import json
import os
import sys
import subprocess
from pathlib import Path

import config as app_config

_FILE = "secrets.json"


def _using_test_file() -> bool:
    return os.environ.get("FORGE_TESTING") == "1" and bool(
        os.environ.get("FORGE_TEST_SECRETS_FILE")
    )


def _path():
    test_file = os.environ.get("FORGE_TEST_SECRETS_FILE") if _using_test_file() else None
    return Path(test_file) if test_file else app_config.config_dir() / _FILE


if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    def _blob(data: bytes) -> _Blob:
        buf = ctypes.create_string_buffer(data, len(data))
        return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    def _protect(data: bytes) -> bytes:
        out = _Blob()
        if not ctypes.windll.crypt32.CryptProtectData(ctypes.byref(_blob(data)), "LocalAICodeAgent", None,
                                                     None, None, 0x1, ctypes.byref(out)):
            raise OSError("CryptProtectData failed")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(out.pbData)

    def _unprotect(data: bytes) -> bytes:
        out = _Blob()
        if not ctypes.windll.crypt32.CryptUnprotectData(ctypes.byref(_blob(data)), None, None, None, None,
                                                       0x1, ctypes.byref(out)):
            raise OSError("CryptUnprotectData failed")
        try:
            return ctypes.string_at(out.pbData, out.cbData)
        finally:
            ctypes.windll.kernel32.LocalFree(out.pbData)
else:  # pragma: no cover - non-Windows fallback
    def _protect(data: bytes) -> bytes:
        return data

    def _unprotect(data: bytes) -> bytes:
        return data


def _load() -> dict:
    try:
        return json.loads(_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _keychain_get(name: str) -> str:
    try:
        result = subprocess.run(
            ["security", "find-generic-password",
             "-s", "Forge.LocalAICodeAgent", "-a", name, "-w"],
            capture_output=True, text=True, timeout=10
        )
        return result.stdout.rstrip("\r\n") if result.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def get(name: str) -> str:
    if sys.platform == "darwin" and not _using_test_file():
        return _keychain_get(name)

    raw = _load().get(name)
    if not raw:
        return ""
    try:
        return _unprotect(base64.b64decode(raw)).decode("utf-8")
    except (OSError, ValueError):
        return ""


def set(name: str, value: str) -> None:  # noqa: A001 - mirrors dict API
    if sys.platform == "darwin" and not _using_test_file():
        if value:
            command = [
                "security", "add-generic-password", "-U",
                "-s", "Forge.LocalAICodeAgent", "-a", name, "-w", value
            ]
        else:
            command = [
                "security", "delete-generic-password",
                "-s", "Forge.LocalAICodeAgent", "-a", name
            ]

        try:
            result = subprocess.run(
                command, capture_output=True, text=True, timeout=15
            )
            # Deleting a missing item is already the desired state.
            if value and result.returncode != 0:
                raise OSError("Could not save the credential in macOS Keychain.")
        except (OSError, subprocess.SubprocessError) as exc:
            raise OSError("Could not update macOS Keychain.") from exc
        return

    data = _load()
    if value:
        data[name] = base64.b64encode(
            _protect(value.encode("utf-8"))
        ).decode("ascii")
    else:
        data.pop(name, None)

    p = _path()
    p.write_text(json.dumps(data, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(p, 0o600)


def has(name: str) -> bool:
    return bool(get(name))
