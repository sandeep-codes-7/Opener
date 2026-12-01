"""Safe, auto-starting Chrome DevTools Protocol (CDP) client and browser tools."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import quote_plus, urlencode

import requests
import websocket

from ..config import Settings
from .system import bring_window_to_front, find_window

_settings = Settings.load()


def _cdp_base_url() -> str:
    return f"http://127.0.0.1:{_settings.chrome_cdp_port}"


def _find_chrome_executable() -> str | None:
    if _settings.chrome_executable and Path(_settings.chrome_executable).exists():
        return _settings.chrome_executable

    candidates = [
        shutil.which("chrome"),
        shutil.which("chrome.exe"),
        r"C:\Program Files\Google\Chrome\Application\chrome.exe",
        r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Google" / "Chrome" / "Application" / "chrome.exe"),
    ]
    for cand in candidates:
        if cand and Path(cand).exists():
            return cand
    return None


def _is_cdp_ready(timeout: float = 0.8) -> bool:
    try:
        resp = requests.get(f"{_cdp_base_url()}/json/version", timeout=timeout)
        return resp.status_code == 200
    except requests.RequestException:
        return False


def ensure_chrome_cdp(wait_timeout: float = 7.0) -> tuple[bool, str]:
    """Ensure Chrome is running with CDP enabled on the configured port."""
    if _is_cdp_ready():
        return True, "ready"

    chrome_exe = _find_chrome_executable()
    if not chrome_exe:
        return False, "Google Chrome executable not found. Set OPENER_CHROME_EXECUTABLE in .env."

    profile_dir = _settings.chrome_profile_dir
    profile_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        chrome_exe,
        f"--remote-debugging-port={_settings.chrome_cdp_port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={profile_dir}",
        "--no-first-run",
        "--no-default-browser-check",
    ]
    creation_flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
        subprocess, "CREATE_NEW_PROCESS_GROUP", 0
    )
    try:
        subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=creation_flags,
        )
    except OSError as exc:
        return False, f"Failed to launch Chrome: {exc}"

    deadline = time.monotonic() + wait_timeout
    while time.monotonic() < deadline:
        if _is_cdp_ready(timeout=0.5):
            return True, "started"
        time.sleep(0.2)

    return False, f"Chrome started, but CDP port {_settings.chrome_cdp_port} did not become ready in time."


def _focus_chrome_window() -> None:
    win = find_window("google chrome") or find_window("chrome")
    if win:
        bring_window_to_front(win.hwnd)


@contextmanager
def _cdp_socket(ws_url: str, timeout: float = 8.0) -> Iterator[websocket.WebSocket]:
    ws = websocket.create_connection(ws_url, timeout=timeout, suppress_origin=True)
    try:
        yield ws
    finally:
        try:
            ws.close()
        except Exception:
            pass


def _cdp_send(
    ws: websocket.WebSocket,
    method: str,
    params: dict[str, Any] | None = None,
    cmd_id: int = 1,
    timeout: float = 8.0,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"id": cmd_id, "method": method}
    if params:
        payload["params"] = params
    ws.send(json.dumps(payload))

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ws.settimeout(max(0.2, deadline - time.monotonic()))
        raw = ws.recv()
        msg = json.loads(raw)
        if msg.get("id") == cmd_id:
            if "error" in msg:
                raise RuntimeError(f"CDP {method} error: {msg['error']}")
            return msg.get("result", {})
    raise TimeoutError(f"CDP {method} timed out after {timeout:.1f}s")


def _list_page_tabs() -> list[dict[str, Any]]:
    resp = requests.get(f"{_cdp_base_url()}/json/list", timeout=3.0)
    resp.raise_for_status()
    targets = resp.json()
    pages: list[dict[str, Any]] = []
    for item in targets:
        if item.get("type") != "page":
            continue
        url = str(item.get("url", ""))
        if url.startswith(("devtools://", "chrome-extension://")):
            continue
        pages.append(item)
    return pages


def _resolve_tab(target: str = "") -> dict[str, Any] | None:
    """Resolve a tab by empty string (active tab), 1-based index, or partial title/URL."""
    tabs = _list_page_tabs()
    if not tabs:
        return None

    q = target.strip()
    if not q:
        # Chrome returns the most recently focused/active tab first in /json/list
        return tabs[0]

    if q.isdigit():
        idx = int(q) - 1
        if 0 <= idx < len(tabs):
            return tabs[idx]

    q_lower = q.lower()
    for tab in tabs:
        if q_lower in str(tab.get("title", "")).lower():
            return tab
    for tab in tabs:
        if q_lower in str(tab.get("url", "")).lower():
            return tab
    return None


def _create_tab(url: str) -> str:
    """Open a new tab via browser-level CDP Target.createTarget (preserves all query params)."""
    version = requests.get(f"{_cdp_base_url()}/json/version", timeout=3.0).json()
    browser_ws = version.get("webSocketDebuggerUrl")
    if browser_ws:
        with _cdp_socket(browser_ws) as ws:
            res = _cdp_send(ws, "Target.createTarget", {"url": url}, cmd_id=1)
            return str(res.get("targetId", ""))

    # Fallback: PUT /json/new with safe encoding
    encoded = quote_plus(url, safe=":/?=&%#")
    resp = requests.put(f"{_cdp_base_url()}/json/new?{encoded}", timeout=4.0)
    resp.raise_for_status()
    return str(resp.json().get("id", ""))


def _activate_tab(tab_id: str) -> None:
    requests.get(f"{_cdp_base_url()}/json/activate/{tab_id}", timeout=3.0)
    _focus_chrome_window()


def _navigate_tab(tab: dict[str, Any], url: str) -> None:
    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError("Selected tab does not expose a debugger WebSocket URL.")
    with _cdp_socket(ws_url) as ws:
        _cdp_send(ws, "Page.navigate", {"url": url}, cmd_id=1)


def _eval_js(tab: dict[str, Any], expression: str, await_promise: bool = False) -> Any:
    ws_url = tab.get("webSocketDebuggerUrl")
    if not ws_url:
        raise RuntimeError("Selected tab does not expose a debugger WebSocket URL.")
    with _cdp_socket(ws_url) as ws:
        res = _cdp_send(
            ws,
            "Runtime.evaluate",
            {
                "expression": expression,
                "returnByValue": True,
                "awaitPromise": await_promise,
            },
            cmd_id=1,
        )
        if "exceptionDetails" in res:
            details = res["exceptionDetails"]
            text = details.get("text") or str(details)
            raise RuntimeError(f"JS exception: {text}")
        return res.get("result", {}).get("value")


def _normalize_url(raw: str, site: str = "") -> str:
    text = raw.strip()
    site_key = site.strip().lower()

    if site_key in {"youtube", "yt"}:
        if not text:
            return "https://www.youtube.com"
        if text.startswith(("http://", "https://")):
            return text
        return f"https://www.youtube.com/results?{urlencode({'search_query': text})}"

    if site_key == "google":
        if not text:
            return "https://www.google.com"
        return f"https://www.google.com/search?{urlencode({'q': text})}"

    if not text:
        return "https://www.google.com"

    if text.startswith(("http://", "https://")):
        return text

    # Bare domain heuristic (e.g., "github.com/foo" or "youtube.com")
    if " " not in text and "." in text and not text.startswith("."):
        return f"https://{text}"

    # Default: Google search
    return f"https://www.google.com/search?{urlencode({'q': text})}"


def chrome_open(url_or_query: str = "", site: str = "", reuse_tab: bool = True) -> str:
    """Open a URL, Google search, or YouTube search in Chrome (auto-starting CDP if needed)."""
    ok, status = ensure_chrome_cdp()
    if not ok:
        return status

    target_url = _normalize_url(url_or_query, site=site)
    site_key = site.strip().lower()

    # Reuse an existing YouTube/site tab or blank tab if requested
    if reuse_tab:
        tabs = _list_page_tabs()
        reusable: dict[str, Any] | None = None
        if site_key in {"youtube", "yt"} or "youtube.com" in target_url:
            for tab in tabs:
                if "youtube.com" in str(tab.get("url", "")).lower():
                    reusable = tab
                    break
        if reusable is None and tabs:
            first_url = str(tabs[0].get("url", ""))
            if first_url in {"about:blank", "chrome://newtab/", ""}:
                reusable = tabs[0]

        if reusable is not None:
            _navigate_tab(reusable, target_url)
            _activate_tab(str(reusable["id"]))
            return f"Navigated existing tab to {target_url}"

    tab_id = _create_tab(target_url)
    if tab_id:
        _activate_tab(tab_id)
    else:
        _focus_chrome_window()
    return f"Opened {target_url} in Chrome."


def chrome_tabs(action: str, target: str = "") -> str:
    """Manage Chrome tabs: list, focus, close, go_back, reload."""
    ok, status = ensure_chrome_cdp()
    if not ok:
        return status

    act = action.strip().lower()
    tabs = _list_page_tabs()

    if act == "list":
        if not tabs:
            return "No open Chrome tabs."
        lines = []
        for idx, tab in enumerate(tabs, start=1):
            title = str(tab.get("title") or "Untitled").strip()
            url = str(tab.get("url") or "").strip()
            marker = " [active]" if idx == 1 else ""
            lines.append(f"{idx}. {title}{marker} — {url[:90]}")
        return "Open Chrome tabs:\n" + "\n".join(lines)

    tab = _resolve_tab(target)
    if not tab:
        return f"No Chrome tab matching '{target}'." if target else "No open Chrome tabs."

    tab_id = str(tab["id"])
    title = str(tab.get("title") or "Untitled").strip()

    if act == "focus":
        _activate_tab(tab_id)
        return f"Focused tab '{title}'."

    if act == "close":
        requests.get(f"{_cdp_base_url()}/json/close/{tab_id}", timeout=3.0)
        return f"Closed tab '{title}'."

    if act == "reload":
        ws_url = tab.get("webSocketDebuggerUrl")
        if not ws_url:
            return f"Cannot reload tab '{title}' (no debugger URL)."
        with _cdp_socket(ws_url) as ws:
            _cdp_send(ws, "Page.reload", {}, cmd_id=1)
        return f"Reloaded tab '{title}'."

    if act in {"go_back", "back"}:
        _eval_js(tab, "window.history.back(); true;")
        return f"Went back in tab '{title}'."

    if act in {"go_forward", "forward"}:
        _eval_js(tab, "window.history.forward(); true;")
        return f"Went forward in tab '{title}'."

    return f"Unsupported chrome_tabs action '{action}'. Use: list, focus, close, go_back, reload."


_READ_PAGE_JS = r"""
(() => {
  const isVisible = (el) => {
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  };

  // Clear previous ids
  document.querySelectorAll('[data-opener-id]').forEach(el => el.removeAttribute('data-opener-id'));

  const selector = 'a[href], button, input, textarea, select, [role="button"], [role="link"], [contenteditable="true"]';
  const rawEls = Array.from(document.querySelectorAll(selector));
  const elements = [];
  let nextId = 1;

  for (const el of rawEls) {
    if (elements.length >= 40) break;
    if (!isVisible(el)) continue;
    const tag = el.tagName.toLowerCase();
    const role = el.getAttribute('role') || '';
    const type = el.getAttribute('type') || '';
    const label = (
      el.innerText ||
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('title') ||
      el.getAttribute('name') ||
      ''
    ).replace(/\s+/g, ' ').trim();

    if (!label && tag !== 'input' && tag !== 'textarea' && tag !== 'select') continue;

    const id = nextId++;
    el.setAttribute('data-opener-id', String(id));
    elements.push({
      id,
      tag: role ? `${tag}[${role}]` : (type ? `${tag}[${type}]` : tag),
      label: label.slice(0, 70),
    });
  }

  const headings = Array.from(document.querySelectorAll('h1, h2, h3'))
    .filter(isVisible)
    .map(h => (h.innerText || '').replace(/\s+/g, ' ').trim())
    .filter(Boolean)
    .slice(0, 8);

  const mainRoot = document.querySelector('main, article, [role="main"]') || document.body;
  const bodyText = (mainRoot ? mainRoot.innerText : '')
    .replace(/[ \t]+/g, ' ')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
    .slice(0, 1800);

  return {
    title: document.title || '',
    url: window.location.href || '',
    headings,
    text: bodyText,
    elements,
  };
})()
"""


def chrome_read(target: str = "", max_chars: int = 3500) -> str:
    """Read the active (or targeted) Chrome tab and tag interactive elements with data-opener-id."""
    ok, status = ensure_chrome_cdp()
    if not ok:
        return status

    tab = _resolve_tab(target)
    if not tab:
        return f"No Chrome tab matching '{target}'." if target else "No open Chrome tabs."

    try:
        data = _eval_js(tab, _READ_PAGE_JS)
    except Exception as exc:
        return f"Failed to read page: {exc}"

    if not isinstance(data, dict):
        return "Could not extract page content."

    parts: list[str] = [
        f"Title: {data.get('title', '')}",
        f"URL: {data.get('url', '')}",
    ]
    headings = data.get("headings") or []
    if headings:
        parts.append("Headings: " + " | ".join(headings))

    elements = data.get("elements") or []
    if elements:
        el_lines = [f"[{e['id']}] ({e['tag']}) {e['label']}" for e in elements]
        parts.append("Interactive elements:\n" + "\n".join(el_lines))

    body_text = str(data.get("text") or "").strip()
    if body_text:
        parts.append("Content:\n" + body_text)

    output = "\n\n".join(parts)
    if len(output) > max_chars:
        output = output[:max_chars] + "\n... (truncated)"
    return output


def chrome_act(
    action: str,
    element_id: int | None = None,
    text: str = "",
    key: str = "",
    target: str = "",
) -> str:
    """Perform an action in the active (or targeted) Chrome tab: click, type, scroll, media, key."""
    ok, status = ensure_chrome_cdp()
    if not ok:
        return status

    tab = _resolve_tab(target)
    if not tab:
        return f"No Chrome tab matching '{target}'." if target else "No open Chrome tabs."

    act = action.strip().lower()

    if act == "click":
        if element_id is None:
            return "Provide element_id from chrome_read to click."
        js = f"""
        (() => {{
          const el = document.querySelector('[data-opener-id="{int(element_id)}"]');
          if (!el) return 'Element {int(element_id)} not found. Run chrome_read first.';
          el.scrollIntoView({{block: 'center', behavior: 'instant'}});
          el.focus();
          el.click();
          const label = (el.innerText || el.getAttribute('aria-label') || el.tagName).trim().slice(0, 60);
          return 'Clicked [' + {int(element_id)} + '] ' + label;
        }})()
        """
        return str(_eval_js(tab, js))

    if act == "type":
        if element_id is None:
            return "Provide element_id from chrome_read to type into."
        submit = key.strip().lower() in {"enter", "return"}
        js = f"""
        (() => {{
          const el = document.querySelector('[data-opener-id="{int(element_id)}"]');
          if (!el) return 'Element {int(element_id)} not found. Run chrome_read first.';
          el.scrollIntoView({{block: 'center', behavior: 'instant'}});
          el.focus();
          const value = {json.dumps(text)};
          if (el.isContentEditable) {{
            el.innerText = value;
          }} else {{
            const proto = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value')
              || Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value');
            if (proto && proto.set) {{
              proto.set.call(el, value);
            }} else {{
              el.value = value;
            }}
          }}
          el.dispatchEvent(new Event('input', {{bubbles: true}}));
          el.dispatchEvent(new Event('change', {{bubbles: true}}));
          if ({'true' if submit else 'false'}) {{
            el.dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}}));
            el.dispatchEvent(new KeyboardEvent('keyup', {{key: 'Enter', code: 'Enter', keyCode: 13, bubbles: true}}));
            if (el.form) el.form.requestSubmit ? el.form.requestSubmit() : el.form.submit();
          }}
          return 'Typed into [' + {int(element_id)} + ']' + ({'true' if submit else 'false'} ? ' and pressed Enter.' : '.');
        }})()
        """
        return str(_eval_js(tab, js))

    if act == "scroll":
        direction = (text or key or "down").strip().lower()
        if direction == "up":
            expr = "window.scrollBy({top: -Math.round(window.innerHeight * 0.75), behavior: 'smooth'}); 'Scrolled up.'"
        elif direction == "top":
            expr = "window.scrollTo({top: 0, behavior: 'smooth'}); 'Scrolled to top.'"
        elif direction == "bottom":
            expr = "window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'}); 'Scrolled to bottom.'"
        else:
            expr = "window.scrollBy({top: Math.round(window.innerHeight * 0.75), behavior: 'smooth'}); 'Scrolled down.'"
        return str(_eval_js(tab, expr))

    if act == "media":
        cmd = (text or key or "toggle").strip().lower()
        js = f"""
        (() => {{
          const v = document.querySelector('video, audio');
          if (!v) return 'No video or audio element found on this page.';
          const cmd = {json.dumps(cmd)};
          if (cmd === 'play') {{ v.play(); return 'Playing media.'; }}
          if (cmd === 'pause') {{ v.pause(); return 'Paused media.'; }}
          if (cmd === 'mute') {{ v.muted = true; return 'Muted media.'; }}
          if (cmd === 'unmute') {{ v.muted = false; return 'Unmuted media.'; }}
          if (cmd === 'toggle_mute') {{ v.muted = !v.muted; return v.muted ? 'Muted media.' : 'Unmuted media.'; }}
          if (cmd === 'forward') {{ v.currentTime += 10; return 'Skipped forward 10 seconds.'; }}
          if (cmd === 'back' || cmd === 'rewind') {{ v.currentTime = Math.max(0, v.currentTime - 10); return 'Rewound 10 seconds.'; }}
          if (v.paused) {{ v.play(); return 'Playing media.'; }}
          v.pause();
          return 'Paused media.';
        }})()
        """
        return str(_eval_js(tab, js))

    if act == "key":
        k = (key or text or "Enter").strip()
        js = f"""
        (() => {{
          const target = document.activeElement || document.body;
          const k = {json.dumps(k)};
          target.dispatchEvent(new KeyboardEvent('keydown', {{key: k, bubbles: true}}));
          target.dispatchEvent(new KeyboardEvent('keyup', {{key: k, bubbles: true}}));
          return 'Sent key ' + k;
        }})()
        """
        return str(_eval_js(tab, js))

    return f"Unsupported chrome_act action '{action}'. Use: click, type, scroll, media, key."
