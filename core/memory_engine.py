"""
core/memory_engine.py — Seamless Structured Long-Term Memory & Continuity Engine.

One continuous assistant — zero session-switching overhead.
Stored locally in SQLite (WAL mode) with FTS5 instant retrieval:
- Linux:   ~/.local/share/bt-7274/memory.db
- Windows: %APPDATA%\\BT-7274\\memory.db
- macOS:   ~/Library/Application Support/BT-7274/memory.db

Living Topic & Entity Memory Paths:
- profile/main              — core user context & identity
- preferences/style         — tone, formatting, editor & behavior preferences
- projects/<project_name>   — active projects, stack, status, known bugs
- setup/<device_or_os>      — OS, distro, hardware, installed tools/editors
- topics/<topic_name>       — recurring subjects, study topics, routines
- rules/never_do            — explicit user corrections & forgotten/banned behaviors

Automatic Rolling Continuity:
- `recent_context` stores compact, redacted digests of recent work (last few
  hours/days, auto-pruned) so reopening BT-7274 seamlessly picks up the thread.
"""
from __future__ import annotations

import logging
import re
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from core.paths import get_memory_db_path

log = logging.getLogger("bt7274.memory_engine")

CORE_MEMORY_IDS = ("profile/main", "preferences/style", "rules/never_do")
_ALLOWED_PREFIXES = ("profile/", "preferences/", "projects/", "setup/", "topics/", "rules/")

# ── Secret & Noise Redaction Filter ───────────────────────────────────────────

_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z\-_]{20,}\b")),
    ("openai_like_key", re.compile(r"\bsk-[0-9A-Za-z\-_]{16,}\b")),
    ("groq_key", re.compile(r"\bgsk_[0-9A-Za-z\-_]{16,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[0-9A-Za-z_]{20,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{10,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bbearer\s+[0-9A-Za-z\-\._~\+\/]+=*")),
    (
        "kv_secret",
        re.compile(
            r"(?i)\b(?:password|passwd|pwd|api[_\- ]?key|secret|access[_\- ]?token|auth[_\- ]?token)"
            r"\s*[:=]\s*['\"]?[^\s'\",;]{4,}['\"]?"
        ),
    ),
    ("data_uri_image", re.compile(r"data:image/[a-zA-Z0-9+.\-]+;base64,[A-Za-z0-9+/=]+")),
    ("long_base64", re.compile(r"\b[A-Za-z0-9+/]{64,}={0,2}\b")),
    ("hex_secret", re.compile(r"\b[a-fA-F0-9]{48,}\b")),
]

_NOISE_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"Traceback \(most recent call last\):", re.IGNORECASE),
    re.compile(r"^\s*File \".+\", line \d+,", re.MULTILINE),
    re.compile(r"^\s*at\s+\S+\s+\(.+:\d+:\d+\)", re.MULTILINE),
    re.compile(r"\[CLIPBOARD\b", re.IGNORECASE),
    re.compile(r"command not found|exit code \d+|errno \d+", re.IGNORECASE),
]


def redact_and_filter(text: str, *, reject_noise: bool = True) -> tuple[str, str]:
    """Strip secrets/tokens/base64 and reject tracebacks/transient noise.

    Returns ``(clean_text, reason)``. If ``reason`` is non-empty and not
    ``'contains_secret'``, do NOT persist the entry.
    """
    raw = (text or "").strip()
    if not raw:
        return "", "empty"

    if reject_noise:
        for pat in _NOISE_PATTERNS:
            if pat.search(raw):
                return "", "noise_traceback_or_transient"

    if len(raw) > 2000:
        return "", "too_long_transient_dump"

    cleaned = raw
    had_secret = False
    for label, pat in _SECRET_PATTERNS:
        if pat.search(cleaned):
            had_secret = True
            cleaned = pat.sub(f"[REDACTED:{label}]", cleaned)

    # Refuse secret-only strings cleanly
    if had_secret and len(re.sub(r"\[REDACTED:[^\]]+\]", "", cleaned).strip(" .,:;-")) < 6:
        return "", "secret_only"

    cleaned = re.sub(r"[ \t]+", " ", cleaned).strip()
    return (cleaned, "contains_secret") if had_secret else (cleaned, "")


