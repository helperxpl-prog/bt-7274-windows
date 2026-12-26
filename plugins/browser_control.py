"""
plugins/browser_control.py — Cross-platform browser tab & navigation controller.
"""
from __future__ import annotations

import time

from core.platform import get_platform_adapter

PLUGIN = {
    "name": "browser_tab_control",
    "description": (
        "Focuses the already-open web browser across Linux and Windows and switches tabs reliably: "
        "jump to tab 1-9 (including 'first' or 'last'), cycle next/previous tab, find an open tab "
        "by title keyword (e.g., 'youtube', 'github', 'discord'), open/close/reopen tabs, "
        "navigate to a URL/search, refresh, go back/forward, or type text."
    ),
    "parameters": {
        "type": "OBJECT",
        "properties": {
            "action": {
                "type": "STRING",
                "description": (
                    "Action to perform: 'tab_number' (jump to specific tab 1-9, 'first', or 'last'), "
                    "'find_tab' (switch to an open tab matching 'value'), 'next_tab', 'prev_tab', "
                    "'new_tab', 'close_tab', 'reopen_tab', 'navigate', 'type_text', 'refresh', 'back', 'forward'."
                ),
            },
            "value": {
                "type": "STRING",
                "description": (
                    "Tab position ('1'-'9', 'first', 'last') for 'tab_number'; "
                    "keyword in tab title (e.g. 'youtube') for 'find_tab'; "
                    "URL/search query for 'navigate'/'new_tab'; or text for 'type_text'."
                ),
            },
            "press_enter": {
                "type": "BOOLEAN",
                "description": "Hit Enter after typing or navigating (default True).",
            },
        },
        "required": ["action"],
    },
}

NUM_KEYS = {
    "1": "1", "first": "1", "one": "1",
    "2": "2", "second": "2", "two": "2",
    "3": "3", "third": "3", "three": "3",
    "4": "4", "fourth": "4", "four": "4",
    "5": "5", "fifth": "5", "five": "5",
    "6": "6", "sixth": "6", "six": "6",
    "7": "7", "seventh": "7", "seven": "7",
    "8": "8", "eighth": "8", "eight": "8",
    "9": "9", "last": "9", "nine": "9",
}
BROWSERS = ("zen", "firefox", "brave", "chromium", "chrome", "msedge", "edge", "floorp", "vivaldi")


def _focus_browser(adapter) -> tuple[str, str]:
    active = adapter.get_active_window()
    hay = f"{active.title} {active.app_name} {active.class_name}".lower()
    for b in BROWSERS:
        if b in hay:
            return b, active.window_id

    for win in adapter.list_windows():
        whay = f"{win.title} {win.app_name} {win.class_name}".lower()
        for b in BROWSERS:
            if b in whay:
                adapter.window_action("focus", target=win.title or b)
                time.sleep(0.18)
                return b, win.window_id
    return "", ""


def _paste_and_enter(adapter, text: str, enter: bool = True) -> None:
    prior = adapter.get_clipboard_text()
    try:
        if adapter.set_clipboard_text(text):
            time.sleep(0.10)
            adapter.send_keys("ctrl", "v")
        else:
            adapter.type_text(text)
        if enter:
            time.sleep(0.10)
            adapter.send_keys("enter")
    finally:
        if prior:
            time.sleep(0.08)
            adapter.set_clipboard_text(prior)


def _find_open_tab(adapter, query: str) -> tuple[bool, str]:
    q = query.lower().strip()
    initial_title = adapter.get_active_window().title
    for step in range(25):
        adapter.send_keys("ctrl", "pagedown")
        time.sleep(0.25)
        current_title = adapter.get_active_window().title
        if q in current_title.lower():
            return True, f"Switched to open tab: '{current_title}'."
        if step >= 1 and current_title == initial_title:
            break
    if q in initial_title.lower():
        return True, f"Already on matching tab: '{initial_title}'."
    return False, f"Could not find an open tab matching '{query}'."


def run(parameters: dict, **kwargs) -> str:
    params = parameters or {}
    action = str(params.get("action", "")).strip().lower()
    value = str(params.get("value", "")).strip()
    press_enter = bool(params.get("press_enter", True))

    adapter = get_platform_adapter()
    browser, _ = _focus_browser(adapter)
    if not browser:
        return "No open browser window detected on the desktop, Pilot."

    is_gecko = browser in ("zen", "firefox", "floorp")

    try:
        val_clean = value.lower().replace("tab", "").strip()
        if action == "tab_number" or val_clean in NUM_KEYS:
            key = NUM_KEYS.get(val_clean)
            if not key:
                return "Specify a tab number from 1 to 9 (or 'first' / 'last')."
            mod = "alt" if (is_gecko and adapter.os_name != "windows") else "ctrl"
            adapter.send_keys(mod, key)
            time.sleep(0.18)
            return f"Switched to tab {val_clean}: '{adapter.get_active_window().title}'."

        if action in ("find_tab", "search_tab"):
            if not value:
                return "Specify which open tab you want to switch to, Pilot."
            _, msg = _find_open_tab(adapter, value)
            return msg

        if action == "next_tab":
            adapter.send_keys("ctrl", "pagedown")
            time.sleep(0.18)
            return f"Switched to next tab: '{adapter.get_active_window().title}'."

        if action == "prev_tab":
            adapter.send_keys("ctrl", "pageup")
            time.sleep(0.18)
            return f"Switched to previous tab: '{adapter.get_active_window().title}'."

        if action == "new_tab":
            adapter.send_keys("ctrl", "t")
            if value:
                time.sleep(0.18)
                _paste_and_enter(adapter, value, enter=press_enter)
            return f"SUCCESS: New tab opened in {browser}{f' ({value})' if value else ''}."

        if action == "close_tab":
            adapter.send_keys("ctrl", "w")
            return "Closed current tab."

        if action == "reopen_tab":
            adapter.send_keys("ctrl", "shift", "t")
            return "Reopened last closed tab."

        if action == "navigate":
            if not value:
                return "Provide a URL or search query to navigate to."
            adapter.send_keys("ctrl", "l")
            time.sleep(0.15)
            _paste_and_enter(adapter, value, enter=press_enter)
            return f"SUCCESS: Navigated to '{value}'."

        if action == "type_text":
            if not value:
                return "No text provided to type."
            _paste_and_enter(adapter, value, enter=press_enter)
            return f"Typed '{value}' into browser."

        if action == "refresh":
            adapter.send_keys("ctrl", "r")
            return "Refreshed page."

        if action == "back":
            adapter.send_keys("alt", "left")
            return "Went back one page."

        if action == "forward":
            adapter.send_keys("alt", "right")
            return "Went forward one page."

        return f"Unsupported browser action: {action}"
    except Exception as exc:
        return f"Browser control error: {exc}"
