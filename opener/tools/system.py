"""Win32 window management and Windows system controls."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wintypes
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pyperclip
from PIL import ImageGrab

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32
dwmapi = ctypes.windll.dwmapi

# ShowWindow constants
SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_SHOWMAXIMIZED = 3
SW_MINIMIZE = 6
SW_RESTORE = 9

# DWM cloaked attribute (filters invisible UWP/virtual-desktop phantom windows)
DWMWA_CLOAKED = 14
GWL_EXSTYLE = -20
WS_EX_TOOLWINDOW = 0x00000080

# Virtual key codes for media/volume control
VK_VOLUME_MUTE = 0xAD
VK_VOLUME_DOWN = 0xAE
VK_VOLUME_UP = 0xAF
VK_MEDIA_NEXT_TRACK = 0xB0
VK_MEDIA_PREV_TRACK = 0xB1
VK_MEDIA_STOP = 0xB2
VK_MEDIA_PLAY_PAUSE = 0xB3
VK_MENU = 0x12  # Alt key (used for SetForegroundWindow lock bypass)
KEYEVENTF_KEYUP = 0x0002

_IGNORED_TITLES = {
    "",
    "program manager",
    "windows input experience",
    "microsoft text input application",
    "settings",  # only ignored if cloaked; non-cloaked Settings window is kept
}
_ALWAYS_IGNORED_TITLES = {
    "",
    "program manager",
    "windows input experience",
    "microsoft text input application",
    "default ime",
    "msctfime ui",
}


@dataclass(slots=True)
class WindowInfo:
    hwnd: int
    title: str
    is_minimized: bool
    is_maximized: bool


def _is_window_cloaked(hwnd: int) -> bool:
    cloaked = ctypes.c_int(0)
    res = dwmapi.DwmGetWindowAttribute(
        hwnd,
        DWMWA_CLOAKED,
        ctypes.byref(cloaked),
        ctypes.sizeof(cloaked),
    )
    return res == 0 and cloaked.value != 0


def list_visible_windows() -> list[WindowInfo]:
    """Enumerate real top-level visible application windows, excluding phantom overlays."""
    results: list[WindowInfo] = []

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True

        ex_style = user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
        if ex_style & WS_EX_TOOLWINDOW:
            return True

        if _is_window_cloaked(hwnd):
            return True

        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True

        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        title = buf.value.strip()
        if title.lower() in _ALWAYS_IGNORED_TITLES:
            return True

        rect = wintypes.RECT()
        if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            width = rect.right - rect.left
            height = rect.bottom - rect.top
            is_min = bool(user32.IsIconic(hwnd))
            if not is_min and (width <= 1 or height <= 1):
                return True
        else:
            is_min = bool(user32.IsIconic(hwnd))

        is_max = bool(user32.IsZoomed(hwnd))
        results.append(WindowInfo(hwnd=hwnd, title=title, is_minimized=is_min, is_maximized=is_max))
        return True

    user32.EnumWindows(_enum_cb, 0)
    return results


def find_window(title_query: str) -> WindowInfo | None:
    """Case-insensitive match: exact -> startswith -> substring."""
    q = title_query.strip().lower()
    if not q:
        return None

    windows = list_visible_windows()
    for win in windows:
        if win.title.lower() == q:
            return win
    for win in windows:
        if win.title.lower().startswith(q):
            return win
    for win in windows:
        if q in win.title.lower():
            return win
    return None


def bring_window_to_front(hwnd: int) -> bool:
    """Reliably focus a window on Windows without PyGetWindow Error code 0."""
    if not user32.IsWindow(hwnd):
        return False

    if user32.IsIconic(hwnd):
        user32.ShowWindow(hwnd, SW_RESTORE)

    fg_hwnd = user32.GetForegroundWindow()
    if fg_hwnd == hwnd:
        return True

    fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    cur_tid = kernel32.GetCurrentThreadId()
    target_tid = user32.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(user32.AttachThreadInput(cur_tid, target_tid, True))

        user32.BringWindowToTop(hwnd)
        ok = bool(user32.SetForegroundWindow(hwnd))
        if not ok:
            # Windows foreground lock fallback: momentary Alt tap unlocks SetForegroundWindow
            user32.keybd_event(VK_MENU, 0, 0, 0)
            user32.keybd_event(VK_MENU, 0, KEYEVENTF_KEYUP, 0)
            user32.BringWindowToTop(hwnd)
            ok = bool(user32.SetForegroundWindow(hwnd))
        return ok
    finally:
        if attached_target:
            user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            user32.AttachThreadInput(cur_tid, fg_tid, False)


def manage_window(action: str, title: str = "") -> str:
    """Manage desktop windows: focus, minimize, maximize, restore, minimize_all, restore_all, list."""
    act = action.strip().lower()

    if act == "list":
        windows = list_visible_windows()
        if not windows:
            return "No visible application windows found."
        lines = []
        for idx, win in enumerate(windows[:25], start=1):
            state = "minimized" if win.is_minimized else ("maximized" if win.is_maximized else "normal")
            lines.append(f"{idx}. {win.title} ({state})")
        return "Open windows:\n" + "\n".join(lines)

    if act == "minimize_all":
        windows = list_visible_windows()
        count = 0
        for win in windows:
            if not win.is_minimized:
                user32.ShowWindow(win.hwnd, SW_MINIMIZE)
                count += 1
        return f"Minimized {count} windows."

    if act == "restore_all":
        windows = list_visible_windows()
        count = 0
        for win in windows:
            if win.is_minimized:
                user32.ShowWindow(win.hwnd, SW_RESTORE)
                count += 1
        return f"Restored {count} windows."

    if act in {"focus", "minimize", "maximize", "restore"}:
        if not title.strip():
            fg = user32.GetForegroundWindow()
            if not fg:
                return f"No active window found to {act}."
            target_hwnd = fg
            target_title = "active window"
        else:
            win = find_window(title)
            if not win:
                return f"No open window matching '{title}'."
            target_hwnd = win.hwnd
            target_title = win.title

        if act == "focus":
            bring_window_to_front(target_hwnd)
            return f"Focused '{target_title}'."
        if act == "minimize":
            user32.ShowWindow(target_hwnd, SW_MINIMIZE)
            return f"Minimized '{target_title}'."
        if act == "maximize":
            user32.ShowWindow(target_hwnd, SW_SHOWMAXIMIZED)
            return f"Maximized '{target_title}'."
        if act == "restore":
            user32.ShowWindow(target_hwnd, SW_RESTORE)
            bring_window_to_front(target_hwnd)
            return f"Restored '{target_title}'."

    return (
        f"Unsupported window action '{action}'. "
        "Use one of: focus, minimize, maximize, restore, minimize_all, restore_all, list."
    )


def _tap_vk(vk_code: int, times: int = 1) -> None:
    count = max(1, min(times, 50))
    for _ in range(count):
        user32.keybd_event(vk_code, 0, 0, 0)
        user32.keybd_event(vk_code, 0, KEYEVENTF_KEYUP, 0)
        if count > 1:
            time.sleep(0.015)


def system_control(action: str, value: str | None = None) -> str:
    """Control Windows volume, media playback, brightness, lock screen, clipboard, and screenshots."""
    act = action.strip().lower()

    if act == "volume_up":
        steps = 5
        if value and value.strip().isdigit():
            steps = max(1, min(int(value.strip()) // 2 or 1, 25))
        _tap_vk(VK_VOLUME_UP, steps)
        return "Volume turned up."

    if act == "volume_down":
        steps = 5
        if value and value.strip().isdigit():
            steps = max(1, min(int(value.strip()) // 2 or 1, 25))
        _tap_vk(VK_VOLUME_DOWN, steps)
        return "Volume turned down."

    if act in {"mute", "unmute", "toggle_mute"}:
        _tap_vk(VK_VOLUME_MUTE, 1)
        return "Toggled mute."

    if act in {"play_pause", "play", "pause"}:
        _tap_vk(VK_MEDIA_PLAY_PAUSE, 1)
        return "Toggled media play/pause."

    if act in {"next_track", "next"}:
        _tap_vk(VK_MEDIA_NEXT_TRACK, 1)
        return "Skipped to next track."

    if act in {"prev_track", "previous_track", "previous", "prev"}:
        _tap_vk(VK_MEDIA_PREV_TRACK, 1)
        return "Went to previous track."

    if act == "stop_media":
        _tap_vk(VK_MEDIA_STOP, 1)
        return "Stopped media playback."

    if act == "lock_screen":
        user32.LockWorkStation()
        return "Locked the workstation."

    if act == "clipboard_read":
        try:
            content = pyperclip.paste() or ""
        except Exception as exc:
            return f"Could not read clipboard: {exc}"
        if not content:
            return "Clipboard is empty."
        if len(content) > 1500:
            return content[:1500] + "... (truncated)"
        return content

    if act == "clipboard_write":
        text = value or ""
        try:
            pyperclip.copy(text)
        except Exception as exc:
            return f"Could not write clipboard: {exc}"
        return f"Copied {len(text)} characters to clipboard."

    if act == "screenshot":
        out_dir = Path.home() / ".opener" / "screenshots"
        out_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        out_path = out_dir / f"screenshot_{stamp}.png"
        try:
            img = ImageGrab.grab(all_screens=True)
            img.save(out_path)
            return f"Saved screenshot to {out_path}"
        except Exception as exc:
            return f"Failed to capture screenshot: {exc}"

    if act == "brightness":
        if not value or not value.strip().isdigit():
            return "Provide a brightness level between 0 and 100."
        level = max(0, min(100, int(value.strip())))
        ps_cmd = (
            f"(Get-WmiObject -Namespace root/WMI -Class WmiMonitorBrightnessMethods)"
            f".WmiSetBrightness(1, {level})"
        )
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode == 0:
            return f"Set screen brightness to {level}%."
        err = (proc.stderr or proc.stdout or "").strip()
        return f"Brightness adjustment not supported on this display: {err[:160]}"

    return (
        f"Unsupported system action '{action}'. "
        "Use one of: volume_up, volume_down, mute, play_pause, next_track, prev_track, "
        "stop_media, lock_screen, clipboard_read, clipboard_write, screenshot, brightness."
    )
