"""FastMCP server registry for Opener v2 (usable in-process or standalone HTTP)."""

from __future__ import annotations

from fastmcp import FastMCP

from ..config import Settings
from .apps import close_app as _close_app
from .apps import open_app as _open_app
from .chrome_cdp import chrome_act as _chrome_act
from .chrome_cdp import chrome_open as _chrome_open
from .chrome_cdp import chrome_read as _chrome_read
from .chrome_cdp import chrome_tabs as _chrome_tabs
from .system import manage_window as _manage_window
from .system import system_control as _system_control

mcp = FastMCP("Opener")


@mcp.tool
def open_app(name: str, args: str = "") -> str:
    """Open a Windows application by friendly name (e.g., 'WhatsApp', 'VS Code', 'Notepad', 'Settings', 'Spotify', 'Chrome')."""
    return _open_app(name=name, args=args)


@mcp.tool
def close_app(name: str) -> str:
    """Close a running Windows application by friendly or process name. Protected OS processes like File Explorer cannot be closed."""
    return _close_app(name=name)


@mcp.tool
def manage_window(action: str, title: str = "") -> str:
    """Manage desktop windows. action: 'focus', 'minimize', 'maximize', 'restore', 'minimize_all', 'restore_all', or 'list'. Leave title empty to act on the active window."""
    return _manage_window(action=action, title=title)


@mcp.tool
def system_control(action: str, value: str | None = None) -> str:
    """Control Windows system functions. action: 'volume_up', 'volume_down', 'mute', 'play_pause', 'next_track', 'prev_track', 'stop_media', 'lock_screen', 'clipboard_read', 'clipboard_write', 'screenshot', or 'brightness' (value 0-100)."""
    return _system_control(action=action, value=value)


@mcp.tool
def chrome_open(url_or_query: str = "", site: str = "", reuse_tab: bool = True) -> str:
    """Open a URL, Google search, or YouTube search in Chrome (auto-starts Chrome CDP if needed). Set site='youtube' for YouTube search or site='google' for Google search."""
    return _chrome_open(url_or_query=url_or_query, site=site, reuse_tab=reuse_tab)


@mcp.tool
def chrome_tabs(action: str, target: str = "") -> str:
    """Manage Chrome tabs. action: 'list', 'focus', 'close', 'go_back', 'go_forward', or 'reload'. target can be a 1-based tab number, partial title/URL, or empty for the active tab."""
    return _chrome_tabs(action=action, target=target)


@mcp.tool
def chrome_read(target: str = "") -> str:
    """Read the active Chrome tab (or a tab matching target) and label interactive links, buttons, and inputs with numeric IDs for chrome_act."""
    return _chrome_read(target=target)


@mcp.tool
def chrome_act(
    action: str,
    element_id: int | None = None,
    text: str = "",
    key: str = "",
    target: str = "",
) -> str:
    """Interact with the active Chrome tab. action: 'click' (needs element_id), 'type' (needs element_id and text; set key='Enter' to submit), 'scroll' (text='up'|'down'|'top'|'bottom'), 'media' (text='play'|'pause'|'toggle'|'mute'|'unmute'|'forward'|'back'), or 'key'."""
    return _chrome_act(action=action, element_id=element_id, text=text, key=key, target=target)


def main() -> None:
    settings = Settings.load()
    mcp.run(transport="http", host=settings.mcp_host, port=settings.mcp_port)


if __name__ == "__main__":
    main()
