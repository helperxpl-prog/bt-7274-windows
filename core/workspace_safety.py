"""
core/workspace_safety.py — Non-Destructive Backup Manager, File-Lock Guard & 1-Click Undo.

Before editing or overwriting any existing file:
1. Snapshot the original to the OS backup directory (`~/.local/share/bt-7274/backups/`,
   `%APPDATA%\\BT-7274\\backups\\`, `~/Library/Application Support/BT-7274/backups/`)
   with timestamped filename + JSON metadata entry.
2. Register restoration on both `core.undo.push_undo` and an ID-keyed lookup so
   both voice/chat Undo and the HUD File Action Card `Undo Edit` button work in 1 click.
3. Detect file locks (LibreOffice `.~lock.<name>#`, Microsoft Office `~$<name>`, and
   Windows exclusive file-handle locks) BEFORE writing so an open document is never corrupted.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import shutil
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

from core.paths import get_backups_dir
from core.undo import push_undo

log = logging.getLogger("bt7274.workspace_safety")

_INDEX_LOCK = threading.RLock()
_MAX_INDEX_ENTRIES = 200


@dataclass
class BackupRecord:
    backup_id: str
    original_path: str
    backup_path: str
    created_at: str
    sha256: str = ""
    size_bytes: int = 0
    summary: str = ""
    existed: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class LockStatus:
    locked: bool
    reason: str = ""
    lock_file: str = ""
    suggested_sidecar: str = ""


def _index_file() -> Path:
    return get_backups_dir() / "backups_index.json"


def _load_index() -> list[dict[str, Any]]:
    idx_p = _index_file()
    if not idx_p.exists():
        return []
    try:
        data = json.loads(idx_p.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def _save_index(entries: list[dict[str, Any]]) -> None:
    idx_p = _index_file()
    try:
        trimmed = entries[-_MAX_INDEX_ENTRIES:]
        idx_p.parent.mkdir(parents=True, exist_ok=True)
        idx_p.write_text(json.dumps(trimmed, indent=2), encoding="utf-8")
    except Exception as exc:
        log.debug("Failed to persist backup index: %s", exc)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    try:
        with open(path, "rb") as f:
            while True:
                chunk = f.read(65536)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def create_backup(
    target_path: Path | str,
    summary: str = "",
) -> Optional[BackupRecord]:
    """Copy `target_path` to the OS backup folder with timestamp + metadata.

    Returns BackupRecord if original file existed, or None for brand-new file creation.
    """
    orig = Path(target_path).expanduser().resolve()
    if not orig.exists() or not orig.is_file():
        return None

    bdir = get_backups_dir()
    bdir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bid = f"{ts}_{uuid.uuid4().hex[:8]}"
    safe_name = f"{orig.stem}__{bid}{orig.suffix}"
    bak_path = bdir / safe_name

    shutil.copy2(orig, bak_path)
    rec = BackupRecord(
        backup_id=bid,
        original_path=str(orig),
        backup_path=str(bak_path),
        created_at=datetime.now().isoformat(),
        sha256=_sha256_file(orig),
        size_bytes=int(orig.stat().st_size),
        summary=(summary or f"Backup of {orig.name}")[:200],
        existed=True,
    )
    with _INDEX_LOCK:
        entries = _load_index()
        entries.append(rec.to_dict())
        _save_index(entries)

    push_undo(
        f"Restore {orig.name}",
        lambda o=orig, b=bak_path: _restore_from_paths(o, b),
    )
    return rec


def register_created_file_undo(created_path: Path | str, label: str = "") -> BackupRecord:
    """Register Undo for a newly created file (moves to trash/backup or removes safely on undo)."""
    p = Path(created_path).expanduser().resolve()
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    bid = f"new_{ts}_{uuid.uuid4().hex[:8]}"
    rec = BackupRecord(
        backup_id=bid,
        original_path=str(p),
        backup_path="",
        created_at=datetime.now().isoformat(),
        summary=(label or f"Created {p.name}")[:200],
        existed=False,
    )
    with _INDEX_LOCK:
        entries = _load_index()
        entries.append(rec.to_dict())
        _save_index(entries)

    def _undo_new() -> str:
        if not p.exists():
            return f"{p.name} was already removed."
        try:
            from send2trash import send2trash
            send2trash(str(p))
            return f"Moved newly created {p.name} to Trash."
        except Exception:
            bak_p = get_backups_dir() / f"{p.stem}__removed_{bid}{p.suffix}"
            shutil.move(str(p), str(bak_p))
            return f"Archived {p.name} to backups ({bak_p.name})."

    push_undo(f"Remove newly created {p.name}", _undo_new)
    return rec


def _restore_from_paths(orig: Path, bak: Path) -> str:
    if not bak.exists():
        raise FileNotFoundError(f"Backup missing: {bak}")
    orig.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(bak, orig)
    return f"Restored {orig.name} from {bak.name}."


def restore_backup(backup_id_or_path: str) -> tuple[bool, str]:
    """Restore an original file in 1 click by backup_id (or matching original_path)."""
    key = (backup_id_or_path or "").strip()
    if not key:
        return False, "No backup ID specified."

    with _INDEX_LOCK:
        entries = _load_index()

    match: Optional[dict[str, Any]] = None
    for entry in reversed(entries):
        if entry.get("backup_id") == key or entry.get("original_path") == key:
            match = entry
            break

    if match is None:
        return False, f"No backup record found for '{key}'."

    orig = Path(match["original_path"])
    existed = bool(match.get("existed", True))
    if not existed:
        if not orig.exists():
            return True, f"{orig.name} already removed."
        try:
            from send2trash import send2trash
            send2trash(str(orig))
            return True, f"Moved newly created {orig.name} to Trash."
        except Exception:
            bak_p = get_backups_dir() / f"{orig.stem}__undone_{orig.suffix}"
            shutil.move(str(orig), str(bak_p))
            return True, f"Moved {orig.name} to backups."

    bak = Path(match.get("backup_path", ""))
    lock = check_file_lock(orig)
    if lock.locked:
        return False, f"Cannot restore {orig.name} while locked ({lock.reason}). Close the open app first."

    try:
        msg = _restore_from_paths(orig, bak)
        return True, msg
    except Exception as exc:
        return False, f"Restore failed: {exc}"


def list_backups(limit: int = 20) -> list[dict[str, Any]]:
    with _INDEX_LOCK:
        entries = _load_index()
    return list(reversed(entries[-max(1, limit):]))


# ── Cross-Platform File-Lock Guard ────────────────────────────────────────────

def suggest_sidecar_path(target_path: Path | str) -> Path:
    p = Path(target_path).expanduser()
    cand = p.with_name(f"{p.stem}_bt_edited{p.suffix}")
    idx = 2
    while cand.exists():
        cand = p.with_name(f"{p.stem}_bt_edited_{idx}{p.suffix}")
        idx += 1
    return cand


def _check_windows_file_handle_lock(p: Path) -> tuple[bool, str]:
    """Check if another process holds an exclusive write lock on Windows."""
    if sys.platform != "win32" or not p.exists():
        return False, ""
    try:
        # Attempt opening with exclusive access via Win32 CreateFileW or rename probe
        import msvcrt
        fh = os.open(str(p), os.O_RDWR | getattr(os, "O_BINARY", 0))
        try:
            try:
                msvcrt.locking(fh, msvcrt.LK_NBLCK, 1)
                msvcrt.locking(fh, msvcrt.LK_UNLCK, 1)
            except OSError:
                return True, "File has an active Windows lock"
        finally:
            os.close(fh)
    except PermissionError:
        return True, "File is open in another Windows application"
    except OSError as exc:
        if getattr(exc, "winerror", 0) in (32, 33) or exc.errno in (13, 16):
            return True, "File is open or shared-locked by another process"
    return False, ""


def check_file_lock(target_path: Path | str) -> LockStatus:
    """Detect LibreOffice `.~lock.*#`, MS Office `~$*`, or Windows OS file locks."""
    p = Path(target_path).expanduser()
    parent = p.parent
    name = p.name
    sidecar = str(suggest_sidecar_path(p))

    if parent.exists():
        # 1. LibreOffice lock file: .~lock.<filename>#
        lo_lock = parent / f".~lock.{name}#"
        if lo_lock.exists():
            return LockStatus(
                locked=True,
                reason=f"LibreOffice lock detected ({lo_lock.name})",
                lock_file=str(lo_lock),
                suggested_sidecar=sidecar,
            )

        # 2. Microsoft Office temp owner lock: ~$<filename> (or trimmed stem for long filenames)
        ms_candidates = [parent / f"~${name}"]
        if len(name) > 8 and not name.startswith("~$"):
            ms_candidates.append(parent / f"~${name[2:]}")
        for msl in ms_candidates:
            if msl.exists():
                return LockStatus(
                    locked=True,
                    reason=f"Microsoft Office lock file detected ({msl.name})",
                    lock_file=str(msl),
                    suggested_sidecar=sidecar,
                )

    # 3. Windows OS-level sharing/exclusive lock check
    win_locked, win_reason = _check_windows_file_handle_lock(p)
    if win_locked:
        return LockStatus(
            locked=True,
            reason=win_reason,
            suggested_sidecar=sidecar,
        )

    return LockStatus(locked=False, suggested_sidecar=sidecar)


def resolve_safe_write_path(
    target_path: Path | str,
    on_lock: str = "sidecar",
) -> tuple[Path, Optional[LockStatus]]:
    """Return `(safe_path_to_write, lock_status_if_locked)`.

    - If unlocked: creates parent dirs and returns `(target_path, None)`.
    - If locked & `on_lock == 'sidecar'`: returns `(sidecar_path, lock_status)` so the
      open document is NEVER corrupted!
    - If locked & `on_lock == 'error'`: raises `PermissionError` with clear lock detail.
    """
    p = Path(target_path).expanduser().resolve()
    p.parent.mkdir(parents=True, exist_ok=True)
    lock = check_file_lock(p)
    if not lock.locked:
        return p, None

    if on_lock == "error":
        raise PermissionError(f"{p.name} is locked ({lock.reason}). Close the open app or use sidecar output.")

    sidecar = suggest_sidecar_path(p)
    return sidecar, lock


def atomic_write_via_temp(
    dest_path: Path | str,
    writer_fn: Callable[[Path], Any],
) -> None:
    """Write via a temporary sibling file, then atomically replace `dest_path`."""
    dest = Path(dest_path).expanduser().resolve()
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".bt_{dest.stem}_", suffix=dest.suffix, dir=str(dest.parent))
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        writer_fn(tmp)
        os.replace(str(tmp), str(dest))
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise
