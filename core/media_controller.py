"""Cross-platform, non-blocking OS media player controller for BT-7274.

Public API (identical on Linux, Windows, and macOS):
    - MediaState dataclass
    - MediaController:
        get_state() -> MediaState
        play_pause() -> bool
        next_track() -> bool
        previous_track() -> bool
        seek(position_sec: float) -> bool
        set_volume(volume: float) -> bool
    - get_media_controller() -> MediaController

Design guarantees:
    - Zero-crash isolation: every D-Bus / playerctl / gdbus / WinRT / osascript
      and artwork call is wrapped in try/except with short timeouts.
    - Non-blocking artwork: https:// artwork URLs are downloaded on a background
      daemon thread and cached in a bounded LRU map so covers are never
      re-fetched on every poll.
    - Zero console popups on Windows (CREATE_NO_WINDOW + SW_HIDE).
    - Zero chat / activity log spam.
"""

from __future__ import annotations

import asyncio
import collections
import ctypes
import hashlib
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, replace
from typing import Any, Callable, Optional

_SYSTEM = platform.system()
_IS_WIN = _SYSTEM == "Windows"
_IS_LINUX = _SYSTEM == "Linux"
_IS_MAC = _SYSTEM == "Darwin"

_SUBPROC_TIMEOUT = 1.5
_ART_TIMEOUT = 3.0
_ART_MAX_BYTES = 5 * 1024 * 1024  # 5 MB safety cap
_ART_CACHE_MAX = 24
_ART_FAIL_TTL = 60.0  # seconds before retrying a failed URL

_WIN_SUBPROC_KW: dict[str, Any] = {}
if _IS_WIN:
    _si = subprocess.STARTUPINFO()
    _si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    _si.wShowWindow = 0  # SW_HIDE
    _WIN_SUBPROC_KW = {
        "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
        "startupinfo": _si,
    }


def _safe_run(args: list[str], timeout: float = _SUBPROC_TIMEOUT) -> Optional[subprocess.CompletedProcess]:
    """Run a short-lived subprocess silently without ever showing a console window."""
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            stdin=subprocess.DEVNULL,
            **_WIN_SUBPROC_KW,
        )
    except Exception:
        return None


# Friendly display labels for common players/AUMIDs/MPRIS bus names
_APP_LABELS: tuple[tuple[str, str], ...] = (
    ("spotify", "Spotify"),
    ("vesktop", "Vesktop"),
    ("discord", "Discord"),
    ("firefox", "Firefox"),
    ("librewolf", "LibreWolf"),
    ("zen", "Zen"),
    ("floorp", "Floorp"),
    ("vivaldi", "Vivaldi"),
    ("brave", "Brave"),
    ("msedge", "Edge"),
    ("edge", "Edge"),
    ("opera", "Opera"),
    ("chromium", "Chromium"),
    ("chrome", "Chrome"),
    ("vlc", "VLC"),
    ("mpv", "mpv"),
    ("celluloid", "Celluloid"),
    ("rhythmbox", "Rhythmbox"),
    ("elisa", "Elisa"),
    ("strawberry", "Strawberry"),
    ("clementine", "Clementine"),
    ("audacious", "Audacious"),
    ("amberol", "Amberol"),
    ("lollypop", "Lollypop"),
    ("cmus", "cmus"),
    ("ncspot", "ncspot"),
    ("musikcube", "musikcube"),
    ("plex", "Plex"),
    ("tidal", "TIDAL"),
    ("deezer", "Deezer"),
    ("applemusic", "Music"),
    ("music.exe", "Music"),
    ("wmplayer", "WMP"),
    ("kdeconnect", "KDE Connect"),
    ("feishin", "Feishin"),
    ("youtube", "YouTube"),
)


def _format_source_app(raw: str) -> str:
    """Turn a raw player name / MPRIS instance / Windows AUMID into a clean badge."""
    if not raw:
        return ""
    low = raw.lower()
    for needle, label in _APP_LABELS:
        if needle in low:
            return label
    # Handle Windows AUMIDs like "Microsoft.ZuneMusic_8wekyb3d8bbwe!Microsoft.ZuneMusic"
    token = raw.split("!")[-1] if "!" in raw else raw
    if token.startswith("org.mpris.MediaPlayer2."):
        token = token[len("org.mpris.MediaPlayer2."):]
    token = re.sub(r"\.instance[_-]?\d+.*$", "", token, flags=re.IGNORECASE)
    token = re.sub(r"\.exe$", "", token, flags=re.IGNORECASE)
    if "." in token:
        token = token.split(".")[-1]
    token = token.replace("_", " ").replace("-", " ").strip()
    if not token:
        return ""
    if len(token) <= 4 and token.islower():
        return token
    return token[:1].upper() + token[1:] if token.islower() else token


def _parse_float(val: Any, default: float = 0.0) -> float:
    try:
        if val is None or val == "":
            return default
        f = float(val)
        if f != f:  # NaN check
            return default
        return f
    except Exception:
        return default


def _file_url_to_path(url: str) -> str:
    if not url or not url.startswith("file://"):
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
        path = urllib.parse.unquote(parsed.path or "")
        if _IS_WIN and path.startswith("/") and len(path) >= 3 and path[2] == ":":
            path = path[1:]
        return path
    except Exception:
        return ""


@dataclass
class MediaState:
    active: bool = False
    is_playing: bool = False
    title: str = ""
    artist: str = ""
    album: str = ""
    source_app: str = ""
    player_id: str = ""
    art_url: str = ""
    art_bytes: Optional[bytes] = None
    position_sec: float = 0.0
    duration_sec: float = 0.0
    can_seek: bool = False
    can_play_pause: bool = False
    can_next: bool = False
    can_previous: bool = False
    volume: Optional[float] = None
    is_live: bool = False
    updated_at: float = 0.0

    def idle_copy(self) -> "MediaState":
        return MediaState(updated_at=time.monotonic())


class _ArtworkCache:
    """Thread-safe bounded LRU artwork cache with async HTTP(S) fetching."""

    def __init__(self, max_items: int = _ART_CACHE_MAX):
        self._max_items = max_items
        self._lock = threading.Lock()
        self._cache: "collections.OrderedDict[str, bytes]" = collections.OrderedDict()
        self._inflight: set[str] = set()
        self._failed: dict[str, float] = {}

    def get(self, key: str) -> Optional[bytes]:
        if not key:
            return None
        with self._lock:
            data = self._cache.get(key)
            if data is not None:
                self._cache.move_to_end(key)
            return data

    def put(self, key: str, data: bytes) -> None:
        if not key or not data or len(data) > _ART_MAX_BYTES:
            return
        with self._lock:
            self._cache[key] = data
            self._cache.move_to_end(key)
            self._failed.pop(key, None)
            while len(self._cache) > self._max_items:
                self._cache.popitem(last=False)

    def resolve(self, art_url: str, on_loaded: Optional[Callable[[], None]] = None) -> Optional[bytes]:
        """Return cached/local artwork bytes immediately, or trigger async fetch for http(s)."""
        if not art_url:
            return None
        cached = self.get(art_url)
        if cached is not None:
            return cached

        if art_url.startswith("file://"):
            path = _file_url_to_path(art_url)
            if path and os.path.isfile(path):
                try:
                    size = os.path.getsize(path)
                    if 0 < size <= _ART_MAX_BYTES:
                        with open(path, "rb") as fh:
                            data = fh.read(_ART_MAX_BYTES + 1)
                        if 0 < len(data) <= _ART_MAX_BYTES:
                            self.put(art_url, data)
                            return data
                except Exception:
                    return None
            return None

        if art_url.startswith(("https://", "http://")):
            now = time.monotonic()
            with self._lock:
                if art_url in self._inflight:
                    return None
                fail_at = self._failed.get(art_url)
                if fail_at is not None and (now - fail_at) < _ART_FAIL_TTL:
                    return None
                self._inflight.add(art_url)

            def _fetch():
                try:
                    req = urllib.request.Request(
                        art_url,
                        headers={"User-Agent": "BT-7274-MediaPlayer/1.0"},
                    )
                    with urllib.request.urlopen(req, timeout=_ART_TIMEOUT) as resp:
                        data = resp.read(_ART_MAX_BYTES + 1)
                    if 0 < len(data) <= _ART_MAX_BYTES:
                        self.put(art_url, data)
                        if callable(on_loaded):
                            try:
                                on_loaded()
                            except Exception:
                                pass
                    else:
                        with self._lock:
                            self._failed[art_url] = time.monotonic()
                except Exception:
                    with self._lock:
                        self._failed[art_url] = time.monotonic()
                finally:
                    with self._lock:
                        self._inflight.discard(art_url)

            threading.Thread(target=_fetch, name="bt-art-fetch", daemon=True).start()
        return None