def _estimate_tokens(text: str) -> int:
    return max(1, (len(text or "") + 3) // 4) if text else 0


def _slugify(name: str, fallback: str = "general") -> str:
    s = re.sub(r"[^a-z0-9_.\-]+", "_", (name or "").strip().lower()).strip("_")
    s = re.sub(r"_+", "_", s)[:48]
    return s or fallback


def normalize_memory_id(raw_id: str) -> str:
    s = (raw_id or "").strip().lower().replace("\\", "/").strip("/")
    if any(s.startswith(p) for p in _ALLOWED_PREFIXES):
        prefix, rest = s.split("/", 1)
        return f"{prefix}/{_slugify(rest, 'main')}"
    return f"topics/{_slugify(s, 'general')}"


def _fts_query_from_text(text: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]{2,}", (text or "").lower())
    stop = {
        "the", "and", "for", "that", "this", "with", "from", "have", "what",
        "your", "about", "remember", "forget", "please", "into", "when", "then",
        "can", "you", "are", "was", "were", "will", "would", "could", "should",
        "did", "does", "work", "continue", "where", "left", "off", "stop", "doing",
        "just", "now", "here", "there", "been", "how", "why", "who",
    }
    terms = [t for t in dict.fromkeys(tokens) if t not in stop][:12]
    if not terms:
        return ""
    return " OR ".join(f'"{t}"*' for t in terms)


def _split_bullets(content: str) -> list[str]:
    out: list[str] = []
    for line in (content or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("- "):
            out.append(s[2:].strip())
        elif s.startswith("* "):
            out.append(s[2:].strip())
        else:
            out.append(s)
    return out


def _bullet_key(line: str) -> str:
    """Extract normalized key prefix before ':' for in-place contradiction overwrites."""
    if ":" in line:
        k = line.split(":", 1)[0].strip().lower()
        k = re.sub(r"[^a-z0-9 ]+", "", k).strip()
        if 2 <= len(k) <= 32:
            return k
    return ""


def _merge_bullets(existing_content: str, new_lines: list[str], max_bullets: int = 16) -> str:
    """Merge new fact bullets into existing structured bullets, overwriting matching keys."""
    cur = _split_bullets(existing_content)
    for raw_line in new_lines:
        clean = raw_line.strip().lstrip("-* ").strip()
        if not clean:
            continue
        nk = _bullet_key(clean)
        replaced = False
        for idx, prev in enumerate(cur):
            pk = _bullet_key(prev)
            if nk and pk and nk == pk:
                cur[idx] = clean
                replaced = True
                break
            if prev.strip().lower() == clean.lower():
                replaced = True
                break
        if not replaced:
            cur.append(clean)
    # Keep newest/densest bullets capped so entries never bloat
    if len(cur) > max_bullets:
        cur = cur[-max_bullets:]
    return "\n".join(f"- {b}" for b in cur)


def _make_dense_description(memory_id: str, content: str, explicit_desc: str = "") -> str:
    if explicit_desc.strip():
        return re.sub(r"\s+", " ", explicit_desc).strip()[:220]
    bullets = _split_bullets(content)
    if not bullets:
        return memory_id
    summary = "; ".join(bullets[:3])
    return summary[:220]


def _infer_legacy_memory_id(category: str, topic_key: str, content: str) -> str:
    cat = (category or "").strip().lower()
    tk = _slugify(topic_key or "", "")
    if cat == "profile":
        return "profile/main"
    if cat == "preference":
        return "preferences/style"
    if cat == "correction":
        return "rules/never_do"
    if cat == "project":
        return f"projects/{tk or _slugify(content[:24], 'active')}"
    if cat == "workflow":
        return f"setup/{tk or 'workflow'}"
    return f"topics/{tk or _slugify(content[:24], 'general')}"


# ── Deterministic Fact Extraction Rules ───────────────────────────────────────

def _extract_structured_updates(user_text: str) -> list[tuple[str, str]]:
    """Return ``[(memory_id, bullet_line), ...]`` from a user turn."""
    txt = (user_text or "").strip()
    if not txt or len(txt) > 900:
        return []
    _, reason = redact_and_filter(txt)
    if reason in ("noise_traceback_or_transient", "too_long_transient_dump", "secret_only"):
        return []

    updates: list[tuple[str, str]] = []

    m = re.search(r"(?i)\b(?:my name is|call me)\s+([A-Z][a-zA-Z\-']{1,30}(?:\s+[A-Z][a-zA-Z\-']{1,30})?)", txt)
    if m:
        updates.append(("profile/main", f"Name: {m.group(1).strip()}"))

    m = re.search(r"(?i)\bmy\s+(?:main\s+|primary\s+)?(?:stack|languages?)\s+(?:is|are)\s+([^.!?\n]{2,100})", txt)
    if m:
        updates.append(("profile/main", f"Stack: {m.group(1).strip().rstrip('.,;')}"))

    m = re.search(r"(?i)\bi\s+(?:use|prefer|switched to|moved to)\s+(vs\s*code|vscode|neovim|nvim|vim|pycharm|zed|sublime|kate|cursor|antigravity|intellij|rider|emacs)\b", txt)
    if m:
        updates.append(("preferences/style", f"Preferred editor: {m.group(1).strip()}"))

    m = re.search(r"(?i)\b(?:i\s+prefer|always\s+give\s+me|keep\s+answers?)\s+((?:short|concise|brief|detailed|step[\s\-]by[\s\-]step|bullet(?:ed)?|direct|no[\s\-]filler)[^.!?\n]{0,80})", txt)
    if m:
        updates.append(("preferences/style", f"Answer style: {m.group(1).strip().rstrip('.,;')}"))

    m = re.search(r"(?i)\bi(?:'m| am)\s+(?:on|running|using)\s+((?:windows\s*\d*|endeavouros|arch(?:\s+linux)?|ubuntu|fedora|debian|kde(?:\s+plasma)?|wayland|x11|macos|mac\s+os)[^.!?\n]{0,60})", txt)
    if m:
        os_val = m.group(1).strip().rstrip(".,;")
        os_key = "windows" if "win" in os_val.lower() else ("macos" if "mac" in os_val.lower() else "linux")
        updates.append((f"setup/{os_key}", f"OS setup: {os_val}"))

    m = re.search(r"(?i)\bi(?:'m| am)\s+(?:working on|building|developing)\s+([^.!?\n]{3,120})", txt)
    if m:
        proj_raw = m.group(1).strip().rstrip(".,;")
        proj_slug = _slugify(proj_raw.split(" using ")[0].split(" with ")[0][:32], "active")
        updates.append((f"projects/{proj_slug}", f"Project: {proj_raw}"))

    m = re.search(r"(?i)\b(?:the\s+)?(.{2,40}?)\s+bug\s+is\s+(?:now\s+)?fixed\b", txt)
    if m:
        slug = _slugify(m.group(1), "general")
        updates.append((f"projects/{slug}", f"Bug status: {m.group(1).strip()} fixed"))

    m = re.search(r"(?i)\bi(?:'m| am)\s+(?:studying|learning|revising|preparing for)\s+([^.!?\n]{3,120})", txt)
    if m:
        subj = m.group(1).strip().rstrip(".,;")
        updates.append((f"topics/{_slugify(subj[:32], 'study')}", f"Studying: {subj}"))

    # Explicit negative-rule / correction phrasing
    m = re.search(r"(?i)(?:actually,?\s+(?:i\s+(?:use|prefer|switched to)|it(?:'s| is))|no,?\s+i\s+(?:use|prefer))\s+([^.!?\n]{3,140})", txt)
    if m:
        val = m.group(1).strip().rstrip(".,;")
        if not any(u[0] == "preferences/style" for u in updates):
            updates.append(("preferences/style", f"Correction: {val}"))

    m = re.search(r"(?i)\bstop\s+doing\s+([^.!?\n]{3,120})", txt)
    if m:
        rule = m.group(1).strip().rstrip(".,;")
        updates.append(("rules/never_do", f"Never do: {rule}"))

    return updates


@dataclass
class MemoryEntry:
    memory_id: str
    description: str
    content: str
    updated_at: float
    access_count: int = 0
    pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "memory_id": self.memory_id,
            "description": self.description,
            "content": self.content,
            "updated_at": self.updated_at,
            "access_count": self.access_count,
            "pinned": self.pinned,
        }


class MemoryEngine:
    """Seamless single-assistant structured SQLite + FTS5 knowledge base & continuity engine."""

    _MAX_RECENT_DIGESTS = 30
    _RECENT_RETENTION_S = 7 * 24 * 3600

    def __init__(self, db_path: Optional[Path] = None) -> None:
        self._db_path = Path(db_path) if db_path is not None else get_memory_db_path()
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._fts_enabled = False
        self._init_or_migrate_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    @property
    def fts_enabled(self) -> bool:
        return self._fts_enabled

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self._db_path), timeout=5.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _create_v2_tables(self, conn: sqlite3.Connection) -> None:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS memory_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS memories (
                memory_id TEXT PRIMARY KEY,
                description TEXT NOT NULL DEFAULT '',
                content TEXT NOT NULL DEFAULT '',
                updated_at REAL NOT NULL,
                access_count INTEGER NOT NULL DEFAULT 0,
                pinned INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS recent_context (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                topic TEXT NOT NULL DEFAULT 'general',
                summary TEXT NOT NULL,
                app_context TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_recent_context_ts
                ON recent_context(created_at DESC);
            """
        )
        self._create_fts(conn)
        conn.execute(
            "INSERT OR REPLACE INTO memory_meta(key, value) VALUES ('schema_version', '2')"
        )

    def _create_fts(self, conn: sqlite3.Connection) -> None:
        try:
            conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id,
                    description,
                    content,
                    content='memories',
                    content_rowid='rowid'
                );

                CREATE TRIGGER IF NOT EXISTS memories_ai AFTER INSERT ON memories BEGIN
                    INSERT INTO memories_fts(rowid, memory_id, description, content)
                    VALUES (new.rowid, new.memory_id, new.description, new.content);
                END;

                CREATE TRIGGER IF NOT EXISTS memories_ad AFTER DELETE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, memory_id, description, content)
                    VALUES ('delete', old.rowid, old.memory_id, old.description, old.content);
                END;

                CREATE TRIGGER IF NOT EXISTS memories_au AFTER UPDATE ON memories BEGIN
                    INSERT INTO memories_fts(memories_fts, rowid, memory_id, description, content)
                    VALUES ('delete', old.rowid, old.memory_id, old.description, old.content);
                    INSERT INTO memories_fts(rowid, memory_id, description, content)
                    VALUES (new.rowid, new.memory_id, new.description, new.content);
                END;
                """
            )
            self._fts_enabled = True
        except sqlite3.OperationalError as exc:
            log.warning("SQLite FTS5 unavailable, falling back to LIKE search: %s", exc)
            self._fts_enabled = False

    def _init_or_migrate_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                # Detect legacy v1 memories table (integer id, category, topic_key)
                cols = {
                    str(r["name"])
                    for r in conn.execute("PRAGMA table_info(memories)").fetchall()
                }
                if cols and "memory_id" not in cols:
                    log.info("Migrating legacy memories table to v2 structured schema...")
                    legacy_rows = conn.execute("SELECT * FROM memories ORDER BY updated_at ASC").fetchall()
                    legacy_msgs: list[sqlite3.Row] = []
                    has_msgs = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='messages'"
                    ).fetchone()
                    if has_msgs:
                        legacy_msgs = conn.execute(
                            "SELECT role, content, created_at FROM messages ORDER BY id DESC LIMIT 12"
                        ).fetchall()

                    for trig in ("memories_ai", "memories_ad", "memories_au"):
                        conn.execute(f"DROP TRIGGER IF EXISTS {trig}")
                    conn.execute("DROP TABLE IF EXISTS memories_fts")
                    conn.execute("DROP TABLE IF EXISTS memories")
                    conn.execute("DROP TABLE IF EXISTS messages")
                    conn.execute("DROP TABLE IF EXISTS sessions")
                    self._create_v2_tables(conn)

                    # Migrate valid non-secret rows cleanly
                    for row in legacy_rows:
                        txt = str(row["content"] or "").strip()
                        cleaned, reason = redact_and_filter(txt)
                        if reason:
                            continue
                        mid = _infer_legacy_memory_id(
                            str(row["category"] if "category" in row.keys() else ""),
                            str(row["topic_key"] if "topic_key" in row.keys() else ""),
                            cleaned,
                        )
                        pinned = bool(row["pinned"]) if "pinned" in row.keys() else False
                        self._upsert_entry_conn(conn, mid, [cleaned], pinned=pinned)

                    for mrow in reversed(legacy_msgs):
                        snippet = re.sub(r"\s+", " ", str(mrow["content"] or "")).strip()[:180]
                        cleaned, reason = redact_and_filter(snippet)
                        if not reason and cleaned:
                            who = "User" if mrow["role"] == "user" else "BT"
                            conn.execute(
                                "INSERT INTO recent_context(topic, summary, app_context, created_at) "
                                "VALUES (?, ?, '', ?)",
                                ("migrated", f"{who}: {cleaned}", float(mrow["created_at"] or time.time())),
                            )
                else:
                    # Clean away obsolete session tables if left behind
                    conn.execute("DROP TABLE IF EXISTS messages")
                    conn.execute("DROP TABLE IF EXISTS sessions")
                    self._create_v2_tables(conn)

                conn.commit()
            finally:
                conn.close()

    # ── Structured Living Entries (CRUD + Merge + Contradiction Overwrite) ────

    def _row_to_entry(self, row: sqlite3.Row) -> MemoryEntry:
        return MemoryEntry(
            memory_id=str(row["memory_id"]),
            description=str(row["description"] or ""),
            content=str(row["content"] or ""),
            updated_at=float(row["updated_at"]),
            access_count=int(row["access_count"] or 0),
            pinned=bool(row["pinned"]),
        )

    def _upsert_entry_conn(
        self,
        conn: sqlite3.Connection,
        memory_id: str,
        bullet_lines: list[str],
        *,
        description: str = "",
        pinned: bool = False,
        replace_content: bool = False,
    ) -> tuple[MemoryEntry, str]:
        mid = normalize_memory_id(memory_id)
        now = time.time()
        existing = conn.execute(
            "SELECT * FROM memories WHERE memory_id = ?", (mid,)
        ).fetchone()

        if existing is not None:
            if replace_content:
                merged = "\n".join(f"- {b.strip().lstrip('-* ').strip()}" for b in bullet_lines if b.strip())
            else:
                merged = _merge_bullets(str(existing["content"] or ""), bullet_lines)
            new_desc = _make_dense_description(mid, merged, description)
            new_pin = 1 if (pinned or int(existing["pinned"])) else 0
            conn.execute(
                "UPDATE memories SET description = ?, content = ?, updated_at = ?, pinned = ? "
                "WHERE memory_id = ?",
                (new_desc, merged, now, new_pin, mid),
            )
            row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
            return self._row_to_entry(row), "updated"

        merged = _merge_bullets("", bullet_lines)
        new_desc = _make_dense_description(mid, merged, description)
        conn.execute(
            "INSERT INTO memories(memory_id, description, content, updated_at, access_count, pinned) "
            "VALUES (?, ?, ?, ?, 0, ?)",
            (mid, new_desc, merged, now, 1 if pinned else 0),
        )
        row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
        return self._row_to_entry(row), "created"

    def upsert_memory(
        self,
        memory_id: str,
        content: str,
        *,
        description: str = "",
        pinned: bool = False,
        replace_content: bool = False,
    ) -> tuple[Optional[MemoryEntry], str]:
        """Validate, redact secrets/noise, merge in-place by `memory_id`."""
        bullets = _split_bullets(content)
        clean_bullets: list[str] = []
        for b in bullets:
            cleaned, reason = redact_and_filter(b)
            if reason == "contains_secret":
                return None, "rejected:secret_detected"
            if reason:
                return None, f"rejected:{reason}"
            if cleaned:
                clean_bullets.append(cleaned)
        if not clean_bullets:
            return None, "rejected:empty"

        if description:
            d_clean, d_reason = redact_and_filter(description)
            if d_reason == "contains_secret":
                return None, "rejected:secret_detected"
            description = d_clean if not d_reason else ""

        with self._lock:
            conn = self._connect()
            try:
                entry, status = self._upsert_entry_conn(
                    conn,
                    memory_id,
                    clean_bullets,
                    description=description,
                    pinned=pinned,
                    replace_content=replace_content,
                )
                conn.commit()
                return entry, status
            finally:
                conn.close()

    def get_memory(self, memory_id: str) -> Optional[MemoryEntry]:
        mid = normalize_memory_id(memory_id)
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (mid,)).fetchone()
                return self._row_to_entry(row) if row else None
            finally:
                conn.close()

    def list_memories(self, query: str = "", prefix: str = "", limit: int = 100) -> list[MemoryEntry]:
        return self.search_memories(query, prefix=prefix, limit=limit)

    def search_memories(self, query: str = "", prefix: str = "", limit: int = 10) -> list[MemoryEntry]:
        q = (query or "").strip()
        pfx = (prefix or "").strip().lower()
        lim = max(1, int(limit))
        with self._lock:
            conn = self._connect()
            try:
                if not q:
                    if pfx:
                        rows = conn.execute(
                            "SELECT * FROM memories WHERE memory_id LIKE ? "
                            "ORDER BY pinned DESC, updated_at DESC LIMIT ?",
                            (f"{pfx}%", lim),
                        ).fetchall()
                    else:
                        rows = conn.execute(
                            "SELECT * FROM memories ORDER BY pinned DESC, updated_at DESC LIMIT ?",
                            (lim,),
                        ).fetchall()
                    return [self._row_to_entry(r) for r in rows]

                fts_q = _fts_query_from_text(q)
                if self._fts_enabled and fts_q:
                    try:
                        if pfx:
                            rows = conn.execute(
                                "SELECT m.* FROM memories_fts f "
                                "JOIN memories m ON m.rowid = f.rowid "
                                "WHERE memories_fts MATCH ? AND m.memory_id LIKE ? "
                                "ORDER BY m.pinned DESC, bm25(memories_fts), m.updated_at DESC LIMIT ?",
                                (fts_q, f"{pfx}%", lim),
                            ).fetchall()
                        else:
                            rows = conn.execute(
                                "SELECT m.* FROM memories_fts f "
                                "JOIN memories m ON m.rowid = f.rowid "
                                "WHERE memories_fts MATCH ? "
                                "ORDER BY m.pinned DESC, bm25(memories_fts), m.updated_at DESC LIMIT ?",
                                (fts_q, lim),
                            ).fetchall()
                        if rows:
                            return [self._row_to_entry(r) for r in rows]
                    except sqlite3.OperationalError:
                        pass

                like = f"%{q}%"
                if pfx:
                    rows = conn.execute(
                        "SELECT * FROM memories WHERE memory_id LIKE ? AND "
                        "(memory_id LIKE ? OR description LIKE ? OR content LIKE ?) "
                        "ORDER BY pinned DESC, updated_at DESC LIMIT ?",
                        (f"{pfx}%", like, like, like, lim),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT * FROM memories WHERE memory_id LIKE ? OR description LIKE ? OR content LIKE ? "
                        "ORDER BY pinned DESC, updated_at DESC LIMIT ?",
                        (like, like, like, lim),
                    ).fetchall()
                return [self._row_to_entry(r) for r in rows]
            finally:
                conn.close()

    def set_pinned(self, memory_id: str, pinned: bool) -> bool:
        mid = normalize_memory_id(memory_id)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute(
                    "UPDATE memories SET pinned = ?, updated_at = ? WHERE memory_id = ?",
                    (1 if pinned else 0, time.time(), mid),
                )
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def delete_memory(self, memory_id: str) -> bool:
        mid = normalize_memory_id(memory_id)
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM memories WHERE memory_id = ?", (mid,))
                conn.commit()
                return cur.rowcount > 0
            finally:
                conn.close()

    def wipe_all_memories(self) -> int:
        with self._lock:
            conn = self._connect()
            try:
                cur = conn.execute("DELETE FROM memories")
                conn.execute("DELETE FROM recent_context")
                conn.commit()
                return int(cur.rowcount or 0)
            finally:
                conn.close()

    def _get_banned_terms(self, conn: sqlite3.Connection) -> list[str]:
        row = conn.execute("SELECT content FROM memories WHERE memory_id = 'rules/never_do'").fetchone()
        if not row:
            return []
        terms: list[str] = []
        for b in _split_bullets(str(row["content"] or "")):
            m = re.match(r"(?i)(?:forgotten\s*/\s*do not re-infer|never\s+(?:mention|store|re-infer)|forget)\s*:\s*(.+)", b)
            if m:
                t = m.group(1).strip().lower()
                if len(t) >= 2:
                    terms.append(t)
        return terms

    def _violates_never_do(self, text: str, banned_terms: list[str]) -> bool:
        low = (text or "").lower()
        return any(term in low for term in banned_terms)

    def forget_topic(self, target: str, *, record_rule: bool = True) -> int:
        """Delete matching memories/bullets AND prune recent_context, recording a never_do rule."""
        clean_target = (target or "").strip().rstrip(".!?")
        if not clean_target:
            return 0
        low_t = clean_target.lower()
        removed = 0

        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute("SELECT * FROM memories").fetchall()
                for row in rows:
                    mid = str(row["memory_id"])
                    if mid == "rules/never_do":
                        continue
                    bullets = _split_bullets(str(row["content"] or ""))
                    kept = [b for b in bullets if low_t not in b.lower() and low_t not in mid.lower()]
                    if len(kept) < len(bullets) or low_t in mid.lower():
                        if not kept or low_t in mid.lower():
                            conn.execute("DELETE FROM memories WHERE memory_id = ?", (mid,))
                            removed += 1
                        else:
                            new_content = "\n".join(f"- {b}" for b in kept)
                            new_desc = _make_dense_description(mid, new_content)
                            conn.execute(
                                "UPDATE memories SET description = ?, content = ?, updated_at = ? WHERE memory_id = ?",
                                (new_desc, new_content, time.time(), mid),
                            )
                            removed += (len(bullets) - len(kept))

                # Prune matching rolling continuity entries too
                cur_rc = conn.execute(
                    "DELETE FROM recent_context WHERE lower(summary) LIKE ? OR lower(topic) LIKE ?",
                    (f"%{low_t}%", f"%{low_t}%"),
                )
                removed += int(cur_rc.rowcount or 0)

                if record_rule:
                    self._upsert_entry_conn(
                        conn,
                        "rules/never_do",
                        [f"Forgotten / do not re-infer: {clean_target}"],
                        pinned=True,
                    )
                conn.commit()
            finally:
                conn.close()
        return removed

    # ── Rolling Recent Context Digest ─────────────────────────────────────────

    def append_recent_context(self, summary: str, *, topic: str = "general", app_context: str = "") -> bool:
        cleaned, reason = redact_and_filter(summary)
        if reason == "contains_secret" or (reason and reason != ""):
            return False
        now = time.time()
        clean_topic = _slugify(topic, "general")
        clean_app = re.sub(r"\s+", " ", (app_context or "")).strip()[:80]
        with self._lock:
            conn = self._connect()
            try:
                # Never re-record forgotten topics in recent_context
                if self._violates_never_do(cleaned, self._get_banned_terms(conn)):
                    return False

                # Merge if the latest digest has the exact same topic within 10 minutes
                last = conn.execute(
                    "SELECT id, topic, created_at FROM recent_context ORDER BY created_at DESC LIMIT 1"
                ).fetchone()
                if last and str(last["topic"]) == clean_topic and (now - float(last["created_at"])) < 600:
                    conn.execute(
                        "UPDATE recent_context SET summary = ?, app_context = ?, created_at = ? WHERE id = ?",
                        (cleaned[:320], clean_app, now, int(last["id"])),
                    )
                else:
                    conn.execute(
                        "INSERT INTO recent_context(topic, summary, app_context, created_at) VALUES (?, ?, ?, ?)",
                        (clean_topic, cleaned[:320], clean_app, now),
                    )

                # Prune old entries (> 7 days) and cap rolling count
                cutoff = now - self._RECENT_RETENTION_S
                conn.execute("DELETE FROM recent_context WHERE created_at < ?", (cutoff,))
                conn.execute(
                    "DELETE FROM recent_context WHERE id NOT IN ("
                    "  SELECT id FROM recent_context ORDER BY created_at DESC LIMIT ?"
                    ")",
                    (self._MAX_RECENT_DIGESTS,),
                )
                conn.commit()
                return True
            finally:
                conn.close()

    def get_recent_context(self, limit: int = 6) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                banned = self._get_banned_terms(conn)
                rows = conn.execute(
                    "SELECT * FROM recent_context ORDER BY created_at DESC LIMIT ?",
                    (max(1, int(limit)) * 2,),
                ).fetchall()
                out = [
                    dict(r)
                    for r in rows
                    if not self._violates_never_do(str(r["summary"] or ""), banned)
                ][:int(limit)]
                out.reverse()
                return out
            finally:
                conn.close()

    # ── Two-Stage Selective Recall ────────────────────────────────────────────

    def recall_for_prompt(
        self,
        *,
        user_query: str,
        active_ctx: str = "",
        base_system_prompt: str = "",
        total_token_budget: int = 4096,
        memory_token_cap: int = 550,
        recent_token_cap: int = 350,
        max_topic_matches: int = 4,
    ) -> str:
        """Two-stage selective recall:
        1. Index scan: core entries (`profile/main`, `preferences/style`, `rules/never_do`)
           + top 2–4 FTS5 matches using `user_query` + `active_ctx`.
        2. Selective injection inside strict token budget + natural-usage instruction.
        """
        selected: list[MemoryEntry] = []
        seen: set[str] = set()
        query_combined = f"{user_query} {active_ctx}".strip()

        with self._lock:
            conn = self._connect()
            try:
                banned = self._get_banned_terms(conn)
                # Core high-priority entries always checked first
                for cid in CORE_MEMORY_IDS:
                    row = conn.execute("SELECT * FROM memories WHERE memory_id = ?", (cid,)).fetchone()
                    if row:
                        selected.append(self._row_to_entry(row))
                        seen.add(cid)

                # Stage 1: FTS5 topic matches (top 2-4)
                matches: list[MemoryEntry] = []
                fts_q = _fts_query_from_text(query_combined)
                if self._fts_enabled and fts_q:
                    try:
                        rows = conn.execute(
                            "SELECT m.* FROM memories_fts f "
                            "JOIN memories m ON m.rowid = f.rowid "
                            "WHERE memories_fts MATCH ? "
                            "ORDER BY m.pinned DESC, bm25(memories_fts), m.updated_at DESC LIMIT ?",
                            (fts_q, max_topic_matches + len(CORE_MEMORY_IDS)),
                        ).fetchall()
                        matches = [self._row_to_entry(r) for r in rows]
                    except sqlite3.OperationalError:
                        matches = []

                added_topics = 0
                bumped_ids: list[str] = []
                for m in matches:
                    if m.memory_id in seen:
                        continue
                    if self._violates_never_do(m.content, banned) and m.memory_id != "rules/never_do":
                        continue
                    selected.append(m)
                    seen.add(m.memory_id)
                    bumped_ids.append(m.memory_id)
                    added_topics += 1
                    if added_topics >= max_topic_matches:
                        break

                if bumped_ids:
                    placeholders = ",".join("?" for _ in bumped_ids)
                    conn.execute(
                        f"UPDATE memories SET access_count = access_count + 1 WHERE memory_id IN ({placeholders})",
                        bumped_ids,
                    )
                    conn.commit()
            finally:
                conn.close()

        # Stage 2: Selective injection respecting strict token budget
        sys_parts: list[str] = [base_system_prompt.strip()] if base_system_prompt.strip() else []
        remaining = max(512, int(total_token_budget) - _estimate_tokens("\n\n".join(sys_parts)))

        mem_budget = min(memory_token_cap, max(120, remaining // 3))
        mem_blocks: list[str] = []
        used = 0
        for e in selected:
            block = f"[{e.memory_id}]\n{e.content}"
            toks = _estimate_tokens(block)
            if used + toks > mem_budget and mem_blocks:
                continue
            mem_blocks.append(block)
            used += toks
        if mem_blocks:
            sys_parts.append(
                "[BACKGROUND CONTEXT — USE NATURALLY & SILENTLY]\n"
                "Never say 'according to my memory database' or bring up unrelated context.\n"
                + "\n\n".join(mem_blocks)
            )
            remaining -= used

        recent = self.get_recent_context(limit=6)
        if recent:
            rec_budget = min(recent_token_cap, max(80, remaining // 4))
            rec_lines: list[str] = []
            rused = 0
            for r in reversed(recent):
                line = f"- {r['summary']}"
                toks = _estimate_tokens(line)
                if rused + toks > rec_budget and rec_lines:
                    break
                rec_lines.append(line)
                rused += toks
            rec_lines.reverse()
            if rec_lines:
                sys_parts.append("[RECENT WORK CONTINUITY]\n" + "\n".join(rec_lines))

        return "\n\n".join(sys_parts)

    # ── Natural Chat Memory Commands ──────────────────────────────────────────

    def handle_memory_command(self, text: str) -> Optional[str]:
        raw = (text or "").strip()
        low = raw.lower()

        # 1. "Remember that ..." / "Remember: ..."
        m_rem = re.match(r"(?i)^(?:please\s+)?remember(?:\s+that|\s*:\s*|\s+this\s*:?\s+)(.+)$", raw)
        if m_rem:
            fact = m_rem.group(1).strip()
            mid = _infer_target_memory_id(fact)
            entry, status = self.upsert_memory(mid, fact, pinned=True)
            if entry is None:
                if "secret" in status:
                    return "I did not save that because it looks like it contains a secret, password, or API key."
                return f"Could not save memory ({status.replace('rejected:', '')})."
            verb = "Updated" if status == "updated" else "Saved"
            return f"{verb} under `{entry.memory_id}`: {fact}"

        # 2. "Forget X" / "Forget about X" / "Stop doing Y"
        m_fgt = re.match(r"(?i)^(?:please\s+)?forget(?:\s+about|\s+that|\s*:?\s+)(.+)$", raw)
        if m_fgt:
            target = m_fgt.group(1).strip().rstrip(".!?")
            if not target:
                return "Tell me what you want me to forget."
            deleted = self.forget_topic(target, record_rule=True)
            return f"Forgotten ({deleted} removed) and added a do-not-repeat rule for '{target}'."

        m_stop = re.match(r"(?i)^(?:please\s+)?stop\s+(?:doing\s+)?(.+)$", raw)
        if m_stop and len(m_stop.group(1).strip()) >= 4:
            rule = m_stop.group(1).strip().rstrip(".!?")
            entry, status = self.upsert_memory("rules/never_do", f"Never do: {rule}", pinned=True)
            if entry is not None:
                return f"Understood — added rule under `rules/never_do`: Never do: {rule}"

        # 3. "What do you remember about me?"
        if re.match(
            r"(?i)^(?:what\s+do\s+you\s+remember(?:\s+about\s+me)?|show\s+(?:my\s+)?memor(?:y|ies)|list\s+(?:my\s+)?memor(?:y|ies))\s*[?.!]*$",
            low,
        ):
            entries = self.list_memories(limit=50)
            if not entries:
                return "I don't have any saved context yet. Just chat normally or say 'Remember that ...'."
            lines = ["Here is what I keep in mind:"]
            for e in entries:
                pin = " [PINNED]" if e.pinned else ""
                lines.append(f"\n[{e.memory_id}]{pin}\n{e.content}")
            recent = self.get_recent_context(limit=4)
            if recent:
                lines.append("\n[recent_context]")
                for r in recent:
                    lines.append(f"- {r['summary']}")
            return "\n".join(lines)

        return None

    # ── Async Background Consolidation & Learning (0ms Latency) ───────────────

    def consolidate_turn(self, user_text: str, assistant_text: str = "", active_ctx: str = "") -> int:
        """Synchronously extract, deduplicate, respect `rules/never_do`, and append rolling digest."""
        saved = 0
        with self._lock:
            conn = self._connect()
            try:
                banned = self._get_banned_terms(conn)
            finally:
                conn.close()

        updates = _extract_structured_updates(user_text)
        for mid, bullet in updates:
            if mid != "rules/never_do" and self._violates_never_do(bullet, banned):
                continue
            entry, status = self.upsert_memory(mid, bullet, pinned=(mid in CORE_MEMORY_IDS))
            if entry is not None and status in ("created", "updated"):
                saved += 1

        # Update rolling continuity digest for substantive turns
        u_clean = re.sub(r"\s+", " ", (user_text or "")).strip()
        a_clean = re.sub(r"\s+", " ", (assistant_text or "")).strip()
        if len(u_clean) >= 8 and not re.match(r"(?i)^(hi|hey|hello|ok|thanks|yes|no|bye)\b", u_clean):
            topic = _infer_digest_topic(u_clean, active_ctx)
            digest = f"Pilot: {u_clean[:120]}"
            if a_clean:
                digest += f" -> {a_clean[:140]}"
            self.append_recent_context(digest, topic=topic, app_context=active_ctx)
        return saved

    def consolidate_turn_async(self, user_text: str, assistant_text: str = "", active_ctx: str = "") -> None:
        """Non-blocking background learning worker (0ms chat latency)."""
        def _worker():
            try:
                self.consolidate_turn(user_text, assistant_text, active_ctx=active_ctx)
            except Exception as exc:
                log.debug("Background memory consolidation skipped: %s", exc)

        threading.Thread(target=_worker, daemon=True, name="bt-mem-consolidate").start()


def _infer_target_memory_id(fact: str) -> str:
    low = (fact or "").lower()
    if any(w in low for w in ("never", "stop doing", "don't ", "do not ")):
        return "rules/never_do"
    if any(w in low for w in ("prefer", "short", "concise", "brief", "detailed", "bullet", "tone", "editor", "vscode", "neovim", "vim", "pycharm", "cursor")):
        return "preferences/style"
    if any(w in low for w in ("windows", "linux", "endeavour", "arch", "ubuntu", "fedora", "macos", "kde", "wayland", "x11", "gpu", "laptop")):
        os_key = "windows" if "win" in low else ("macos" if "mac" in low else "linux")
        return f"setup/{os_key}"
    if any(w in low for w in ("project", "repo", "bt-7274", "bt_7274", "building", "app")):
        m = re.search(r"\b(bt[\-_]?7274|[a-z][a-z0-9_\-]{2,20})\b", low)
        slug = _slugify(m.group(1) if m else "active", "active")
        return f"projects/{slug}"
    if any(w in low for w in ("name is", "call me", "stack", "developer", "student")):
        return "profile/main"
    return f"topics/{_slugify(fact[:28], 'general')}"


def _infer_digest_topic(user_text: str, active_ctx: str) -> str:
    low = (user_text or "").lower()
    for word in ("bt-7274", "cv2", "opencv", "aiohttp", "physics", "calculus", "chemistry", "homework", "python", "terminal", "docx", "pptx", "xlsx"):
        if word in low:
            return _slugify(word)
    if active_ctx:
        return _slugify(active_ctx.split("-")[0][:24], "general")
    return "general"


_ENGINE_SINGLETON: Optional[MemoryEngine] = None
_ENGINE_LOCK = threading.Lock()


def get_memory_engine() -> MemoryEngine:
    global _ENGINE_SINGLETON
    with _ENGINE_LOCK:
        if _ENGINE_SINGLETON is None:
            _ENGINE_SINGLETON = MemoryEngine()
        return _ENGINE_SINGLETON
