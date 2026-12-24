"""
core/undo/ledger.py — Atomic ring-buffer Undo Ledger for BT-7274.

Records reversible pre-action snapshots before state-changing operations:
  - `file_write` / `file_patch` / `arduino_sketch_write`: pre-change bytes or `existed: False`
  - `config_update`: previous JSON config snapshot
  - `gaming_mode_kill`: safe relaunch metadata (`name`, `exe_path`, `cmdline`)

Uses atomic temp-file + `os.replace()` writes and auto-prunes oldest blobs to stay
within `max_entries` (default 30) and `max_bytes` (default 50 MB).
"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

from core.paths import get_user_data_dir

log = logging.getLogger("bt7274.undo.ledger")

DEFAULT_MAX_ENTRIES = 30
DEFAULT_MAX_BYTES = 50 * 1024 * 1024  # 50 MB

_DENY_RELAUNCH_NAMES = frozenset(
    {
        "explorer.exe", "dwm.exe", "csrss.exe", "svchost.exe", "wininit.exe",
        "services.exe", "lsass.exe", "smss.exe", "system", "plasmashell",
        "kwin_wayland", "kwin_x11", "systemd", "dbus-daemon", "pipewire",
        "wireplumber", "xorg", "xwayland", "sddm", "rm", "del", "format",
        "dd", "mkfs", "shutdown", "reboot",
    }
)


@dataclass
class UndoEntry:
    entry_id: str
    action_type: str  # "file_write" | "file_patch" | "arduino_sketch_write" | "config_update" | "gaming_mode_kill"
    target: str
    timestamp: float
    blob_file: Optional[str] = None
    blob_size: int = 0
    existed: bool = True
    allowed_roots: list[str] = field(default_factory=list)
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class UndoSummary:
    entry_id: str
    action_type: str
    target: str
    timestamp: float
    existed: bool
    blob_size: int
    description: str


@dataclass
class UndoResult:
    ok: bool
    entry_id: Optional[str] = None
    action_type: str = ""
    target: str = ""
    message: str = ""
    relaunched: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _atomic_write_bytes(dest: Path, data: bytes) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".bt_undo_", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, dest)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(dest: Path, payload: Any) -> None:
    encoded = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    _atomic_write_bytes(dest, encoded)


def _is_within_roots(target: Path, roots: list[str]) -> bool:
    if not roots:
        return True
    try:
        resolved = target.resolve()
        for r in roots:
            r_res = Path(r).resolve()
            if resolved == r_res or r_res in resolved.parents:
                return True
        return False
    except Exception:
        return False


def _is_safe_relaunch(item: dict[str, Any]) -> bool:
    name = str(item.get("name") or "").strip().lower()
    exe_path = str(item.get("exe_path") or "").strip()
    if not exe_path:
        return False
    if name in _DENY_RELAUNCH_NAMES:
        return False
    if not os.path.exists(exe_path):
        return False
    return True


class UndoLedger:
    """Thread-safe, bounded ring-buffer ledger for reversible BT-7274 actions."""

    def __init__(
        self,
        base_dir: Optional[Path] = None,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
        popen_fn: Optional[Callable[..., Any]] = None,
    ) -> None:
        self.base_dir = Path(base_dir) if base_dir is not None else (get_user_data_dir() / "undo")
        self.blobs_dir = self.base_dir / "blobs"
        self.index_path = self.base_dir / "index.json"
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(1024, int(max_bytes))
        self._popen_fn = popen_fn or subprocess.Popen
        self._lock = threading.Lock()
        self._entries: list[UndoEntry] = []
        self._load()

    def _load(self) -> None:
        with self._lock:
            self.blobs_dir.mkdir(parents=True, exist_ok=True)
            if not self.index_path.exists():
                self._entries = []
                return
            try:
                raw = json.loads(self.index_path.read_text(encoding="utf-8"))
                items = raw.get("entries", []) if isinstance(raw, dict) else []
                loaded: list[UndoEntry] = []
                for it in items:
                    if not isinstance(it, dict):
                        continue
                    loaded.append(
                        UndoEntry(
                            entry_id=str(it["entry_id"]),
                            action_type=str(it["action_type"]),
                            target=str(it["target"]),
                            timestamp=float(it.get("timestamp", 0.0)),
                            blob_file=it.get("blob_file"),
                            blob_size=int(it.get("blob_size", 0)),
                            existed=bool(it.get("existed", True)),
                            allowed_roots=list(it.get("allowed_roots") or []),
                            meta=dict(it.get("meta") or {}),
                        )
                    )
                self._entries = loaded
            except Exception as exc:
                log.warning("UndoLedger index load failed softly; starting empty: %s", exc)
                self._entries = []

    def _save_locked(self) -> None:
        data = {
            "version": 1,
            "entries": [asdict(e) for e in self._entries],
        }
        _atomic_write_json(self.index_path, data)

    def _delete_blob_locked(self, blob_file: Optional[str]) -> None:
        if not blob_file:
            return
        p = self.blobs_dir / blob_file
        try:
            if p.exists():
                p.unlink(missing_ok=True)
        except OSError:
            pass

    def _prune_locked(self) -> None:
        while len(self._entries) > self.max_entries:
            oldest = self._entries.pop(0)
            self._delete_blob_locked(oldest.blob_file)

        total_bytes = sum(e.blob_size for e in self._entries)
        while self._entries and total_bytes > self.max_bytes:
            oldest = self._entries.pop(0)
            total_bytes -= oldest.blob_size
            self._delete_blob_locked(oldest.blob_file)

    def record_before_action(
        self,
        action_type: str,
        target: str,
        payload: Optional[dict[str, Any]] = None,
        *,
        allowed_roots: Optional[list[str | Path]] = None,
    ) -> str:
        """Snapshot pre-mutation state and return the created `entry_id`."""
        payload = dict(payload or {})
        entry_id = uuid.uuid4().hex[:12]
        now = time.time()
        roots = [str(Path(r).resolve()) for r in (allowed_roots or [])]
        blob_file: Optional[str] = None
        blob_size = 0
        existed = True
        meta: dict[str, Any] = {}

        with self._lock:
            self.blobs_dir.mkdir(parents=True, exist_ok=True)
            if action_type in ("file_write", "file_patch", "arduino_sketch_write"):
                tpath = Path(target)
                if "previous_bytes" in payload and payload["previous_bytes"] is not None:
                    raw = bytes(payload["previous_bytes"])
                    existed = True
                elif tpath.exists() and tpath.is_file():
                    raw = tpath.read_bytes()
                    existed = True
                else:
                    raw = b""
                    existed = False

                if existed:
                    blob_file = f"{entry_id}.bin"
                    _atomic_write_bytes(self.blobs_dir / blob_file, raw)
                    blob_size = len(raw)

            elif action_type == "config_update":
                if "previous_config" in payload:
                    raw = json.dumps(payload["previous_config"], indent=2, ensure_ascii=False).encode("utf-8")
                    existed = True
                else:
                    tpath = Path(target)
                    if tpath.exists() and tpath.is_file():
                        raw = tpath.read_bytes()
                        existed = True
                    else:
                        raw = b""
                        existed = False
                if existed:
                    blob_file = f"{entry_id}.json"
                    _atomic_write_bytes(self.blobs_dir / blob_file, raw)
                    blob_size = len(raw)

            elif action_type == "gaming_mode_kill":
                relaunch_items: list[dict[str, Any]] = []
                for proc_info in payload.get("processes", []):
                    if isinstance(proc_info, dict):
                        relaunch_items.append(
                            {
                                "name": str(proc_info.get("name") or ""),
                                "exe_path": str(proc_info.get("exe_path") or ""),
                                "cmdline": list(proc_info.get("cmdline") or []),
                            }
                        )
                meta["processes"] = relaunch_items
                existed = True
            else:
                meta.update(payload)

            entry = UndoEntry(
                entry_id=entry_id,
                action_type=action_type,
                target=str(target),
                timestamp=now,
                blob_file=blob_file,
                blob_size=blob_size,
                existed=existed,
                allowed_roots=roots,
                meta=meta,
            )
            self._entries.append(entry)
            self._prune_locked()
            self._save_locked()
            return entry_id

    def list_recent(self, limit: int = 10) -> list[UndoSummary]:
        with self._lock:
            sliced = list(reversed(self._entries))[: max(1, int(limit))]
            out: list[UndoSummary] = []
            for e in sliced:
                if e.action_type == "gaming_mode_kill":
                    cnt = len(e.meta.get("processes") or [])
                    desc = f"Gaming Mode ({cnt} process(es))"
                elif not e.existed:
                    desc = f"{e.action_type} (new file): {Path(e.target).name}"
                else:
                    desc = f"{e.action_type}: {Path(e.target).name}"
                out.append(
                    UndoSummary(
                        entry_id=e.entry_id,
                        action_type=e.action_type,
                        target=e.target,
                        timestamp=e.timestamp,
                        existed=e.existed,
                        blob_size=e.blob_size,
                        description=desc,
                    )
                )
            return out

    def undo_last(self) -> UndoResult:
        with self._lock:
            if not self._entries:
                return UndoResult(ok=False, message="Undo ledger is empty.")
            target_id = self._entries[-1].entry_id
        return self.undo_by_id(target_id)

    def undo_by_id(self, entry_id: str) -> UndoResult:
        with self._lock:
            idx = next((i for i, e in enumerate(self._entries) if e.entry_id == entry_id), None)
            if idx is None:
                return UndoResult(ok=False, entry_id=entry_id, message=f"Undo entry '{entry_id}' not found.")
            entry = self._entries[idx]

            # Perform rollback before popping so failed safety checks preserve the entry
            if entry.action_type in ("file_write", "file_patch", "arduino_sketch_write", "config_update"):
                tpath = Path(entry.target)
                if entry.allowed_roots and not _is_within_roots(tpath, entry.allowed_roots):
                    return UndoResult(
                        ok=False,
                        entry_id=entry.entry_id,
                        action_type=entry.action_type,
                        target=entry.target,
                        message="Rollback blocked: target path escapes allowed root.",
                    )
                try:
                    if entry.existed:
                        if not entry.blob_file:
                            return UndoResult(
                                ok=False,
                                entry_id=entry.entry_id,
                                action_type=entry.action_type,
                                target=entry.target,
                                message="Snapshot blob missing for rollback.",
                            )
                        blob_path = self.blobs_dir / entry.blob_file
                        if not blob_path.exists():
                            return UndoResult(
                                ok=False,
                                entry_id=entry.entry_id,
                                action_type=entry.action_type,
                                target=entry.target,
                                message=f"Snapshot blob '{entry.blob_file}' no longer exists.",
                            )
                        _atomic_write_bytes(tpath, blob_path.read_bytes())
                        msg = f"Restored {tpath.name} from snapshot."
                    else:
                        if tpath.exists():
                            tpath.unlink(missing_ok=True)
                        msg = f"Removed newly created file {tpath.name}."
                except Exception as exc:
                    return UndoResult(
                        ok=False,
                        entry_id=entry.entry_id,
                        action_type=entry.action_type,
                        target=entry.target,
                        message=f"Rollback failed: {exc}",
                        errors=[str(exc)],
                    )

                self._entries.pop(idx)
                self._delete_blob_locked(entry.blob_file)
                self._save_locked()
                return UndoResult(
                    ok=True,
                    entry_id=entry.entry_id,
                    action_type=entry.action_type,
                    target=entry.target,
                    message=msg,
                )

            if entry.action_type == "gaming_mode_kill":
                relaunched: list[str] = []
                errors: list[str] = []
                for item in entry.meta.get("processes", []):
                    if not isinstance(item, dict) or not _is_safe_relaunch(item):
                        continue
                    cmd = list(item.get("cmdline") or [])
                    if not cmd:
                        cmd = [str(item["exe_path"])]
                    try:
                        self._popen_fn(
                            cmd,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL,
                            start_new_session=True,
                        )
                        relaunched.append(str(item.get("name") or item["exe_path"]))
                    except Exception as exc:
                        errors.append(f"{item.get('name')}: {exc}")

                self._entries.pop(idx)
                self._save_locked()
                return UndoResult(
                    ok=True,
                    entry_id=entry.entry_id,
                    action_type=entry.action_type,
                    target=entry.target,
                    message=f"Relaunched {len(relaunched)} process(es).",
                    relaunched=relaunched,
                    errors=errors,
                )

            self._entries.pop(idx)
            self._delete_blob_locked(entry.blob_file)
            self._save_locked()
            return UndoResult(
                ok=True,
                entry_id=entry.entry_id,
                action_type=entry.action_type,
                target=entry.target,
                message=f"Popped undo entry '{entry.entry_id}'.",
            )


_DEFAULT_LOCK = threading.Lock()
_DEFAULT_LEDGER: Optional[UndoLedger] = None


def get_default_ledger() -> UndoLedger:
    global _DEFAULT_LEDGER
    with _DEFAULT_LOCK:
        if _DEFAULT_LEDGER is None:
            _DEFAULT_LEDGER = UndoLedger()
        return _DEFAULT_LEDGER


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_ENTRIES",
    "UndoEntry",
    "UndoLedger",
    "UndoResult",
    "UndoSummary",
    "get_default_ledger",
]
