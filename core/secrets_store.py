"""
core/secrets_store.py — Secure local API key storage for BT-7274.

- On Windows: encrypts secrets with Windows DPAPI (CryptProtectData / CryptUnprotectData)
  bound to the current Windows user account, stored in `%APPDATA%\\BT-7274\\secrets.enc`.
- On Linux/macOS: encrypts secrets with `cryptography.fernet` using an owner-only
  (`0o600`) local keystore file in `~/.config/bt-7274/.keystore`.
- Degrades safely if `cryptography` is absent, always enforcing `0o600` on POSIX.
"""
from __future__ import annotations

import base64
import ctypes
import json
import logging
import os
import sys
import threading
from pathlib import Path

from core.paths import (
    enforce_private_file_permissions,
    get_keystore_path,
    get_secrets_path,
)

log = logging.getLogger("bt7274.secrets")
_LOCK = threading.RLock()


# ── Windows DPAPI helpers ────────────────────────────────────────────────────

def _dpapi_protect(raw: bytes) -> bytes:
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buf = ctypes.create_string_buffer(raw)
    in_blob = DATA_BLOB(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), "BT-7274", None, None, None, 0, ctypes.byref(out_blob)):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(enc: bytes) -> bytes:
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    crypt32 = ctypes.windll.crypt32  # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
    buf = ctypes.create_string_buffer(enc)
    in_blob = DATA_BLOB(len(enc), ctypes.cast(buf, ctypes.POINTER(ctypes.c_byte)))
    out_blob = DATA_BLOB()
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        kernel32.LocalFree(out_blob.pbData)


# ── Fernet / POSIX keystore helpers ──────────────────────────────────────────

def _get_or_create_fernet():
    from cryptography.fernet import Fernet

    ks = get_keystore_path()
    if ks.exists():
        key = ks.read_bytes().strip()
        if key:
            enforce_private_file_permissions(ks)
            return Fernet(key)
    key = Fernet.generate_key()
    ks.parent.mkdir(parents=True, exist_ok=True)
    ks.write_bytes(key)
    enforce_private_file_permissions(ks)
    return Fernet(key)


def _encrypt_payload(data: dict[str, str]) -> dict:
    raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    if sys.platform == "win32":
        try:
            blob = _dpapi_protect(raw)
            return {"scheme": "dpapi", "blob": base64.b64encode(blob).decode("ascii")}
        except Exception as exc:
            log.debug("DPAPI unavailable, falling back to Fernet: %s", exc)
    try:
        f = _get_or_create_fernet()
        token = f.encrypt(raw)
        return {"scheme": "fernet", "blob": token.decode("ascii")}
    except Exception as exc:
        log.debug("Fernet unavailable, using base64 obfuscation with 0600 permissions: %s", exc)
        return {"scheme": "b64", "blob": base64.b64encode(raw).decode("ascii")}


def _decrypt_payload(wrapper: dict) -> dict[str, str]:
    scheme = wrapper.get("scheme", "")
    blob_str = wrapper.get("blob", "")
    if not blob_str:
        return {}
    if scheme == "dpapi" and sys.platform == "win32":
        raw = _dpapi_unprotect(base64.b64decode(blob_str))
        return json.loads(raw.decode("utf-8"))
    if scheme == "fernet":
        f = _get_or_create_fernet()
        raw = f.decrypt(blob_str.encode("ascii"))
        return json.loads(raw.decode("utf-8"))
    if scheme == "b64":
        raw = base64.b64decode(blob_str)
        return json.loads(raw.decode("utf-8"))
    return {}


def _load_all() -> dict[str, str]:
    path = get_secrets_path()
    if not path.exists():
        return {}
    try:
        wrapper = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(wrapper, dict) and "scheme" in wrapper:
            data = _decrypt_payload(wrapper)
            return {str(k): str(v) for k, v in data.items() if v}
    except Exception as exc:
        log.warning("Could not read encrypted secrets store: %s", exc)
    return {}


def _save_all(secrets: dict[str, str]) -> None:
    path = get_secrets_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    clean = {str(k): str(v) for k, v in secrets.items() if str(v or "").strip()}
    wrapper = _encrypt_payload(clean)
    path.write_text(json.dumps(wrapper, indent=2), encoding="utf-8")
    enforce_private_file_permissions(path)


def get_secret(name: str) -> str:
    with _LOCK:
        return _load_all().get(name, "")


def set_secret(name: str, value: str) -> None:
    with _LOCK:
        secrets = _load_all()
        val = (value or "").strip()
        if val:
            secrets[name] = val
        else:
            secrets.pop(name, None)
        _save_all(secrets)


def delete_secret(name: str) -> None:
    set_secret(name, "")


def list_secret_keys() -> list[str]:
    with _LOCK:
        return sorted(_load_all().keys())