def _player_rank(st: MediaState) -> tuple[int, int, int, int, int]:
    """Ranking key for choosing the best active media session.

    Priority:
        1. Playing > Paused
        2. Has title
        3. Has artwork URL/bytes (prefers plasma-browser-integration over raw Firefox)
        4. Has artist
        5. Has finite duration
    """
    return (
        2 if st.is_playing else (1 if st.active else 0),
        1 if st.title else 0,
        1 if (st.art_url or st.art_bytes) else 0,
        1 if st.artist else 0,
        1 if st.duration_sec > 0 else 0,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Linux MPRIS2 Backend (jeepney -> playerctl -> gdbus)
# ─────────────────────────────────────────────────────────────────────────────

class _LinuxMPRISBackend:
    _MPRIS_PREFIX = "org.mpris.MediaPlayer2."
    _OBJ_PATH = "/org/mpris/MediaPlayer2"
    _IFACE_ROOT = "org.mpris.MediaPlayer2"
    _IFACE_PLAYER = "org.mpris.MediaPlayer2.Player"
    _IFACE_PROPS = "org.freedesktop.DBus.Properties"

    def __init__(self, art_cache: _ArtworkCache):
        self._art = art_cache
        self._lock = threading.Lock()
        self._last_player: str = ""
        self._last_track_id: str = ""
        self._last_can_seek: dict[str, bool] = {}
        self._identity_cache: dict[str, str] = {}
        self._jeepney_ok: Optional[bool] = None
        self._playerctl_bin: Optional[str] = shutil.which("playerctl")
        self._gdbus_bin: Optional[str] = shutil.which("gdbus")
        self._on_art_ready: Optional[Callable[[], None]] = None

    def set_art_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_art_ready = cb

    def _resolve_friendly_source(self, instance: str, base_name: str, identity: str = "") -> str:
        low_inst = (instance or "").lower()
        low_base = (base_name or "").lower()
        # plasma-browser-integration exposes the real browser name in Identity (e.g. "Firefox")
        if identity and ("plasma-browser-integration" in low_inst or "plasma-browser-integration" in low_base):
            return _format_source_app(identity)
        if identity and not low_base:
            return _format_source_app(identity)
        if "plasma-browser-integration" in low_inst or "plasma-browser-integration" in low_base:
            cached = self._identity_cache.get(instance)
            if cached:
                return _format_source_app(cached)
            ident = self._probe_identity_gdbus(instance)
            if ident:
                self._identity_cache[instance] = ident
                return _format_source_app(ident)
            return "Browser"
        return _format_source_app(base_name or instance)

    def _probe_identity_gdbus(self, instance: str) -> str:
        if not self._gdbus_bin or not instance:
            return ""
        dest = instance if instance.startswith(self._MPRIS_PREFIX) else f"{self._MPRIS_PREFIX}{instance}"
        r = _safe_run(
            [
                self._gdbus_bin, "call", "--session",
                "--dest", dest,
                "--object-path", self._OBJ_PATH,
                "--method", f"{self._IFACE_PROPS}.Get",
                self._IFACE_ROOT, "Identity",
            ],
            timeout=0.8,
        )
        if not r or r.returncode != 0:
            return ""
        m = re.search(r"'([^']+)'", r.stdout)
        return m.group(1) if m else ""

    def _probe_can_seek_gdbus(self, instance: str) -> Optional[bool]:
        if not self._gdbus_bin or not instance:
            return None
        dest = instance if instance.startswith(self._MPRIS_PREFIX) else f"{self._MPRIS_PREFIX}{instance}"
        r = _safe_run(
            [
                self._gdbus_bin, "call", "--session",
                "--dest", dest,
                "--object-path", self._OBJ_PATH,
                "--method", f"{self._IFACE_PROPS}.Get",
                self._IFACE_PLAYER, "CanSeek",
            ],
            timeout=0.8,
        )
        if not r or r.returncode != 0:
            return None
        out = r.stdout.lower()
        if "true" in out:
            return True
        if "false" in out:
            return False
        return None

    # ── jeepney (pure-Python D-Bus, zero subprocess overhead) ────────────────

    def _try_jeepney(self) -> Optional[tuple[list[MediaState], str]]:
        if self._jeepney_ok is False:
            return None
        try:
            from jeepney import DBusAddress, new_method_call  # type: ignore
            from jeepney.io.blocking import open_dbus_connection  # type: ignore
        except Exception:
            self._jeepney_ok = False
            return None

        try:
            with open_dbus_connection(bus="SESSION", enable_fds=False) as conn:
                self._jeepney_ok = True
                dbus_addr = DBusAddress(
                    "/org/freedesktop/DBus",
                    bus_name="org.freedesktop.DBus",
                    interface="org.freedesktop.DBus",
                )
                msg = new_method_call(dbus_addr, "ListNames")
                reply = conn.send_and_get_reply(msg, timeout=_SUBPROC_TIMEOUT)
                names = [n for n in reply.body[0] if isinstance(n, str) and n.startswith(self._MPRIS_PREFIX)]
                candidates: list[MediaState] = []
                for bus_name in names:
                    st = self._read_jeepney_player(conn, bus_name, new_method_call, DBusAddress)
                    if st is not None:
                        candidates.append(st)
                return candidates, "jeepney"
        except Exception:
            return None

    def _read_jeepney_player(self, conn, bus_name: str, new_method_call, DBusAddress) -> Optional[MediaState]:
        try:
            props_addr = DBusAddress(self._OBJ_PATH, bus_name=bus_name, interface=self._IFACE_PROPS)
            reply = conn.send_and_get_reply(
                new_method_call(props_addr, "GetAll", "s", (self._IFACE_PLAYER,)),
                timeout=0.8,
            )
            props = {k: v[1] for k, v in (reply.body[0] or {}).items() if isinstance(v, tuple) and len(v) == 2}
            status = str(props.get("PlaybackStatus") or "Stopped")
            if status not in ("Playing", "Paused"):
                return None

            meta_raw = props.get("Metadata") or {}
            meta = {
                k: (v[1] if isinstance(v, tuple) and len(v) == 2 else v)
                for k, v in meta_raw.items()
            }
            title = str(meta.get("xesam:title") or "").strip()
            artist_val = meta.get("xesam:artist") or []
            if isinstance(artist_val, (list, tuple)):
                artist = ", ".join(str(a) for a in artist_val if a).strip()
            else:
                artist = str(artist_val).strip()
            album = str(meta.get("xesam:album") or "").strip()
            art_url = str(meta.get("mpris:artUrl") or "").strip()
            track_id = str(meta.get("mpris:trackid") or "").strip()
            length_us = _parse_float(meta.get("mpris:length"), 0.0)
            pos_us = _parse_float(props.get("Position"), 0.0)
            duration = max(0.0, length_us / 1_000_000.0) if length_us > 0 else 0.0
            position = max(0.0, pos_us / 1_000_000.0) if pos_us >= 0 else 0.0
            if duration > 0 and position > duration:
                position = duration
            can_seek = bool(props.get("CanSeek", False)) and duration > 0
            can_play = bool(props.get("CanPlay", True))
            can_pause = bool(props.get("CanPause", True))
            can_next = bool(props.get("CanGoNext", True))
            can_prev = bool(props.get("CanGoPrevious", True))
            vol = props.get("Volume")
            volume = max(0.0, min(1.0, float(vol))) if isinstance(vol, (int, float)) else None

            ident = self._identity_cache.get(bus_name, "")
            if not ident and "plasma-browser-integration" in bus_name.lower():
                try:
                    ir = conn.send_and_get_reply(
                        new_method_call(props_addr, "Get", "ss", (self._IFACE_ROOT, "Identity")),
                        timeout=0.5,
                    )
                    if ir.body and isinstance(ir.body[0], tuple):
                        ident = str(ir.body[0][1] or "")
                        self._identity_cache[bus_name] = ident
                except Exception:
                    pass

            short_name = bus_name[len(self._MPRIS_PREFIX):]
            source = self._resolve_friendly_source(short_name, short_name, identity=ident)
            art_bytes = self._art.resolve(art_url, self._on_art_ready)

            is_live = (status == "Playing" and duration <= 0)
            st = MediaState(
                active=True,
                is_playing=(status == "Playing"),
                title=title or ("Live stream" if is_live else "Unknown track"),
                artist=artist,
                album=album,
                source_app=source,
                player_id=bus_name,
                art_url=art_url,
                art_bytes=art_bytes,
                position_sec=position,
                duration_sec=duration,
                can_seek=can_seek,
                can_play_pause=(can_play or can_pause),
                can_next=can_next,
                can_previous=can_prev,
                volume=volume,
                is_live=is_live,
                updated_at=time.monotonic(),
            )
            if track_id:
                st._track_id = track_id  # type: ignore[attr-defined]
            return st
        except Exception:
            return None

    def _jeepney_call(self, method: str, signature: str = "", body: tuple = ()) -> bool:
        with self._lock:
            target = self._last_player
        if not target or not self._jeepney_ok:
            return False
        if not target.startswith(self._MPRIS_PREFIX):
            target = f"{self._MPRIS_PREFIX}{target}"
        try:
            from jeepney import DBusAddress, new_method_call  # type: ignore
            from jeepney.io.blocking import open_dbus_connection  # type: ignore
            with open_dbus_connection(bus="SESSION", enable_fds=False) as conn:
                addr = DBusAddress(self._OBJ_PATH, bus_name=target, interface=self._IFACE_PLAYER)
                msg = new_method_call(addr, method, signature or None, body)
                conn.send_and_get_reply(msg, timeout=_SUBPROC_TIMEOUT)
                return True
        except Exception:
            return False

    def _jeepney_set_volume(self, volume: float) -> bool:
        with self._lock:
            target = self._last_player
        if not target or not self._jeepney_ok:
            return False
        if not target.startswith(self._MPRIS_PREFIX):
            target = f"{self._MPRIS_PREFIX}{target}"
        try:
            from jeepney import DBusAddress, new_method_call  # type: ignore
            from jeepney.io.blocking import open_dbus_connection  # type: ignore
            with open_dbus_connection(bus="SESSION", enable_fds=False) as conn:
                addr = DBusAddress(self._OBJ_PATH, bus_name=target, interface=self._IFACE_PROPS)
                msg = new_method_call(addr, "Set", "ssv", (self._IFACE_PLAYER, "Volume", ("d", volume)))
                conn.send_and_get_reply(msg, timeout=_SUBPROC_TIMEOUT)
                return True
        except Exception:
            return False

    # ── playerctl CLI fallback ───────────────────────────────────────────────

    def _read_playerctl(self) -> Optional[list[MediaState]]:
        if not self._playerctl_bin:
            return None
        sep = "\x1f"
        fmt = sep.join([
            "{{playerInstance}}",
            "{{playerName}}",
            "{{status}}",
            "{{mpris:trackid}}",
            "{{mpris:length}}",
            "{{position}}",
            "{{mpris:artUrl}}",
            "{{xesam:title}}",
            "{{xesam:artist}}",
            "{{xesam:album}}",
            "{{volume}}",
        ])
        r = _safe_run([self._playerctl_bin, "-a", "metadata", "--format", fmt], timeout=_SUBPROC_TIMEOUT)
        if not r or r.returncode != 0 or not r.stdout.strip():
            return []

        candidates: list[MediaState] = []
        for line in r.stdout.splitlines():
            parts = line.split(sep)
            if len(parts) < 11:
                continue
            inst, pname, status, track_id, len_s, pos_s, art_url, title, artist, album, vol_s = [
                p.strip() for p in parts[:11]
            ]
            if status not in ("Playing", "Paused"):
                continue
            track_id = track_id.strip("'\"")
            duration = max(0.0, _parse_float(len_s, 0.0) / 1_000_000.0) if len_s else 0.0
            position = max(0.0, _parse_float(pos_s, 0.0) / 1_000_000.0) if pos_s else 0.0
            if duration > 0 and position > duration:
                position = duration
            vol = None
            if vol_s:
                try:
                    vf = float(vol_s)
                    if 0.0 <= vf <= 1.5:
                        vol = min(1.0, max(0.0, vf))
                except Exception:
                    vol = None

            source = self._resolve_friendly_source(inst, pname)
            can_seek = False
            if duration > 0:
                cached_cs = self._last_can_seek.get(inst)
                if cached_cs is None:
                    probed = self._probe_can_seek_gdbus(inst)
                    cached_cs = True if probed is None else probed
                    self._last_can_seek[inst] = cached_cs
                can_seek = cached_cs

            art_bytes = self._art.resolve(art_url, self._on_art_ready)
            is_live = (status == "Playing" and duration <= 0)
            st = MediaState(
                active=True,
                is_playing=(status == "Playing"),
                title=title or ("Live stream" if is_live else "Unknown track"),
                artist=artist,
                album=album,
                source_app=source,
                player_id=inst or pname,
                art_url=art_url,
                art_bytes=art_bytes,
                position_sec=position,
                duration_sec=duration,
                can_seek=can_seek,
                can_play_pause=True,
                can_next=True,
                can_previous=True,
                volume=vol,
                is_live=is_live,
                updated_at=time.monotonic(),
            )
            st._track_id = track_id  # type: ignore[attr-defined]
            candidates.append(st)
        return candidates

    def _playerctl_cmd(self, *args: str) -> bool:
        if not self._playerctl_bin:
            return False
        cmd = [self._playerctl_bin]
        with self._lock:
            target = self._last_player
        if target:
            short = target[len(self._MPRIS_PREFIX):] if target.startswith(self._MPRIS_PREFIX) else target
            cmd.extend(["-p", short])
        cmd.extend(args)
        r = _safe_run(cmd, timeout=_SUBPROC_TIMEOUT)
        return bool(r and r.returncode == 0)

    # ── gdbus MPRIS2 fallback (no jeepney, no playerctl) ─────────────────────

    def _read_gdbus_fallback(self) -> list[MediaState]:
        if not self._gdbus_bin:
            return []
        r = _safe_run(
            [
                self._gdbus_bin, "call", "--session",
                "--dest", "org.freedesktop.DBus",
                "--object-path", "/org/freedesktop/DBus",
                "--method", "org.freedesktop.DBus.ListNames",
            ],
            timeout=_SUBPROC_TIMEOUT,
        )
        if not r or r.returncode != 0:
            return []
        names = re.findall(r"'(org\.mpris\.MediaPlayer2\.[^']+)'", r.stdout)
        candidates: list[MediaState] = []
        for bus_name in names:
            pr = _safe_run(
                [
                    self._gdbus_bin, "call", "--session",
                    "--dest", bus_name,
                    "--object-path", self._OBJ_PATH,
                    "--method", f"{self._IFACE_PROPS}.GetAll",
                    self._IFACE_PLAYER,
                ],
                timeout=1.0,
            )
            if not pr or pr.returncode != 0:
                continue
            txt = pr.stdout
            m_status = re.search(r"'PlaybackStatus':\s*<'([^']+)'>", txt)
            status = m_status.group(1) if m_status else "Stopped"
            if status not in ("Playing", "Paused"):
                continue
            m_title = re.search(r"'xesam:title':\s*<'((?:\\'|[^'])*)'>", txt)
            m_artist = re.search(r"'xesam:artist':\s*<\['((?:\\'|[^'])*)'", txt)
            m_album = re.search(r"'xesam:album':\s*<'((?:\\'|[^'])*)'>", txt)
            m_art = re.search(r"'mpris:artUrl':\s*<'((?:\\'|[^'])*)'>", txt)
            m_len = re.search(r"'mpris:length':\s*<(?:int64 |uint64 )?(\d+)>", txt)
            m_pos = re.search(r"'Position':\s*<(?:int64 |uint64 )?(\d+)>", txt)
            m_cs = re.search(r"'CanSeek':\s*<(true|false)>", txt)
            m_tid = re.search(r"'mpris:trackid':\s*<objectpath '([^']+)'>", txt)
            m_vol = re.search(r"'Volume':\s*<([0-9.]+)>", txt)

            title = m_title.group(1).replace("\\'", "'") if m_title else ""
            artist = m_artist.group(1).replace("\\'", "'") if m_artist else ""
            album = m_album.group(1).replace("\\'", "'") if m_album else ""
            art_url = m_art.group(1) if m_art else ""
            duration = max(0.0, _parse_float(m_len.group(1), 0.0) / 1_000_000.0) if m_len else 0.0
            position = max(0.0, _parse_float(m_pos.group(1), 0.0) / 1_000_000.0) if m_pos else 0.0
            if duration > 0 and position > duration:
                position = duration
            can_seek = bool(m_cs and m_cs.group(1) == "true" and duration > 0)
            volume = min(1.0, max(0.0, float(m_vol.group(1)))) if m_vol else None
            short_name = bus_name[len(self._MPRIS_PREFIX):]
            source = self._resolve_friendly_source(short_name, short_name)
            art_bytes = self._art.resolve(art_url, self._on_art_ready)
            is_live = (status == "Playing" and duration <= 0)
            st = MediaState(
                active=True,
                is_playing=(status == "Playing"),
                title=title or ("Live stream" if is_live else "Unknown track"),
                artist=artist,
                album=album,
                source_app=source,
                player_id=bus_name,
                art_url=art_url,
                art_bytes=art_bytes,
                position_sec=position,
                duration_sec=duration,
                can_seek=can_seek,
                can_play_pause=True,
                can_next=True,
                can_previous=True,
                volume=volume,
                is_live=is_live,
                updated_at=time.monotonic(),
            )
            if m_tid:
                st._track_id = m_tid.group(1)  # type: ignore[attr-defined]
            candidates.append(st)
        return candidates

    def _gdbus_call(self, method: str, *extra: str) -> bool:
        if not self._gdbus_bin:
            return False
        with self._lock:
            target = self._last_player
        if not target:
            return False
        dest = target if target.startswith(self._MPRIS_PREFIX) else f"{self._MPRIS_PREFIX}{target}"
        r = _safe_run(
            [
                self._gdbus_bin, "call", "--session",
                "--dest", dest,
                "--object-path", self._OBJ_PATH,
                "--method", f"{self._IFACE_PLAYER}.{method}",
                *extra,
            ],
            timeout=_SUBPROC_TIMEOUT,
        )
        return bool(r and r.returncode == 0)

    # ── Public backend methods ───────────────────────────────────────────────

    def get_state(self) -> MediaState:
        candidates: Optional[list[MediaState]] = None
        jp = self._try_jeepney()
        if jp is not None:
            candidates = jp[0]
        if candidates is None:
            candidates = self._read_playerctl()
        if candidates is None:
            candidates = self._read_gdbus_fallback()

        if not candidates:
            with self._lock:
                self._last_player = ""
                self._last_track_id = ""
            return MediaState(updated_at=time.monotonic())

        best = max(candidates, key=_player_rank)
        with self._lock:
            self._last_player = best.player_id
            self._last_track_id = getattr(best, "_track_id", "")
        return best

    def play_pause(self) -> bool:
        if self._jeepney_ok and self._jeepney_call("PlayPause"):
            return True
        if self._playerctl_cmd("play-pause"):
            return True
        return self._gdbus_call("PlayPause")

    def next_track(self) -> bool:
        if self._jeepney_ok and self._jeepney_call("Next"):
            return True
        if self._playerctl_cmd("next"):
            return True
        return self._gdbus_call("Next")

    def previous_track(self) -> bool:
        if self._jeepney_ok and self._jeepney_call("Previous"):
            return True
        if self._playerctl_cmd("previous"):
            return True
        return self._gdbus_call("Previous")

    def seek(self, position_sec: float) -> bool:
        pos = max(0.0, float(position_sec))
        pos_us = int(pos * 1_000_000)
        with self._lock:
            track_id = self._last_track_id
        if self._jeepney_ok and track_id:
            if self._jeepney_call("SetPosition", "ox", (track_id, pos_us)):
                return True
        if self._playerctl_cmd("position", f"{pos:.2f}"):
            return True
        if track_id:
            return self._gdbus_call("SetPosition", track_id, str(pos_us))
        return False

    def set_volume(self, volume: float) -> bool:
        vol = max(0.0, min(1.0, float(volume)))
        if self._jeepney_ok and self._jeepney_set_volume(vol):
            return True
        return self._playerctl_cmd("volume", f"{vol:.2f}")


# ─────────────────────────────────────────────────────────────────────────────
# Windows SMTC Backend (winrt -> winsdk -> VK_MEDIA_* key fallback)
# ─────────────────────────────────────────────────────────────────────────────

class _WindowsSMTCBackend:
    _VK_MEDIA_NEXT_TRACK = 0xB0
    _VK_MEDIA_PREV_TRACK = 0xB1
    _VK_MEDIA_PLAY_PAUSE = 0xB3
    _VK_VOLUME_MUTE = 0xAD
    _KEYEVENTF_KEYUP = 0x0002

    def __init__(self, art_cache: _ArtworkCache):
        self._art = art_cache
        self._lock = threading.Lock()
        self._smtc_mode: Optional[str] = None  # "winrt" | "winsdk" | "none"
        self._last_aumid: str = ""
        self._last_art_key: str = ""
        self._on_art_ready: Optional[Callable[[], None]] = None

    def set_art_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_art_ready = cb

    def _import_smtc(self):
        if self._smtc_mode == "none":
            return None
        try:
            from winrt.windows.media.control import (  # type: ignore
                GlobalSystemMediaTransportControlsSessionManager as Manager,
                GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
            )
            self._smtc_mode = "winrt"
            return Manager, Status, "winrt"
        except Exception:
            pass
        try:
            from winsdk.windows.media.control import (  # type: ignore
                GlobalSystemMediaTransportControlsSessionManager as Manager,
                GlobalSystemMediaTransportControlsSessionPlaybackStatus as Status,
            )
            self._smtc_mode = "winsdk"
            return Manager, Status, "winsdk"
        except Exception:
            self._smtc_mode = "none"
            return None

    def _run_coro(self, coro, timeout: float = 2.0):
        """Execute a WinRT coroutine safely on an isolated event loop."""
        result: dict[str, Any] = {}

        def _runner():
            loop = asyncio.new_event_loop()
            try:
                asyncio.set_event_loop(loop)
                result["value"] = loop.run_until_complete(asyncio.wait_for(coro, timeout=timeout))
            except Exception as exc:
                result["error"] = exc
            finally:
                try:
                    loop.close()
                except Exception:
                    pass

        t = threading.Thread(target=_runner, name="bt-smtc-async", daemon=True)
        t.start()
        t.join(timeout=timeout + 0.5)
        if "value" in result:
            return result["value"]
        return None

    async def _read_thumbnail_bytes(self, thumb_ref, mode: str) -> Optional[bytes]:
        if thumb_ref is None:
            return None
        try:
            stream = await thumb_ref.open_read_async()
            size = int(getattr(stream, "size", 0) or 0)
            if size <= 0 or size > _ART_MAX_BYTES:
                return None
            if mode == "winrt":
                from winrt.windows.storage.streams import Buffer, InputStreamOptions  # type: ignore
            else:
                from winsdk.windows.storage.streams import Buffer, InputStreamOptions  # type: ignore
            buf = Buffer(size)
            await stream.read_async(buf, size, InputStreamOptions.READ_AHEAD)
            data = bytes(buf)
            if 0 < len(data) <= _ART_MAX_BYTES:
                return data
        except Exception:
            try:
                stream = await thumb_ref.open_read_async()
                size = int(getattr(stream, "size", 0) or 0)
                if size <= 0 or size > _ART_MAX_BYTES:
                    return None
                if mode == "winrt":
                    from winrt.windows.storage.streams import DataReader  # type: ignore
                else:
                    from winsdk.windows.storage.streams import DataReader  # type: ignore
                reader = DataReader(stream)
                loaded = await reader.load_async(size)
                if loaded > 0:
                    raw = bytearray(loaded)
                    reader.read_bytes(raw)
                    return bytes(raw)
            except Exception:
                return None
        return None

    def _pick_session(self, manager, status_enum):
        sessions = list(manager.get_sessions() or [])
        if not sessions:
            cur = manager.get_current_session()
            return cur
        playing = []
        paused = []
        for s in sessions:
            try:
                info = s.get_playback_info()
                st = info.playback_status if info else None
                if st == status_enum.PLAYING:
                    playing.append(s)
                elif st == status_enum.PAUSED:
                    paused.append(s)
            except Exception:
                continue
        if playing:
            return playing[0]
        if paused:
            return paused[0]
        try:
            return manager.get_current_session()
        except Exception:
            return None

    def get_state(self) -> MediaState:
        loaded = self._import_smtc()
        if not loaded:
            return MediaState(updated_at=time.monotonic())
        manager_cls, status_enum, mode = loaded

        async def _query():
            manager = await manager_cls.request_async()
            session = self._pick_session(manager, status_enum)
            if session is None:
                return MediaState(updated_at=time.monotonic())

            pinfo = session.get_playback_info()
            st_val = pinfo.playback_status if pinfo else None
            if st_val not in (status_enum.PLAYING, status_enum.PAUSED):
                return MediaState(updated_at=time.monotonic())

            is_playing = st_val == status_enum.PLAYING
            controls = pinfo.controls if pinfo else None
            aumid = str(getattr(session, "source_app_user_model_id", "") or "")
            source = _format_source_app(aumid)

            props = await session.try_get_media_properties_async()
            title = str(getattr(props, "title", "") or "").strip() if props else ""
            artist = str(getattr(props, "artist", "") or "").strip() if props else ""
            album = str(getattr(props, "album_title", "") or "").strip() if props else ""

            art_key = "smtc://" + hashlib.sha1(f"{aumid}|{title}|{artist}|{album}".encode("utf-8", "ignore")).hexdigest()
            art_bytes = self._art.get(art_key)
            if art_bytes is None and props is not None:
                thumb = getattr(props, "thumbnail", None)
                if thumb is not None:
                    fetched = await self._read_thumbnail_bytes(thumb, mode)
                    if fetched:
                        self._art.put(art_key, fetched)
                        art_bytes = fetched

            position = 0.0
            duration = 0.0
            can_seek = False
            try:
                tl = session.get_timeline_properties()
                if tl is not None:
                    def _to_sec(td) -> float:
                        if td is None:
                            return 0.0
                        if hasattr(td, "total_seconds"):
                            return max(0.0, float(td.total_seconds()))
                        if hasattr(td, "duration"):
                            # WinRT TimeSpan in 100ns ticks
                            return max(0.0, float(td.duration) / 10_000_000.0)
                        return 0.0

                    start = _to_sec(getattr(tl, "start_time", None))
                    end = _to_sec(getattr(tl, "end_time", None))
                    pos = _to_sec(getattr(tl, "position", None))
                    duration = max(0.0, end - start) if end > start else end
                    position = max(0.0, pos - start) if end > start else pos
                    if duration > 0 and position > duration:
                        position = duration
                    can_seek = bool(controls and getattr(controls, "is_playback_position_enabled", False) and duration > 0)
            except Exception:
                pass

            is_live = is_playing and duration <= 0
            can_play_pause = True
            can_next = True
            can_prev = True
            if controls is not None:
                can_play_pause = bool(
                    getattr(controls, "is_play_pause_toggle_enabled", False)
                    or getattr(controls, "is_play_enabled", False)
                    or getattr(controls, "is_pause_enabled", False)
                )
                can_next = bool(getattr(controls, "is_next_enabled", True))
                can_prev = bool(getattr(controls, "is_previous_enabled", True))

            return MediaState(
                active=True,
                is_playing=is_playing,
                title=title or ("Live stream" if is_live else "Unknown track"),
                artist=artist,
                album=album,
                source_app=source,
                player_id=aumid,
                art_url=art_key if art_bytes else "",
                art_bytes=art_bytes,
                position_sec=position,
                duration_sec=duration,
                can_seek=can_seek,
                can_play_pause=can_play_pause,
                can_next=can_next,
                can_previous=can_prev,
                volume=None,
                is_live=is_live,
                updated_at=time.monotonic(),
            )

        res = self._run_coro(_query(), timeout=2.0)
        if isinstance(res, MediaState):
            with self._lock:
                self._last_aumid = res.player_id
            return res
        return MediaState(updated_at=time.monotonic())

    def _send_vk(self, vk_code: int) -> bool:
        try:
            user32 = ctypes.windll.user32
            user32.keybd_event(vk_code, 0, 0, 0)
            user32.keybd_event(vk_code, 0, self._KEYEVENTF_KEYUP, 0)
            return True
        except Exception:
            return False

    def _smtc_action(self, action: str, seek_sec: Optional[float] = None) -> Optional[bool]:
        loaded = self._import_smtc()
        if not loaded:
            return None
        manager_cls, status_enum, _mode = loaded
        with self._lock:
            target_aumid = self._last_aumid

        async def _act():
            manager = await manager_cls.request_async()
            session = None
            if target_aumid:
                for s in (manager.get_sessions() or []):
                    if str(getattr(s, "source_app_user_model_id", "") or "") == target_aumid:
                        session = s
                        break
            if session is None:
                session = self._pick_session(manager, status_enum)
            if session is None:
                return False
            if action == "play_pause":
                return bool(await session.try_toggle_play_pause_async())
            if action == "next":
                return bool(await session.try_skip_next_async())
            if action == "previous":
                return bool(await session.try_skip_previous_async())
            if action == "seek" and seek_sec is not None:
                ticks = int(max(0.0, seek_sec) * 10_000_000)
                return bool(await session.try_change_playback_position_async(ticks))
            return False

        res = self._run_coro(_act(), timeout=1.5)
        return bool(res) if res is not None else None

    def play_pause(self) -> bool:
        res = self._smtc_action("play_pause")
        if res:
            return True
        return self._send_vk(self._VK_MEDIA_PLAY_PAUSE)

    def next_track(self) -> bool:
        res = self._smtc_action("next")
        if res:
            return True
        return self._send_vk(self._VK_MEDIA_NEXT_TRACK)

    def previous_track(self) -> bool:
        res = self._smtc_action("previous")
        if res:
            return True
        return self._send_vk(self._VK_MEDIA_PREV_TRACK)

    def seek(self, position_sec: float) -> bool:
        res = self._smtc_action("seek", seek_sec=position_sec)
        return bool(res)

    def set_volume(self, volume: float) -> bool:
        # Windows SMTC does not expose per-session volume; use global mute toggle if muted
        if float(volume) <= 0.01:
            return self._send_vk(self._VK_VOLUME_MUTE)
        return False


# ─────────────────────────────────────────────────────────────────────────────
# macOS Backend (nowplaying-cli -> osascript Spotify/Music fallback)
# ─────────────────────────────────────────────────────────────────────────────

class _MacOSMediaBackend:
    def __init__(self, art_cache: _ArtworkCache):
        self._art = art_cache
        self._lock = threading.Lock()
        self._last_app: str = ""
        self._np_bin: Optional[str] = shutil.which("nowplaying-cli")
        self._osascript_bin: Optional[str] = shutil.which("osascript")
        self._on_art_ready: Optional[Callable[[], None]] = None

    def set_art_callback(self, cb: Optional[Callable[[], None]]) -> None:
        self._on_art_ready = cb

    def _read_nowplaying(self) -> Optional[MediaState]:
        if not self._np_bin:
            return None
        r = _safe_run(
            [self._np_bin, "get", "title", "artist", "album", "duration", "elapsedTime", "playbackRate"],
            timeout=_SUBPROC_TIMEOUT,
        )
        if not r or r.returncode != 0:
            return None
        lines = [ln.strip() for ln in r.stdout.splitlines()]
        if len(lines) < 6:
            return None
        title, artist, album, dur_s, pos_s, rate_s = lines[:6]
        if title == "null" and artist == "null":
            return MediaState(updated_at=time.monotonic())
        title = "" if title == "null" else title
        artist = "" if artist == "null" else artist
        album = "" if album == "null" else album
        duration = max(0.0, _parse_float(dur_s, 0.0))
        position = max(0.0, _parse_float(pos_s, 0.0))
        rate = _parse_float(rate_s, 0.0)
        is_playing = rate > 0.0
        is_live = is_playing and duration <= 0
        return MediaState(
            active=bool(title or is_playing),
            is_playing=is_playing,
            title=title or ("Live stream" if is_live else "Unknown track"),
            artist=artist,
            album=album,
            source_app="Media",
            player_id="nowplaying-cli",
            position_sec=position,
            duration_sec=duration,
            can_seek=duration > 0,
            can_play_pause=True,
            can_next=True,
            can_previous=True,
            is_live=is_live,
            updated_at=time.monotonic(),
        )

    def _query_app_osascript(self, app_name: str) -> Optional[MediaState]:
        if not self._osascript_bin:
            return None
        script = f'''
        if application "{app_name}" is running then
            tell application "{app_name}"
                set ps to (player state as string)
                if ps is "playing" or ps is "paused" then
                    set t to name of current track
                    set a to artist of current track
                    set al to album of current track
                    set pos to player position
                    set dur to duration of current track
                    set vol to sound volume
                    return ps & linefeed & t & linefeed & a & linefeed & al & linefeed & pos & linefeed & dur & linefeed & vol
                end if
            end tell
        end if
        '''
        r = _safe_run([self._osascript_bin, "-e", script], timeout=_SUBPROC_TIMEOUT)
        if not r or r.returncode != 0 or not r.stdout.strip():
            return None
        parts = r.stdout.splitlines()
        if len(parts) < 7:
            return None
        ps, title, artist, album, pos_s, dur_s, vol_s = [p.strip() for p in parts[:7]]
        if ps not in ("playing", "paused"):
            return None
        dur_raw = _parse_float(dur_s, 0.0)
        # Spotify AppleScript reports duration in ms; Music reports seconds
        duration = dur_raw / 1000.0 if (app_name == "Spotify" and dur_raw > 10000) else dur_raw
        position = max(0.0, _parse_float(pos_s, 0.0))
        volume = min(1.0, max(0.0, _parse_float(vol_s, 100.0) / 100.0))
        return MediaState(
            active=True,
            is_playing=(ps == "playing"),
            title=title or "Unknown track",
            artist=artist,
            album=album,
            source_app=app_name,
            player_id=app_name,
            position_sec=min(position, duration) if duration > 0 else position,
            duration_sec=max(0.0, duration),
            can_seek=duration > 0,
            can_play_pause=True,
            can_next=True,
            can_previous=True,
            volume=volume,
            is_live=(ps == "playing" and duration <= 0),
            updated_at=time.monotonic(),
        )

    def get_state(self) -> MediaState:
        np_st = self._read_nowplaying()
        if np_st is not None and np_st.active:
            with self._lock:
                self._last_app = "nowplaying-cli"
            return np_st
        candidates: list[MediaState] = []
        for app in ("Spotify", "Music"):
            st = self._query_app_osascript(app)
            if st is not None:
                candidates.append(st)
        if not candidates:
            with self._lock:
                self._last_app = ""
            return MediaState(updated_at=time.monotonic())
        best = max(candidates, key=_player_rank)
        with self._lock:
            self._last_app = best.player_id
        return best

    def _osascript_action(self, stmt: str) -> bool:
        with self._lock:
            app = self._last_app
        if not self._osascript_bin or app not in ("Spotify", "Music"):
            return False
        r = _safe_run([self._osascript_bin, "-e", f'tell application "{app}" to {stmt}'], timeout=_SUBPROC_TIMEOUT)
        return bool(r and r.returncode == 0)

    def play_pause(self) -> bool:
        if self._np_bin and self._last_app == "nowplaying-cli":
            r = _safe_run([self._np_bin, "togglePlayPause"], timeout=_SUBPROC_TIMEOUT)
            return bool(r and r.returncode == 0)
        return self._osascript_action("playpause")

    def next_track(self) -> bool:
        if self._np_bin and self._last_app == "nowplaying-cli":
            r = _safe_run([self._np_bin, "next"], timeout=_SUBPROC_TIMEOUT)
            return bool(r and r.returncode == 0)
        return self._osascript_action("next track")

    def previous_track(self) -> bool:
        if self._np_bin and self._last_app == "nowplaying-cli":
            r = _safe_run([self._np_bin, "previous"], timeout=_SUBPROC_TIMEOUT)
            return bool(r and r.returncode == 0)
        return self._osascript_action("previous track")

    def seek(self, position_sec: float) -> bool:
        pos = max(0.0, float(position_sec))
        if self._np_bin and self._last_app == "nowplaying-cli":
            r = _safe_run([self._np_bin, "seek", f"{pos:.2f}"], timeout=_SUBPROC_TIMEOUT)
            return bool(r and r.returncode == 0)
        return self._osascript_action(f"set player position to {pos:.2f}")

    def set_volume(self, volume: float) -> bool:
        vol_pct = int(round(max(0.0, min(1.0, float(volume))) * 100))
        return self._osascript_action(f"set sound volume to {vol_pct}")


class _NullBackend:
    def set_art_callback(self, cb: Optional[Callable[[], None]]) -> None:
        pass

    def get_state(self) -> MediaState:
        return MediaState(updated_at=time.monotonic())

    def play_pause(self) -> bool:
        return False

    def next_track(self) -> bool:
        return False

    def previous_track(self) -> bool:
        return False

    def seek(self, position_sec: float) -> bool:
        return False

    def set_volume(self, volume: float) -> bool:
        return False


class MediaController:
    """Unified cross-platform media controller singleton interface."""

    def __init__(self, backend=None):
        self._art_cache = _ArtworkCache()
        self._state_lock = threading.Lock()
        self._last_state = MediaState(updated_at=time.monotonic())
        if backend is not None:
            self._backend = backend
        elif _IS_LINUX:
            self._backend = _LinuxMPRISBackend(self._art_cache)
        elif _IS_WIN:
            self._backend = _WindowsSMTCBackend(self._art_cache)
        elif _IS_MAC:
            self._backend = _MacOSMediaBackend(self._art_cache)
        else:
            self._backend = _NullBackend()

    def set_art_loaded_callback(self, cb: Optional[Callable[[], None]]) -> None:
        """Optional callback fired on a background thread when async artwork finishes loading."""
        try:
            self._backend.set_art_callback(cb)
        except Exception:
            pass

    def get_state(self) -> MediaState:
        """Poll OS media backend safely and return the current MediaState snapshot."""
        try:
            st = self._backend.get_state()
            if not isinstance(st, MediaState):
                st = MediaState(updated_at=time.monotonic())
        except Exception:
            st = MediaState(updated_at=time.monotonic())
        with self._state_lock:
            self._last_state = st
        return replace(st)

    def get_cached_state(self) -> MediaState:
        with self._state_lock:
            return replace(self._last_state)

    def play_pause(self) -> bool:
        try:
            return bool(self._backend.play_pause())
        except Exception:
            return False

    def next_track(self) -> bool:
        try:
            return bool(self._backend.next_track())
        except Exception:
            return False

    def previous_track(self) -> bool:
        try:
            return bool(self._backend.previous_track())
        except Exception:
            return False

    def seek(self, position_sec: float) -> bool:
        try:
            return bool(self._backend.seek(max(0.0, float(position_sec))))
        except Exception:
            return False

    def set_volume(self, volume: float) -> bool:
        try:
            return bool(self._backend.set_volume(max(0.0, min(1.0, float(volume)))))
        except Exception:
            return False


_singleton_lock = threading.Lock()
_singleton_instance: Optional[MediaController] = None


def get_media_controller() -> MediaController:
    global _singleton_instance
    if _singleton_instance is None:
        with _singleton_lock:
            if _singleton_instance is None:
                _singleton_instance = MediaController()
    return _singleton_instance
