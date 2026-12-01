"""Fast non-intrusive Windows app launcher and safe process manager."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import winreg
from pathlib import Path

from .system import bring_window_to_front, find_window

# Hard OS-level safety blocklist — these processes can NEVER be terminated via close_app
PROTECTED_PROCESSES: frozenset[str] = frozenset(
    {
        "explorer.exe",
        "dwm.exe",
        "csrss.exe",
        "wininit.exe",
        "winlogon.exe",
        "lsass.exe",
        "services.exe",
        "smss.exe",
        "svchost.exe",
        "system",
        "registry",
        "idle",
        "taskmgr.exe",
        "sihost.exe",
        "ctfmon.exe",
        "fontdrvhost.exe",
        "runtimebroker.exe",
        "shellexperiencehost.exe",
        "startmenuexperiencehost.exe",
        "searchhost.exe",
        "securityhealthservice.exe",
        "audiodg.exe",
        "conhost.exe",
    }
)

PROTECTED_APP_NAMES: frozenset[str] = frozenset(
    {
        "explorer",
        "file explorer",
        "windows explorer",
        "desktop",
        "taskbar",
        "system",
        "dwm",
    }
)

# Instant URI-scheme launchers (zero keyboard hijacking, <50ms)
URI_LAUNCH_ALIASES: dict[str, str] = {
    "whatsapp": "whatsapp:",
    "settings": "ms-settings:",
    "windows settings": "ms-settings:",
    "calculator": "calculator:",
    "calc": "calculator:",
    "microsoft store": "ms-windows-store:",
    "store": "ms-windows-store:",
    "mail": "mailto:",
    "clock": "ms-clock:",
    "camera": "microsoft.windows.camera:",
    "photos": "ms-photos:",
    "calendar": "outlookcal:",
    "spotify": "spotify:",
    "xbox": "xbox:",
}

# Direct CLI / executable aliases
EXEC_ALIASES: dict[str, list[str]] = {
    "vs code": ["code", "Code.exe"],
    "vscode": ["code", "Code.exe"],
    "v.s. code": ["code", "Code.exe"],
    "visual studio code": ["code", "Code.exe"],
    "ide": ["code", "Code.exe"],
    "notepad": ["notepad.exe"],
    "chrome": ["chrome.exe"],
    "google chrome": ["chrome.exe"],
    "edge": ["msedge.exe"],
    "microsoft edge": ["msedge.exe"],
    "terminal": ["wt.exe", "powershell.exe"],
    "windows terminal": ["wt.exe"],
    "powershell": ["powershell.exe"],
    "cmd": ["cmd.exe"],
    "command prompt": ["cmd.exe"],
    "file explorer": ["explorer.exe"],
    "explorer": ["explorer.exe"],
    "paint": ["mspaint.exe"],
    "snipping tool": ["SnippingTool.exe"],
    "task manager": ["taskmgr.exe"],
    "vlc": ["vlc.exe"],
    "word": ["winword.exe"],
    "excel": ["excel.exe"],
    "powerpoint": ["powerpnt.exe"],
    "obs": ["obs64.exe"],
    "discord": ["Discord.exe"],
    "slack": ["slack.exe"],
    "telegram": ["Telegram.exe"],
    "postman": ["Postman.exe"],
}

# Friendly name -> candidate process image names for close_app
CLOSE_ALIASES: dict[str, list[str]] = {
    "vs code": ["Code.exe"],
    "vscode": ["Code.exe"],
    "v.s. code": ["Code.exe"],
    "visual studio code": ["Code.exe"],
    "ide": ["Code.exe"],
    "whatsapp": ["WhatsApp.exe", "WhatsApp.Root.exe"],
    "chrome": ["chrome.exe"],
    "google chrome": ["chrome.exe"],
    "edge": ["msedge.exe"],
    "microsoft edge": ["msedge.exe"],
    "notepad": ["Notepad.exe", "notepad.exe"],
    "spotify": ["Spotify.exe"],
    "discord": ["Discord.exe"],
    "slack": ["slack.exe"],
    "telegram": ["Telegram.exe"],
    "vlc": ["vlc.exe"],
    "word": ["WINWORD.EXE"],
    "excel": ["EXCEL.EXE"],
    "powerpoint": ["POWERPNT.EXE"],
    "calculator": ["CalculatorApp.exe", "ApplicationFrameHost.exe"],
    "terminal": ["WindowsTerminal.exe"],
    "windows terminal": ["WindowsTerminal.exe"],
}

_start_apps_cache: list[tuple[str, str]] | None = None


def _lookup_registry_app_path(exe_name: str) -> str | None:
    """Look up an executable in Windows App Paths registry keys."""
    candidates = [exe_name] if exe_name.lower().endswith(".exe") else [f"{exe_name}.exe", exe_name]
    subkey_base = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for cand in candidates:
            try:
                with winreg.OpenKey(root, f"{subkey_base}\\{cand}") as key:
                    val, _ = winreg.QueryValueEx(key, "")
                    if val and Path(val.strip('"')).exists():
                        return val.strip('"')
            except OSError:
                continue
    return None


def _get_start_apps(refresh: bool = False) -> list[tuple[str, str]]:
    """Fetch (Name, AppID) pairs from Get-StartApps and cache in memory."""
    global _start_apps_cache
    if _start_apps_cache is not None and not refresh:
        return _start_apps_cache

    try:
        proc = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-StartApps | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=8,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        raw = json.loads(proc.stdout)
        if isinstance(raw, dict):
            raw = [raw]
        apps = [
            (str(item.get("Name", "")).strip(), str(item.get("AppID", "")).strip())
            for item in raw
            if item.get("Name") and item.get("AppID")
        ]
        _start_apps_cache = apps
        return apps
    except Exception:
        return []


def _find_start_app(query: str) -> tuple[str, str] | None:
    q = query.strip().lower()
    apps = _get_start_apps()
    for name, app_id in apps:
        if name.lower() == q:
            return name, app_id
    for name, app_id in apps:
        if name.lower().startswith(q):
            return name, app_id
    for name, app_id in apps:
        if q in name.lower():
            return name, app_id
    return None


def _launch_executable(exe_path: str, args: str = "") -> None:
    cmd = [exe_path]
    if args.strip():
        cmd.extend(args.strip().split())
    creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    subprocess.Popen(
        cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=creation_flags,
    )


def open_app(name: str, args: str = "") -> str:
    """Open a Windows application quickly via URI scheme, PATH/Registry, or shell:AppsFolder."""
    raw = name.strip()
    if not raw:
        return "Please specify an application name to open."
    key = raw.lower()

    # 1. URI scheme (only if no extra CLI args are needed)
    if not args.strip() and key in URI_LAUNCH_ALIASES:
        uri = URI_LAUNCH_ALIASES[key]
        try:
            os.startfile(uri)  # type: ignore[attr-defined]
            return f"Opened {raw}."
        except OSError:
            pass

    # 2. Direct alias -> PATH or Windows Registry App Paths
    exec_candidates = EXEC_ALIASES.get(key, [raw])
    for cand in exec_candidates:
        resolved = shutil.which(cand) or _lookup_registry_app_path(cand)
        if resolved:
            try:
                _launch_executable(resolved, args)
                return f"Opened {raw}."
            except OSError:
                continue

    # 3. VS Code special fallback in LocalAppData
    if key in {"vs code", "vscode", "v.s. code", "visual studio code", "ide"}:
        local_code = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Microsoft VS Code" / "Code.exe"
        if local_code.exists():
            _launch_executable(str(local_code), args)
            return "Opened Visual Studio Code."

    # 4. Windows StartApps (shell:AppsFolder\{AppID}) — handles Store/UWP and Start Menu apps
    match = _find_start_app(raw)
    if match:
        app_name, app_id = match
        try:
            subprocess.Popen(
                ["explorer.exe", f"shell:AppsFolder\\{app_id}"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return f"Opened {app_name}."
        except OSError as exc:
            return f"Failed to launch {app_name}: {exc}"

    # 5. If it's already open as a window, just focus it
    win = find_window(raw)
    if win:
        bring_window_to_front(win.hwnd)
        return f"Focused existing window '{win.title}'."

    return f"Could not find an installed application matching '{raw}'."


def _running_process_names() -> set[str]:
    proc = subprocess.run(
        ["tasklist", "/FO", "CSV", "/NH"],
        capture_output=True,
        text=True,
        timeout=5,
    )
    names: set[str] = set()
    if proc.returncode != 0:
        return names
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line or not line.startswith('"'):
            continue
        first = line.split('","', 1)[0].strip('"')
        if first:
            names.add(first)
    return names


def close_app(name: str) -> str:
    """Safely close a Windows application by friendly or process name, blocking critical OS processes."""
    raw = name.strip()
    if not raw:
        return "Please specify an application name to close."

    key = raw.lower()
    if key in PROTECTED_APP_NAMES or key in PROTECTED_PROCESSES or f"{key}.exe" in PROTECTED_PROCESSES:
        return f"Blocked: '{raw}' is a protected Windows system process and cannot be closed."

    candidates = list(CLOSE_ALIASES.get(key, []))
    if not candidates:
        candidates.append(raw if key.endswith(".exe") else f"{raw}.exe")

    running = _running_process_names()
    running_lower = {p.lower(): p for p in running}

    targets: list[str] = []
    for cand in candidates:
        if cand.lower() in running_lower:
            targets.append(running_lower[cand.lower()])

    # Fallback: partial match against running process names
    if not targets:
        stem = key.removesuffix(".exe")
        for proc_lower, proc_exact in running_lower.items():
            if stem in proc_lower.removesuffix(".exe") and proc_lower not in PROTECTED_PROCESSES:
                targets.append(proc_exact)

    # Final hard safety check
    safe_targets = [t for t in dict.fromkeys(targets) if t.lower() not in PROTECTED_PROCESSES]
    if not safe_targets:
        return f"No running application matching '{raw}' was found."

    closed: list[str] = []
    for image in safe_targets:
        res = subprocess.run(
            ["taskkill", "/IM", image, "/F"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if res.returncode == 0:
            closed.append(image)

    if closed:
        return f"Closed {', '.join(closed)}."
    return f"Could not close '{raw}' (it may require elevated permissions or already exited)."
