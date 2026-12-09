"""
Kitsune bridge daemon.
The MCP server sends commands over HTTP (127.0.0.1:47651, bearer token);
the browser extension connects over WebSocket (127.0.0.1:47652) and runs them.
The MCP server starts this daemon on demand, so it is shared by every agent.

Usage: python -m kitsune.bridge
"""

import argparse
import asyncio
import socket
import json
import base64
import math
import os
import shutil
import subprocess
import sys
import time
import ctypes
import concurrent.futures
import contextvars
import difflib
import itertools
from collections import Counter
from contextlib import asynccontextmanager
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from threading import Lock, Thread
from datetime import datetime, timezone
from urllib.parse import parse_qs, urljoin, urlsplit, unquote

import hashlib
import hmac
import secrets
import stat

# No silent auto-install: a bridge that controls a logged-in browser should
# not run pip on its own.
try:
    import websockets
    from websockets.asyncio.server import serve as ws_serve
except ImportError:
    sys.exit("websockets is not installed. Reinstall kitsune with its dependencies.")

from . import bridge_control, browser_diagnostics, file_lock, login, private_files, zen_spaces
from . import tool_approvals
from .task_modes import (
    APPROVAL_HEADER, APPROVER_HEADER, CALL_HEADER, CLIENT_HEADER, CLIENT_ID_PATTERN, GATEWAY_TOOL_HEADER,
    OWNER_HEADER, SESSION_HEADER, CLIENT_NAME_HEADER, TOOL_HEADER, USER_TABS_HEADER, user_tabs,
)
from .version import BRIDGE_BUILD, PACKAGE_VERSION, SOURCE_ROOT, extension_manifest_hash, extension_source_hash
from .waits import (
    RESUME_DEADLINE_SECONDS, WORKFLOW_DEADLINE_SECONDS, actionability_wait_seconds, batch_deadline_seconds,
    command_wait_seconds, container_settle_seconds,
)

# ── Config ──
BRIDGE_VERSION = PACKAGE_VERSION
API_VERSION = "1"
HTTP_PORT = int(os.environ.get("KITSUNE_HTTP_PORT", "47651"))
WS_PORT = int(os.environ.get("KITSUNE_WS_PORT", "47652"))
EXTENSION_WS_PORT = 47652  # the default WS_URL in extension/background/background.js
# The unpacked extension a developer build is loaded from; a checkout's extension/ by default.
EXTENSION_SOURCE_DIR = Path(os.environ.get("KITSUNE_EXTENSION_DIR") or SOURCE_ROOT / "extension")
# Opt-in idle shutdown in seconds (0 = never). The MCP server passes its
# environment to the bridge it spawns, so clients can set this in their config.
IDLE_TIMEOUT_ENV = "KITSUNE_BRIDGE_IDLE_TIMEOUT"
IDLE_POLL_SECONDS = 1.0
# Everything the bridge writes (token, cookies from saved sessions,
# screenshots, logs) stays in one user-only directory.
DATA_DIR = os.environ.get("KITSUNE_HOME", os.path.join(os.path.expanduser("~"), ".kitsune"))
private_files.ensure_directory(DATA_DIR)
SCREENSHOT_DIR = os.path.join(DATA_DIR, "screenshots")
WORKFLOW_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "workflows")

# ── Auth ──
# Any web page open in the browser can send requests to 127.0.0.1, so the
# HTTP API requires a bearer token and the WebSocket only accepts extension
# origins. The token lives in a user-only file that the MCP server also reads.
TOKEN_FILE = os.path.join(DATA_DIR, "token")
ALLOWED_HOSTS = {f"127.0.0.1:{HTTP_PORT}", f"localhost:{HTTP_PORT}"}
ALLOWED_WS_ORIGIN_PREFIX = "moz-extension://"
# The Chrome build (#589) connects only from the extension IDs listed here (comma-separated):
# any Chrome extension could otherwise connect and take over the extension connection.
CHROME_EXTENSION_IDS_ENV = "KITSUNE_CHROME_EXTENSION_IDS"
# Paths that a browser tab navigates to directly and cannot attach a token.
UNAUTHENTICATED_GET_PATHS = {"/view"}
# The largest body the bridge reads to answer an unauthenticated request (see drain_body).
UNAUTHENTICATED_BODY_LIMIT = 1024 * 1024
# How long the bridge reads a body no handler read before it closes the connection instead.
BODY_DRAIN_SECONDS = 2


def _load_or_create_token():
    env_token = os.environ.get("KITSUNE_TOKEN")
    if env_token:
        return env_token
    if os.path.exists(TOKEN_FILE):
        private_files.secure_file(TOKEN_FILE)
        with open(TOKEN_FILE, encoding="utf-8") as f:
            token = f.read().strip()
        if token:
            return token
    token = secrets.token_urlsafe(32)
    fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        private_files.secure_file(TOKEN_FILE)
        f.write(token)
    return token


AUTH_TOKEN = _load_or_create_token()

# ── State ──
extension_ws = None  # WebSocket connection to extension
extension_ws_generation = 0
extension_info = {}  # {"version", "build", "sourceHash", "manifestHash"} from hello, "browser" from state
_popup_usage = {"calls": 0, "lastActivity": None}  # current extension connection; never persisted
pending_commands = {}  # id -> {"future": asyncio.Future, "ws": websocket, ...}
command_counter = 0
_ws_send_lock = None
_global_command_lock = None
_tab_command_locks = {}
_scheduler_gate = None
_scheduler_active = {}
_scheduler_queued = {}

# ── Cache ──
import re as _re
_cache = {}  # key -> (timestamp, data)
CACHE_TTL = 0  # seconds; opt-in, since pages change text without a bridge write (#627)

# ── Keep-alive (tab unloader defense) ──
# Zen aggressively unloads inactive tabs. For reliable parallel multi-tab work
# we run a background pinger per tab the agent has asked us to keep warm.
_keep_alive_tasks = {}  # tab_id -> asyncio.Task

# ── Orchestration state ──
_tags = {}  # tag name -> tab_id
# Reusable tabs never cross the stable ownership boundary, even after release.
_tab_pools = {}  # owner id -> pool state; mutated on the bridge event loop
_tab_pool_locks = {}  # owner id -> asyncio.Lock


def _owner_pool():
    return _tab_pools.setdefault(_owner_id.get(),
                                {"size": 0, "available": [], "in_use": set(), "url": "about:blank"})


_audit_log = []  # list of {ts, action, params, ok, error, ms[, parent]}
_AUDIT_MAX = 2000
# {"call", "path"} of the container step running in this task; None for direct calls.
_audit_parent = contextvars.ContextVar("kitsune_audit_parent", default=None)
_audit_call_ids = itertools.count(1)
# Step records ({index, action, tabId?, status}) the running container's steps append to.
_container_steps = contextvars.ContextVar("kitsune_container_steps", default=None)
# ((owners, sequence), ...) of the enclosing parallel sequences; owners maps tab id -> sequence.
_tab_owners = contextvars.ContextVar("kitsune_tab_owners", default=())
# The step record of the container step running in this task (a parallel keeps its tab claims on it).
_running_step = contextvars.ContextVar("kitsune_running_step", default=None)
# The _ResumePlan of the container running in this task while browser_resume runs it; None otherwise.
_resume_plan = contextvars.ContextVar("kitsune_resume_plan", default=None)
# id(owners) -> (call, writers, owners) of each parallel in progress, so a resumed sequence can tell
# whether another call writes its tab.
_running_parallels = {}
_log_buffer = []  # mirrors bridge stdout lines
_LOG_MAX = 5000
# Ask-before-act is opt-in. askUrls are payment-like URL patterns it guards (case-insensitive).
DEFAULT_ASK_URLS = [r"checkout", r"payment", r"billing", r"/pay\b", r"purchase", r"/order"]
# The calling client's authoritative user-tab permission (#398).
_user_tabs_writable = contextvars.ContextVar("kitsune_user_tabs_writable", default=False)
# A request's {"approver", "claim", "via"} (#376): the hash of its APPROVER_HEADER, whether APPROVAL_HEADER
# claims an elicitation approval, and how a confirm token it spent was approved ("elicitation" or
# "token"), which its audit entries record. A dict, so the request's tasks and its handler share it.
_request_approval = contextvars.ContextVar("kitsune_request_approval", default=None)
# A direct request's {"call"}: the audit call id its needs_user hold took (_hold_call), else None.
_direct_hold = contextvars.ContextVar("kitsune_direct_hold", default=None)
# A container call's default tab (#232): its steps that name no tabId run there instead of the
# extension's active tab.
_default_tab = contextvars.ContextVar("kitsune_default_tab", default=None)
# The tool a client's browser_tools_call runs (#227), which audit entries record.
_gateway_tool = contextvars.ContextVar("kitsune_gateway_tool", default=None)
_TOOL_NAME = _re.compile(r"browser_[a-z0-9_]{1,64}")
# The calling client's id (CLIENT_HEADER, #303), which audit entries record.
_client_id = contextvars.ContextVar("kitsune_client_id", default=None)
# Whether the request is a browser_run_python script's (TOOL_HEADER): only its own commands, not
# its container steps, may follow a stale link ref (#572, followSameLink).
_script_request = contextvars.ContextVar("kitsune_script_request", default=False)
_CLIENT_ID = _re.compile(CLIENT_ID_PATTERN)
# Live handoff channels, not stable owner ids. The secret is hashed and never returned or audited.
_handoff_lifecycle = contextvars.ContextVar("kitsune_handoff_lifecycle", default=False)
_handoff_identity = contextvars.ContextVar("kitsune_handoff_identity", default=None)
_handoff_sessions = {}
_handoff_sessions_lock = Lock()
# How long requestTab with wait waits for the popup's answer: the request's token lifetime
# (background.js HANDOFF_TOKEN_MS, 120 s) and a margin (#494).
HANDOFF_WAIT_SECONDS = 125


def _close_handoff_channels(websocket):
    """Extension replacement/loss closes old channels so a later request can establish a fresh one."""
    with _handoff_sessions_lock:
        channels = [identity["connection"] for identity in _handoff_sessions.values()
                    if identity.get("ws") is websocket]
    for connection in channels:
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass


# The calling MCP client's owner id (OWNER_HEADER, #325), validated like the client id.
_owner_id = contextvars.ContextVar("kitsune_owner_id", default=None)
# Legacy-extension ownership fallback and most-recent-first ordering for mine (#325).
# Modern extensions persist per-client ownership themselves (#394); this cache is not authority.
_tab_openers = {}
# Tabs a batch or workflow call's newTab steps opened and did not close, oldest first (#303).
_container_new_tabs = contextvars.ContextVar("kitsune_container_new_tabs", default=None)
_TAB_NAVIGATIONS = {"navigate", "goBack", "goForward"}


def _ask_enabled():
    return _policy["ask"]


# ── Per-tool approvals (#525, src/kitsune/tool_approvals.py) ──
# The tools the user marked in the extension's options; the extension sends them when it connects
# and when they change, and until then the default holds. Only an MCP server's request (it sends
# APPROVER_HEADER) is checked. An approval lasts for one MCP call (CALL_HEADER) or, when the user
# chose so, for the client (CLIENT_HEADER) until the bridge restarts.
_approval_tools = set(tool_approvals.DEFAULT_TOOLS)
_call_approvals = {}      # (call id, tool) -> expiry (time.time())
_session_approvals = set()  # (client id, tool)
CALL_APPROVAL_SECONDS = 15 * 60
# How long a container step waits for the toolbar popup's answer before it fails unrun.
STEP_APPROVAL_SECONDS = 30
_TOOL_NAME_PATTERN = _re.compile(r"browser_[a-z0-9_]{1,64}")
# Per request: whether an MCP server sent it, its call id and the tool its header names.
_checks_approvals = contextvars.ContextVar("kitsune_checks_approvals", default=False)
_call_id = contextvars.ContextVar("kitsune_call_id", default=None)


def _set_approval_tools(names):
    if isinstance(names, list) and all(isinstance(name, str) and _TOOL_NAME_PATTERN.fullmatch(name)
                                       for name in names):
        _approval_tools.clear()
        _approval_tools.update(names)


def _tool_needs_approval(tool):
    """Whether this request must ask the user before tool runs."""
    if not tool or not _checks_approvals.get() or tool not in _approval_tools:
        return False
    if (_client_id.get(), tool) in _session_approvals:
        return False
    expiry = _call_approvals.get((_call_id.get(), tool))
    return not (expiry and expiry > time.time())


def _record_tool_approval(tool, result):
    """Remember the user's Allow (result ok, scope once or session) for this call or client."""
    if not isinstance(result, dict) or result.get("ok") is not True:
        return
    now = time.time()
    for key in [key for key, expiry in _call_approvals.items() if expiry <= now]:
        del _call_approvals[key]
    if _call_id.get() and len(_call_approvals) < 1000:
        _call_approvals[(_call_id.get(), tool)] = now + CALL_APPROVAL_SECONDS
    if result.get("scope") == "session" and _client_id.get() and len(_session_approvals) < 1000:
        _session_approvals.add((_client_id.get(), tool))


def _tool_approval_error(tool, decision=None):
    """The refusal of a request whose tool needs the user's approval: nothing was sent."""
    return {"error": f"{tool} needs the user's approval", "code": "needs_user", "retryable": False,
            "state": {"reason": "approval", "detail": "tool_approval", "tool": tool,
                      **({"decision": decision} if decision else {})},
            "hint": ("Nothing ran. The user requires approval for this tool in the Kitsune extension; the MCP "
                     "server asks them. Without an answer, ask the user to allow it in the Kitsune toolbar popup."
                     if decision is None else
                     "Nothing ran: the user did not allow this tool. Do not repeat it; ask the user what to do instead.")}


def _approval_client_name():
    identity = _handoff_identity.get()
    return (identity or {}).get("clientName") or _owner_id.get() or _client_id.get() or "An agent"


async def _ask_tool_in_browser(tool, summary=""):
    """A container step's approval: the toolbar popup asks, up to STEP_APPROVAL_SECONDS. None when allowed."""
    result = await _send_to_extension_raw("toolApproval", {
        "tool": tool, "summary": summary[:500], "clientName": _approval_client_name(),
        "clientId": _client_id.get(), "timeoutMs": STEP_APPROVAL_SECONDS * 1000}, timeout=STEP_APPROVAL_SECONDS + 5)
    if isinstance(result, dict) and result.get("ok") is True:
        _record_tool_approval(tool, result)
        return None
    decision = ((result or {}).get("state") or {}).get("decision") if isinstance(result, dict) else None
    return _tool_approval_error(tool, decision or "cancelled")


_policy = {"allow": [], "deny": [], "readonly": False,
           "ask": False, "askUrls": list(DEFAULT_ASK_URLS), "askLocked": False,
           # Fork addition: hold every navigation, not only payment-like ones, so a person always
           # sees and can pick the tab before an agent takes the browser somewhere.
           "askNavigation": False}
_sessions_dir = os.path.join(DATA_DIR, "sessions")

def _cache_key(action, params):
    return action + ":" + json.dumps(params, sort_keys=True)

def _cache_get(key):
    entry = _cache.get(key)
    if entry and (time.time() - entry[0]) < CACHE_TTL:
        return entry[1]
    if entry:
        del _cache[key]
    return None

def _cache_set(key, data):
    _cache[key] = (time.time(), data)
    if len(_cache) > 100:
        cutoff = time.time() - CACHE_TTL
        for k in [k for k, (t, _) in _cache.items() if t < cutoff]:
            del _cache[k]


def _focus_window_by_title(title):
    """Best-effort foreground focus for callers that explicitly ask for it."""
    if not sys.platform.startswith("win") or not title:
        return False

    user32 = ctypes.windll.user32
    matches = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_proc(hwnd, _):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        text = buf.value
        if title in text or text in title:
            matches.append(hwnd)
        return True

    user32.EnumWindows(enum_proc, 0)
    if not matches:
        return False

    hwnd = matches[0]
    user32.SetForegroundWindow(hwnd)
    time.sleep(0.05)
    return user32.GetForegroundWindow() == hwnd


# Supported Firefox-family browsers; env vars take comma lists for other builds.
_DEFAULT_BROWSER_WINDOW_TITLES = ("Zen Browser", "Mozilla Firefox", "LibreWolf")
_DEFAULT_BROWSER_PROCESSES = ("zen", "firefox", "librewolf")

# Process names arrive as argv so configured names are never spliced into the script.
_MAC_FOCUS_SCRIPT = """on run argv
  tell application "System Events"
    repeat with procName in argv
      set procName to procName as text
      if exists process procName then
        set frontmost of process procName to true
        -- Coming to the front can take a moment, and a browser in full screen on another
        -- Space may never do so (#322); only a process that did counts as focused.
        repeat 20 times
          if frontmost of process procName then return procName
          delay 0.05
        end repeat
        return ""
      end if
    end repeat
  end tell
  return ""
end run"""


def _env_names(name, default):
    names = [part.strip() for part in os.environ.get(name, "").split(",") if part.strip()]
    return names or list(default)


def _focus_mac_process(names):
    try:
        result = subprocess.run(
            ["osascript", "-e", _MAC_FOCUS_SCRIPT, *names],
            capture_output=True, text=True, timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0 or not result.stdout.strip():
        return False
    time.sleep(0.05)
    return True


def _browser_processes(process=""):
    # Debian's Firefox runs as firefox-esr; a Linux window is matched by these names (_linux_window_at).
    linux = ("firefox-esr",) if sys.platform.startswith("linux") else ()
    return [process] if process else _env_names("KITSUNE_BROWSER_PROCESS", _DEFAULT_BROWSER_PROCESSES + linux)


def _focus_browser_window(title="", process="", window=None):
    """Best-effort browser focus: window title on Windows, process name on macOS, and on Linux
    the browser's window with the bounds `window` (the tab's window; any browser window without).
    True only when the browser then is in the foreground."""
    if sys.platform.startswith("win"):
        titles = [title] if title else _env_names("KITSUNE_BROWSER_WINDOW_TITLE", _DEFAULT_BROWSER_WINDOW_TITLES)
        return any(_focus_window_by_title(t) for t in titles)
    if sys.platform == "darwin":
        return _focus_mac_process(_browser_processes(process))
    if sys.platform.startswith("linux"):
        return _focus_linux_window(_browser_processes(process), window)
    return False


def _mac_window_at(x, y):
    """(owner pid, owner name, (left, top, width, height)) of the front on-screen window at
    desktop point (x, y), (0, "", None) when none is there (the desktop), or None when Quartz is
    not available. Raises when the window list cannot be read."""
    try:
        import Quartz
    except ImportError:
        return None
    # Front to back. Bounds and owners need no Screen Recording permission; titles would.
    windows = Quartz.CGWindowListCopyWindowInfo(
        Quartz.kCGWindowListOptionOnScreenOnly | Quartz.kCGWindowListExcludeDesktopElements,
        Quartz.kCGNullWindowID) or []
    # Only normal windows (layer 0) count. Above them are the pointer, the menu bar, menu-bar app
    # panels and, from macOS 27, a whole-screen Dock window; none takes an ordinary click on the
    # page, and the Dock's would refuse every point (#591).
    for window in windows:
        bounds = window.get("kCGWindowBounds") or {}
        if not window.get("kCGWindowAlpha", 1) or window.get("kCGWindowLayer") or 0:
            continue
        left, top = bounds.get("X", 0), bounds.get("Y", 0)
        width, height = bounds.get("Width", 0), bounds.get("Height", 0)
        if left <= x < left + width and top <= y < top + height:
            return (int(window.get("kCGWindowOwnerPID") or 0), str(window.get("kCGWindowOwnerName") or ""),
                    (left, top, width, height))
    return 0, "", None


GA_ROOT = 2


def _windows_root_window_at(x, y):
    """The top-level window (HWND) at desktop point (x, y), or 0 when there is none."""
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    # The deepest child window at the point; its root is the top-level window that owns it.
    child = user32.WindowFromPoint(wintypes.POINT(int(round(x)), int(round(y))))
    return user32.GetAncestor(child, GA_ROOT) if child else 0


def _windows_window_at(x, y):
    """(owner pid, owner process name without .exe, (left, top, width, height)) of the top-level
    window at desktop point (x, y), as _mac_window_at returns it, or (0, "", None) when there is
    none. Raises when it cannot be read.

    WindowFromPoint, GetWindowRect and SetCursorPos (_windows_click_screen) all work in this
    process's coordinates, which the extension's screen points must already match for a click to
    land; with the bridge not DPI aware they are the scaled desktop coordinates Firefox reports, on
    one monitor or monitors of the same scale. GetWindowRect includes the invisible resize
    borders, as Firefox's window bounds (browser.windows.get) do. Where either assumption fails,
    the bounds differ and the check refuses rather than clicks."""
    import psutil
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    hwnd = _windows_root_window_at(x, y)
    if not hwnd:
        return 0, "", None
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    rect = wintypes.RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        raise OSError("GetWindowRect failed")
    try:
        name = psutil.Process(pid.value).name() if pid.value else ""
    except psutil.Error:  # an exited or protected process is not a browser we know
        name = ""
    return (pid.value, _re.sub(r"(?i)\.exe$", "", name),
            (rect.left, rect.top, rect.right - rect.left, rect.bottom - rect.top))


# ── X11 windows (Linux, #731) ──
# xdotool names a different window under each window manager (getmouselocation gives the client
# window under xfwm4 and mutter, its frame under openbox and none without a window manager), so
# the bridge asks the X server itself, through libX11. Reading a window does not move the pointer.

_x11_library = _x11_error_handler = None
# How many windows down from the root an application's window is looked for (openbox: three).
X11_CLIENT_DEPTH = 4


def _x11():
    """libX11 with the argument types of the calls _X11Display makes; raises OSError without it."""
    global _x11_library, _x11_error_handler
    if _x11_library is None:
        import ctypes.util
        from ctypes import POINTER, c_char_p, c_int, c_long, c_uint, c_ulong, c_void_p

        lib = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        signatures = {  # windows and atoms are unsigned longs, the display a pointer
            "XOpenDisplay": (c_void_p, [c_char_p]),
            "XCloseDisplay": (c_int, [c_void_p]),
            "XDefaultRootWindow": (c_ulong, [c_void_p]),
            "XInternAtom": (c_ulong, [c_void_p, c_char_p, c_int]),
            "XTranslateCoordinates": (c_int, [c_void_p, c_ulong, c_ulong, c_int, c_int, POINTER(c_int),
                                              POINTER(c_int), POINTER(c_ulong)]),
            "XGetWindowProperty": (c_int, [c_void_p, c_ulong, c_ulong, c_long, c_long, c_int, c_ulong,
                                           POINTER(c_ulong), POINTER(c_int), POINTER(c_ulong), POINTER(c_ulong),
                                           POINTER(c_void_p)]),
            "XGetGeometry": (c_int, [c_void_p, c_ulong, POINTER(c_ulong), POINTER(c_int), POINTER(c_int),
                                     POINTER(c_uint), POINTER(c_uint), POINTER(c_uint), POINTER(c_uint)]),
            "XFree": (c_int, [c_void_p]),
        }
        for name, (result, arguments) in signatures.items():
            getattr(lib, name).restype, getattr(lib, name).argtypes = result, arguments
        # Xlib's own error handler prints the error and exits the process. A window that closed
        # between two requests is an ordinary error here: with this handler the request just fails.
        handler = ctypes.CFUNCTYPE(c_int, c_void_p, c_void_p)
        _x11_error_handler = handler(lambda _display, _event: 0)  # kept: Xlib calls it from now on
        lib.XSetErrorHandler.restype, lib.XSetErrorHandler.argtypes = c_void_p, [handler]
        lib.XSetErrorHandler(_x11_error_handler)
        _x11_library = lib
    return _x11_library


class _X11Display:
    """A connection to the X server that DISPLAY names, to read its windows; a context manager."""

    def __enter__(self):
        self.lib = _x11()
        self.display = self.lib.XOpenDisplay(None)
        if not self.display:
            raise OSError("the X display could not be opened")
        self.root = self.lib.XDefaultRootWindow(self.display)
        return self

    def __exit__(self, *_):
        self.lib.XCloseDisplay(self.display)

    def property(self, window, name):
        """A window property: the numbers of a 32-bit one, the strings of an 8-bit one (WM_CLASS is
        an instance name and a class name), or None when the window does not have it."""
        kind, size, count, rest = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_ulong(), ctypes.c_ulong()
        data = ctypes.c_void_p()
        atom = self.lib.XInternAtom(self.display, name.encode(), False)
        failed = self.lib.XGetWindowProperty(self.display, window, atom, 0, 1024, False, 0, ctypes.byref(kind),
                                             ctypes.byref(size), ctypes.byref(count), ctypes.byref(rest),
                                             ctypes.byref(data))
        if failed or not data:
            return None
        try:
            if size.value == 32:
                # Xlib hands 32-bit items over as C longs, which are 8 bytes on a 64-bit system.
                return list(ctypes.cast(data, ctypes.POINTER(ctypes.c_ulong))[:count.value])
            if size.value == 8:
                text = ctypes.string_at(data, count.value)
                return [part.decode(errors="replace") for part in text.split(b"\0") if part]
            return None
        finally:
            self.lib.XFree(data)

    def rect(self, window):
        """(left, top, width, height) of a window on the screen, with its border, or None."""
        root, x, y, child = ctypes.c_ulong(), ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
        width, height, border, depth = ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint(), ctypes.c_uint()
        if not self.lib.XGetGeometry(self.display, window, ctypes.byref(root), ctypes.byref(x), ctypes.byref(y),
                                     ctypes.byref(width), ctypes.byref(height), ctypes.byref(border),
                                     ctypes.byref(depth)):
            return None
        if not self.lib.XTranslateCoordinates(self.display, window, self.root, -border.value, -border.value,
                                              ctypes.byref(x), ctypes.byref(y), ctypes.byref(child)):
            return None
        return x.value, y.value, width.value + 2 * border.value, height.value + 2 * border.value

    def child_at(self, window, x, y):
        """The child of `window` that the screen shows at desktop point (x, y): its front mapped
        child there, or 0 when the point shows the window itself."""
        left, top, child = ctypes.c_int(), ctypes.c_int(), ctypes.c_ulong()
        self.lib.XTranslateCoordinates(self.display, self.root, window, int(round(x)), int(round(y)),
                                       ctypes.byref(left), ctypes.byref(top), ctypes.byref(child))
        return child.value


def _x11_client_at(display, x, y):
    """The application's window that the screen shows at desktop point (x, y), or 0 for the bare
    desktop. A window manager marks an application's window with WM_STATE and may hold it in a
    frame, so this goes from the root down through the windows shown at the point to the first
    with WM_STATE. A window in the frame that is not shown there, such as another tab of a
    tabbed frame, is never it. Without WM_STATE on the way (no window manager, or a window of
    the window manager itself) it is the root's child at the point."""
    top = window = display.child_at(display.root, x, y)
    for _ in range(X11_CLIENT_DEPTH):
        if not window:
            break
        if display.property(window, "WM_STATE") is not None:
            return window
        window = display.child_at(window, x, y)
    return top


def _x11_window(display, client):
    """(pid, class name, bounds) of an application's window, as _mac_window_at returns them.

    The pid is _NET_WM_PID, which a sandboxed browser (Flatpak) sets to its pid inside the
    sandbox, so the caller also matches the class name (WM_CLASS: "firefox"). The bounds are the
    window's with the frame the window manager reports around it (_NET_FRAME_EXTENTS: left, right,
    top, bottom). That is what Firefox reports as the window's bounds (browser.windows.get) under
    openbox, xfwm4 and mutter, with Firefox's own title bar or the window manager's, and without
    a window manager. The frame's own window does not do: mutter's is larger than what it shows."""
    pid = (display.property(client, "_NET_WM_PID") or [0])[0]
    names = display.property(client, "WM_CLASS") or [""]
    bounds = display.rect(client)
    frame = display.property(client, "_NET_FRAME_EXTENTS") or []
    if bounds and len(frame) == 4:
        left, right, top, bottom = frame
        bounds = (bounds[0] - left, bounds[1] - top, bounds[2] + left + right, bounds[3] + top + bottom)
    return pid, str(names[-1]), bounds


def _linux_window_at(x, y):
    """(owner pid, window class name, (left, top, width, height)) of the window X11 shows at
    desktop point (x, y), as _mac_window_at returns it, or (0, "", None) for the bare desktop.
    Raises when the X server cannot be asked.

    A window of the window manager itself (a panel, mutter's guard window) has no pid and so is
    no browser. Coordinates are X11 pixels, which are Firefox's only at scale 1: on a HiDPI
    display the bounds differ and the check refuses rather than clicks."""
    with _X11Display() as display:
        client = _x11_client_at(display, x, y)
        return _x11_window(display, client) if client else (0, "", None)


def _linux_process_name(pid):
    """The command name of a process ("firefox"), or ""."""
    try:
        with open(f"/proc/{pid}/comm", encoding="utf-8", errors="replace") as file:
            return file.read().strip()
    except OSError:
        return ""


LINUX_FOCUS_WAIT = 1.0


def _focus_linux_window(processes, target_window=None):
    """Activate the browser's window with the bounds target_window (the tab's window), or its
    first window without them, and wait for the window manager to report it active. False when
    there is no such window, no window manager that lists windows (_NET_CLIENT_LIST), or no X11."""
    xdotool = None if _linux_click_unavailable() else shutil.which("xdotool")
    if not xdotool:
        return False
    names = {name.lower() for name in processes}
    try:
        with _X11Display() as display:
            windows = []
            for client in display.property(display.root, "_NET_CLIENT_LIST") or []:
                pid, owner, bounds = _x11_window(display, client)
                if pid and (owner.lower() in names or _linux_process_name(pid).lower() in names):
                    windows.append((client, bounds))
            if target_window is not None:
                windows = [(client, bounds) for client, bounds in windows if _same_window(bounds, target_window)]
            if not windows:
                return False
            window = windows[0][0]
            # windowactivate also switches to the window's workspace and restores a minimized window.
            subprocess.run([xdotool, "windowactivate", str(window)], capture_output=True, timeout=5, check=True)
            deadline = time.monotonic() + LINUX_FOCUS_WAIT
            while (display.property(display.root, "_NET_ACTIVE_WINDOW") or [0])[0] != window:
                if time.monotonic() >= deadline:
                    return False
                time.sleep(0.05)
            return True
    except Exception:  # no libX11 or display, an xdotool that failed or hung
        return False


def _mac_process_name(pid):
    """The executable name of a process ("zen"), as System Events names it, or ""."""
    try:
        result = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, timeout=2)
    except (OSError, subprocess.SubprocessError):
        return ""
    return os.path.basename(result.stdout.strip())


BROWSER_AT_POINT_WAIT = 1.0
_BROWSER_NOT_AT_POINT_HINT = (
    "Nothing was clicked. Ask the user to show the browser window there, then retry: a browser in "
    "full screen on another Space needs the user to switch to that Space (or leave full screen); "
    "focus=true may not bring it there. A headless browser has no window to click.")


# How far (in points) the window at the point may be from the target window's bounds that the
# extension reports (browser.windows.get) and still be that window (#336).
WINDOW_BOUNDS_TOLERANCE = 4


def _same_window(bounds, target):
    return bounds is not None and all(abs(a - b) <= WINDOW_BOUNDS_TOLERANCE for a, b in zip(bounds, target))


def _browser_not_frontmost(x, y):
    return {"error": "The browser did not come to the front; the trusted click was not made",
            "code": "browser_not_at_point", "retryable": True, "hint": _BROWSER_NOT_AT_POINT_HINT,
            "state": {"screenX": x, "screenY": y, "reason": "not_frontmost"}}


def _browser_not_at_point(x, y, process="", focused=None, wait=0.0, target_window=None):
    """The {error} when the screen shows another app's window (or the desktop) at the desktop
    point a viewport click would land on, else None. The OS click goes to whatever is there, so a
    browser on another Space, under another window or headless would send it to that app (#322,
    #720, #731).

    With target_window (the tab's window as (left, top, width, height)), the browser's window at
    the point must also be that window (#336). Another window of the same browser, or a panel of
    it covering the page, refuses with reason other_browser_window.

    On macOS with Quartz, on Windows (WindowFromPoint) and on Linux (X11), the window at the
    point is checked, for up to `wait` seconds while a Space switch finishes; a window list that
    cannot be read refuses. A requested focus that failed (focused False; None when no focus was
    requested) refuses on Windows and Linux, and on macOS without Quartz (cliclick), where it is
    the only thing known to be unsafe. A Linux session that cannot send the click at all (no X11,
    no xdotool) is left to the click, which answers with what is missing."""
    darwin, linux = sys.platform == "darwin", sys.platform.startswith("linux")
    if darwin:
        window_at, window_list = _mac_window_at, "The macOS window list (Quartz)"
    elif sys.platform.startswith("win"):
        if focused is False:
            return _browser_not_frontmost(x, y)
        window_at, window_list = _windows_window_at, "The window at the point (user32)"
    elif linux:
        if _linux_click_unavailable():
            return None
        if focused is False:
            return _browser_not_frontmost(x, y)
        window_at, window_list = _linux_window_at, "The window at the point (X11)"
    else:
        return None
    names = {_re.sub(r"(?i)\.exe$", "", name).lower() for name in _browser_processes(process)}
    process_names = {}
    deadline = time.monotonic() + wait
    while True:
        try:
            window = window_at(x, y)
        except Exception as exc:  # pyobjc, ctypes and psutil raise their own error types
            return {"error": "The window at the click point could not be checked; the trusted click was not made",
                    "code": "browser_not_at_point", "retryable": True,
                    "hint": f"Nothing was clicked. {window_list} could not be read; retry.",
                    "state": {"screenX": x, "screenY": y, "reason": "unknown", "detail": str(exc)}}
        if window is None:
            return None if focused is not False else _browser_not_frontmost(x, y)
        pid, owner = window[:2]
        bounds = window[2] if len(window) > 2 else None
        if pid and owner.lower() not in names and pid not in process_names:
            # A macOS owner can be the app's display name and a Linux owner is the window's class
            # name; a Windows owner already is the process name.
            name = _mac_process_name(pid) if darwin else _linux_process_name(pid) if linux else ""
            process_names[pid] = name.lower()
        browser = pid and (owner.lower() in names or process_names[pid] in names)
        if browser and (target_window is None or _same_window(bounds, target_window)):
            return None
        if time.monotonic() >= deadline:
            if browser:
                return {"error": "Another browser window or panel, not the tab's window, is at the click point; "
                                 "the trusted click was not made",
                        "code": "browser_not_at_point", "retryable": True,
                        "hint": "Nothing was clicked. Ask the user to bring the tab's browser window to the front "
                                "there, or close the menu or panel covering it, then retry.",
                        "state": {"screenX": x, "screenY": y, "reason": "other_browser_window", "app": owner or None,
                                  "window": list(bounds) if bounds else None, "targetWindow": list(target_window)}}
            return {"error": "Another app's window, not the browser's, is at the click point; "
                              "the trusted click was not made",
                    "code": "browser_not_at_point", "retryable": True, "hint": _BROWSER_NOT_AT_POINT_HINT,
                    "state": {"screenX": x, "screenY": y, "reason": "other_window", "app": owner or None}}
        time.sleep(0.1)


# requestTab changes no page and waits for the user (popup approvals already run outside the scheduler):
# holding a tab's lease that long would stall every global command and the tab commands behind it (#494).
_NO_SCHEDULE_ACTIONS = {"ping", "getTabs", "getWindows", "requestTab"}
_GLOBAL_SCOPE_ACTIONS = {
    "screenshot", "switchTab", "restoreActiveTab", "newTab", "closeTab", "trustedClick", "trustedType",
    "trustedPressKey", "trustedDrag",
    "reloadExtension", "createWindow", "closeWindow", "focusWindow", "resizeWindow",
    "moveTab", "detachTab", "elementScreenshot", "fullPageScreenshot",
    "cookies", "clipboard", "downloads", "clearBrowsingData", "intercept",
}


_API_ALIASES = {
    "/api/pageInfo": "/api/page-info",
    "/api/pageText": "/api/page-text",
    "/api/pageTextByTabId": "/api/page-text-by-tab-id",
    "/api/executeJS": "/api/js",
    "/api/trustedClick": "/api/trusted-click",
    "/api/trustedType": "/api/trusted-type",
    "/api/trustedPressKey": "/api/trusted-press-key",
    "/api/trustedDrag": "/api/trusted-drag",
    "/api/setEditableContent": "/api/set-editable-content",
    "/api/clearHighlight": "/api/clear-highlight",
    "/api/closeTab": "/api/close-tab",
    "/api/switchTab": "/api/switch-tab",
    "/api/newTab": "/api/new-tab",
    "/api/waitForElement": "/api/wait-for-element",
    "/api/waitForResult": "/api/wait-for-result",
    "/api/wakeTab": "/api/wake-tab",
    "/api/keepAlive": "/api/keep-alive",
    "/api/keepAliveStop": "/api/keep-alive-stop",
    "/api/reloadExtension": "/api/reload-extension",
    "/api/structuredData": "/api/structured-data",
    "/api/computedStyle": "/api/computed-style",
    "/api/selectOption": "/api/select-option",
    "/api/doubleClick": "/api/double-click",
    "/api/submitForm": "/api/submit-form",
    "/api/formFill": "/api/form-fill",
    "/api/waitForUrl": "/api/wait-for-url",
    "/api/waitForTitle": "/api/wait-for-title",
    "/api/waitForNetworkIdle": "/api/wait-for-network-idle",
    "/api/captureNetwork": "/api/capture-network",
    "/api/watchConsole": "/api/watch-console",
    "/api/consoleLogs": "/api/console-logs",
    "/api/explainSelector": "/api/explain-selector",
    "/api/fullPageMetrics": "/api/full-page-metrics",
    "/api/pinTab": "/api/pin-tab",
    "/api/muteTab": "/api/mute-tab",
    "/api/duplicateTab": "/api/duplicate-tab",
    "/api/reloadTab": "/api/reload-tab",
    "/api/getZoom": "/api/get-zoom",
    "/api/setZoom": "/api/set-zoom",
    "/api/createWindow": "/api/create-window",
    "/api/closeWindow": "/api/close-window",
    "/api/focusWindow": "/api/focus-window",
    "/api/resizeWindow": "/api/resize-window",
    "/api/moveTab": "/api/move-tab",
    "/api/detachTab": "/api/detach-tab",
    "/api/elementScreenshot": "/api/element-screenshot",
    "/api/fullPageScreenshot": "/api/full-page-screenshot",
    "/api/clearBrowsingData": "/api/clear-browsing-data",
    "/api/clickAndWaitNavigation": "/api/click-and-wait-navigation",
    "/api/syncBarrier": "/api/sync-barrier",
    "/api/tagTab": "/api/tag-tab",
    "/api/resolveTag": "/api/resolve-tag",
    "/api/listTags": "/api/list-tags",
    "/api/untagTab": "/api/untag-tab",
    "/api/tabPool": "/api/tab-pool",
    "/api/poolAcquire": "/api/pool-acquire",
    "/api/poolRelease": "/api/pool-release",
    "/api/saveSession": "/api/save-session",
    "/api/loadSession": "/api/load-session",
    "/api/listSessions": "/api/list-sessions",
    "/api/deleteSession": "/api/delete-session",
    "/api/setPolicy": "/api/set-policy",
    "/api/getPolicy": "/api/get-policy",
}


class _SchedulerGate:
    def __init__(self):
        self._cond = asyncio.Condition()
        self._readers = 0
        self._writer = False
        self._waiting_writers = 0

    async def acquire_read(self):
        async with self._cond:
            while self._writer or self._waiting_writers > 0:
                await self._cond.wait()
            self._readers += 1

    async def release_read(self):
        async with self._cond:
            self._readers = max(0, self._readers - 1)
            if self._readers == 0:
                self._cond.notify_all()

    async def acquire_write(self):
        async with self._cond:
            self._waiting_writers += 1
            try:
                while self._writer or self._readers > 0:
                    await self._cond.wait()
                self._writer = True
            finally:
                self._waiting_writers = max(0, self._waiting_writers - 1)

    async def release_write(self):
        async with self._cond:
            self._writer = False
            self._cond.notify_all()

    def snapshot(self):
        return {
            "active_tab_scopes": self._readers,
            "global_active": self._writer,
            "global_waiting": self._waiting_writers,
        }


def _coerce_tab_id(value):
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _scheduler_snapshot():
    queued_scopes = {k: v for k, v in _scheduler_queued.items() if v > 0}
    gate = _scheduler_gate.snapshot() if _scheduler_gate is not None else {
        "active_tab_scopes": 0,
        "global_active": False,
        "global_waiting": 0,
    }
    return {
        "mode": "threaded-http/per-tab-queue",
        "pending_commands": len(pending_commands),
        "queued_commands": sum(queued_scopes.values()),
        "active_scopes": dict(_scheduler_active),
        "queued_scopes": queued_scopes,
        "gate": gate,
        "tab_locks": sorted(_tab_command_locks.keys()),
    }


def _get_scheduler_gate():
    global _scheduler_gate
    if _scheduler_gate is None:
        _scheduler_gate = _SchedulerGate()
    return _scheduler_gate


@asynccontextmanager
async def _scheduler_gate_lease(scope):
    gate = _get_scheduler_gate()
    if scope[0] == "global":
        await gate.acquire_write()
        try:
            yield
        finally:
            await gate.release_write()
    else:
        await gate.acquire_read()
        try:
            yield
        finally:
            await gate.release_read()


def _get_ws_send_lock():
    global _ws_send_lock
    if _ws_send_lock is None:
        _ws_send_lock = asyncio.Lock()
    return _ws_send_lock


def _get_scope_lock(scope):
    global _global_command_lock
    if scope[0] == "global":
        if _global_command_lock is None:
            _global_command_lock = asyncio.Lock()
        return _global_command_lock

    tab_id = scope[1]
    lock = _tab_command_locks.get(tab_id)
    if lock is None:
        lock = asyncio.Lock()
        _tab_command_locks[tab_id] = lock
    return lock


def _command_scope(action, params):
    """Return a scheduler scope for an extension command.

    Tab-scoped commands may overlap across different tabs. Commands that rely
    on the active/focused tab, browser-global state, or capture APIs are
    serialized through the global scope.
    """
    if action in _NO_SCHEDULE_ACTIONS:
        return None
    if action in _GLOBAL_SCOPE_ACTIONS:
        return ("global", action)

    tab_id = _coerce_tab_id((params or {}).get("tabId"))
    if tab_id is None:
        return ("global", action)
    return ("tab", tab_id)


def _dequeue_scope(scope_name):
    _scheduler_queued[scope_name] = max(0, _scheduler_queued.get(scope_name, 1) - 1)
    if _scheduler_queued[scope_name] == 0:
        _scheduler_queued.pop(scope_name, None)


async def _run_in_command_scope(action, params, coro_factory):
    scope = _command_scope(action, params)
    if scope is None:
        return await coro_factory()

    lock = _get_scope_lock(scope)
    scope_name = f"{scope[0]}:{scope[1]}"
    queued = True
    _scheduler_queued[scope_name] = _scheduler_queued.get(scope_name, 0) + 1
    try:
        async with lock:
            async with _scheduler_gate_lease(scope):
                _dequeue_scope(scope_name)
                queued = False
                _scheduler_active[scope_name] = action
                try:
                    return await coro_factory()
                finally:
                    _scheduler_active.pop(scope_name, None)
    finally:
        if queued:
            _dequeue_scope(scope_name)


def _cleanup_tab_scheduler_state(tab_id):
    tab_id = _coerce_tab_id(tab_id)
    if tab_id is None:
        return
    scope_name = f"tab:{tab_id}"
    lock = _tab_command_locks.get(tab_id)
    if (
        lock is not None
        and not lock.locked()
        and scope_name not in _scheduler_active
        and _scheduler_queued.get(scope_name, 0) == 0
    ):
        _tab_command_locks.pop(tab_id, None)


_MAC_ACCESSIBILITY_HELP = (
    "grant Accessibility permission to the app running the Kitsune bridge "
    "(System Settings > Privacy & Security > Accessibility), then restart the bridge"
)


def _mac_accessibility_trusted():
    """AXIsProcessTrusted() via ctypes; None when it cannot be checked."""
    try:
        lib = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        lib.AXIsProcessTrusted.restype = ctypes.c_bool
        return bool(lib.AXIsProcessTrusted())
    except (OSError, AttributeError):
        return None


def _mac_responsible_app():
    """{name, path} of the app macOS checks Accessibility for (this process's responsible
    process, which may be the terminal, the MCP client or Python.app itself), else None."""
    try:
        lib = ctypes.CDLL(None)
        responsible = lib.responsibility_get_pid_responsible_for_pid  # private, what TCC uses
        responsible.restype, responsible.argtypes = ctypes.c_int, [ctypes.c_int]
        lib.proc_pidpath.restype = ctypes.c_int
        lib.proc_pidpath.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32]
        pid = responsible(os.getpid())
        buffer = ctypes.create_string_buffer(4096)
        if pid <= 0 or lib.proc_pidpath(pid, buffer, len(buffer)) <= 0:
            return None
    except (OSError, AttributeError):
        return None
    path = os.fsdecode(buffer.value)
    bundle, app, _ = path.partition(".app/")
    path = bundle + ".app" if app else path
    return {"name": os.path.basename(bundle if app else path), "path": path}


_mac_accessibility_prompted = False


def _mac_accessibility_prompt():
    """Once per bridge: AXIsProcessTrustedWithOptions with the prompt option, so macOS shows its
    own dialog that opens System Settings and lists the app there."""
    global _mac_accessibility_prompted
    if _mac_accessibility_prompted:
        return
    _mac_accessibility_prompted = True
    try:
        cf = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
        ax = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/ApplicationServices.framework/ApplicationServices")
        keys = (ctypes.c_void_p * 1)(ctypes.c_void_p.in_dll(ax, "kAXTrustedCheckOptionPrompt").value)
        values = (ctypes.c_void_p * 1)(ctypes.c_void_p.in_dll(cf, "kCFBooleanTrue").value)
        cf.CFDictionaryCreate.restype = ctypes.c_void_p
        cf.CFDictionaryCreate.argtypes = [ctypes.c_void_p] * 3 + [ctypes.c_long] + [ctypes.c_void_p] * 2
        options = cf.CFDictionaryCreate(
            None, keys, values, 1, ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryKeyCallBacks")),
            ctypes.addressof(ctypes.c_byte.in_dll(cf, "kCFTypeDictionaryValueCallBacks")))
        if not options:
            return
        ax.AXIsProcessTrustedWithOptions.argtypes = [ctypes.c_void_p]
        ax.AXIsProcessTrustedWithOptions(options)
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease(options)
    except (OSError, AttributeError, ValueError):
        pass


def _mac_accessibility_refusal(what, nothing):
    """The permission_required {error} when the bridge lacks macOS Accessibility permission, else
    None. It names the app to allow and asks macOS to show its permission prompt."""
    if _mac_accessibility_trusted() is not False:
        return None
    _mac_accessibility_prompt()
    app = _mac_responsible_app()
    target = f"{app['name']} ({app['path']})" if app else "the app running the Kitsune bridge"
    return {"error": f"{what} needs macOS Accessibility permission for {target}; {nothing}",
            "code": "permission_required", "retryable": False,
            "state": {"permission": "accessibility", **({"app": app["name"], "app_path": app["path"]} if app else {})},
            "hint": (f"Only the user can grant it; ask them (browser_ask_user) to turn on {target} in "
                     "System Settings > Privacy & Security > Accessibility (add it with + if it is not "
                     "listed), then run kitsune-bridge stop so that the next call restarts the bridge.")}


def _cliclick_coord(value):
    # cliclick reads a leading "-" as relative; "=" marks an absolute negative value.
    value = int(round(value))
    return f"={value}" if value < 0 else str(value)


# Posted clicks reach the window server asynchronously; moving the pointer back sooner could let
# a queued button event land at the restored position.
POINTER_RESTORE_DELAY = 0.1


def _with_pointer_restore(clicked, restore_pointer, read_error, restore):
    """Add pointerRestored to a successful click result, moving the pointer back with restore().

    A pointer that could not be read (read_error) or moved back (restore() raised) is reported
    in pointerRestoreError; the click itself has already succeeded.
    """
    if not restore_pointer:
        return {**clicked, "pointerRestored": False}
    if read_error:
        return {**clicked, "pointerRestored": False, "pointerRestoreError": read_error}
    time.sleep(POINTER_RESTORE_DELAY)
    try:
        restore()
    except Exception as e:  # any backend failure; the click must still be reported as done
        return {**clicked, "pointerRestored": False, "pointerRestoreError": f"could not move the pointer back: {e}"}
    return {**clicked, "pointerRestored": True}


TRUSTED_CLICK_BUTTONS = ("left", "right", "middle")
TRUSTED_CLICK_MODIFIERS = ("Shift", "Control", "Alt", "Meta")
# A double click's second press follows the first well within any system double-click time.
DOUBLE_CLICK_GAP = 0.05
# How long a click holds its button down; holdMs (#351) holds it longer, at most TRUSTED_HOLD_MAX_MS.
CLICK_PRESS = 0.03
TRUSTED_HOLD_MAX_MS = 10000


def _trusted_click_options(params):
    """Return (button, click_count, modifiers, hold seconds) of a trustedClick request, or an {error} dict."""
    button = params.get("button") or "left"
    click_count = params.get("clickCount", 1)
    modifiers = params.get("modifiers") or []
    hold_ms = params.get("holdMs", 0)
    if button not in TRUSTED_CLICK_BUTTONS:
        return {"error": f"trustedClick button must be left, right or middle, not {button!r}"}
    # 2.0 == 2, but the backends count presses with range(); True == 1 too.
    if type(click_count) is not int or click_count not in (1, 2):
        return {"error": f"trustedClick clickCount must be 1 or 2, not {click_count!r}"}
    if not isinstance(modifiers, list) or any(m not in TRUSTED_CLICK_MODIFIERS for m in modifiers):
        return {"error": f"trustedClick modifiers must be a list of Shift, Control, Alt and Meta, not {modifiers!r}"}
    if type(hold_ms) is not int or not 0 <= hold_ms <= TRUSTED_HOLD_MAX_MS:
        return {"error": f"trustedClick holdMs must be an integer from 0 to {TRUSTED_HOLD_MAX_MS}, not {hold_ms!r}"}
    if hold_ms and click_count != 1:
        return {"error": "trustedClick holdMs needs clickCount 1"}
    # One press per key, in a fixed order.
    return button, click_count, tuple(m for m in TRUSTED_CLICK_MODIFIERS if m in modifiers), hold_ms / 1000


_QUARTZ_BUTTONS = {
    "left": ("kCGEventLeftMouseDown", "kCGEventLeftMouseUp", "kCGMouseButtonLeft"),
    "right": ("kCGEventRightMouseDown", "kCGEventRightMouseUp", "kCGMouseButtonRight"),
    "middle": ("kCGEventOtherMouseDown", "kCGEventOtherMouseUp", "kCGMouseButtonCenter"),
}
_QUARTZ_MODIFIER_FLAGS = {"Shift": "kCGEventFlagMaskShift", "Control": "kCGEventFlagMaskControl",
                          "Alt": "kCGEventFlagMaskAlternate", "Meta": "kCGEventFlagMaskCommand"}
_CLICLICK_KEYS = {"Shift": "shift", "Control": "ctrl", "Alt": "alt", "Meta": "cmd"}
_CLICLICK_COMMANDS = {("left", 1): "c", ("left", 2): "dc", ("right", 1): "rc"}


def _mac_click_backend():
    """The backend _mac_click_screen uses: "quartz", "cliclick", or None when neither is there."""
    try:
        import Quartz  # noqa: F401
    except ImportError:
        return "cliclick" if shutil.which("cliclick") else None
    return "quartz"


def _cliclick_refusal(button, click_count, hold=0.0):
    """The {error} for a click cliclick cannot send, else None."""
    if (button, click_count) in _CLICLICK_COMMANDS and not hold:
        return None
    what = ("hold the button" if hold else "middle-click" if button == "middle"
            else "double-click with the right button")
    return {"error": f"trustedClick cannot {what} with cliclick; install pyobjc Quartz "
                     "(uvx --from 'kitsune-browser-mcp[macos]' kitsune), which can"}


def _quartz_pointer(Quartz):
    """(position, None) of the pointer, or (None, why it could not be read)."""
    try:
        current = Quartz.CGEventCreate(None)
        if current is None:
            return None, "could not read the pointer position: CGEventCreate returned no event"
        return Quartz.CGEventGetLocation(current), None
    except Exception as e:  # pyobjc raises its own error types
        return None, f"could not read the pointer position: {e}"


def _quartz_warp(Quartz, position):
    # A warp posts no mouse event, but macOS then ignores the user's mouse for about
    # 0.25 s; associating the mouse with the cursor again ends that pause at once.
    error = Quartz.CGWarpMouseCursorPosition(position)
    if error:
        raise RuntimeError(f"CGWarpMouseCursorPosition returned {error}")
    Quartz.CGAssociateMouseAndMouseCursorPosition(True)


def _mac_click_screen(x, y, restore_pointer=True, button="left", click_count=1, modifiers=(), hold=0.0):
    # macOS drops posted mouse events from untrusted processes without an error.
    if refusal := _mac_accessibility_refusal("trustedClick", "nothing was clicked"):
        return refusal

    try:
        import Quartz
    except ImportError:
        Quartz = None
    if Quartz is not None:
        saved, read_error = _quartz_pointer(Quartz) if restore_pointer else (None, None)
        point = (float(x), float(y))
        down, up, mouse_button = (getattr(Quartz, name) for name in _QUARTZ_BUTTONS[button])
        flags = 0
        for modifier in modifiers:
            flags |= getattr(Quartz, _QUARTZ_MODIFIER_FLAGS[modifier])
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, Quartz.CGEventCreateMouseEvent(
            None, Quartz.kCGEventMouseMoved, point, mouse_button))
        time.sleep(0.05)
        # The page reads a double click from the second press's click state, 2.
        for click_state in range(1, click_count + 1):
            if click_state > 1:
                time.sleep(DOUBLE_CLICK_GAP)
            pressed, released = [], []
            for event_type, events in ((down, pressed), (up, released)):
                event = Quartz.CGEventCreateMouseEvent(None, event_type, point, mouse_button)
                Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, click_state)
                if flags:
                    Quartz.CGEventSetFlags(event, flags)
                events.append(event)
            Quartz.CGEventPost(Quartz.kCGHIDEventTap, pressed[0])
            # A held press (#351) lasts up to 10 s; the button is released whatever happens meanwhile.
            try:
                time.sleep(hold or CLICK_PRESS)
            finally:
                Quartz.CGEventPost(Quartz.kCGHIDEventTap, released[0])

        return _with_pointer_restore({"ok": True, "backend": "quartz"}, restore_pointer, read_error,
                                     lambda: _quartz_warp(Quartz, saved))

    cliclick = shutil.which("cliclick")
    if cliclick:
        refusal = _cliclick_refusal(button, click_count, hold)
        if refusal:
            return refusal
        command = _CLICLICK_COMMANDS[(button, click_count)]
        keys = ",".join(_CLICLICK_KEYS[m] for m in modifiers)
        # "p" prints the pointer position as "x,y" before the click in the same run.
        args = [cliclick] + (["p"] if restore_pointer else []) + ([f"kd:{keys}"] if keys else [])
        args += [f"{command}:{_cliclick_coord(x)},{_cliclick_coord(y)}"] + ([f"ku:{keys}"] if keys else [])
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError) as e:
            _release_keys([cliclick, f"ku:{keys}"] if keys else None)
            return {"error": f"cliclick failed: {e}"}
        if result.returncode != 0:
            _release_keys([cliclick, f"ku:{keys}"] if keys else None)
            detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
            return {"error": f"cliclick failed: {detail}"}
        saved = _re.match(r"\s*(-?\d+),(-?\d+)\s*(?:\n|$)", result.stdout or "") if restore_pointer else None
        read_error = None
        if restore_pointer and saved is None:
            read_error = f"could not read the pointer position from cliclick output {(result.stdout or '').strip()!r}"

        def restore():
            move = f"m:{_cliclick_coord(int(saved.group(1)))},{_cliclick_coord(int(saved.group(2)))}"
            moved = subprocess.run([cliclick, move], capture_output=True, text=True, timeout=10)
            if moved.returncode != 0:
                raise RuntimeError((moved.stderr or moved.stdout or "").strip() or f"exit code {moved.returncode}")

        return _with_pointer_restore({"ok": True, "backend": "cliclick"}, restore_pointer, read_error, restore)

    return {
        "error": (
            "trustedClick on macOS needs pyobjc Quartz (run Kitsune with "
            "uvx --from 'kitsune-browser-mcp[macos]' kitsune) or cliclick on PATH "
            "(brew install cliclick). The bridge keeps the Python and PATH of the MCP server "
            "that started it: after adding either, run kitsune-bridge stop so that the next tool "
            f"call from that client restarts it with them; also {_MAC_ACCESSIBILITY_HELP}"
        )
    }


def _release_keys(command):
    """Best effort: release modifier keys (and a held button) a failed click command may have left pressed."""
    if not command:
        return
    try:
        subprocess.run(command, capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


_XDOTOOL_BUTTONS = {"left": "1", "middle": "2", "right": "3"}
_XDOTOOL_KEYS = {"Shift": "shift", "Control": "ctrl", "Alt": "alt", "Meta": "super"}


def _linux_click_unavailable():
    """The {error} when this session cannot send an OS click (no X11, no xdotool), else None."""
    # xdotool cannot move the pointer in a native Wayland session; refuse rather than misclick.
    if os.environ.get("XDG_SESSION_TYPE") == "wayland" or not os.environ.get("DISPLAY"):
        return {"error": "trustedClick on Linux needs an X11 session (DISPLAY set); Wayland is not supported"}
    if not shutil.which("xdotool"):
        return {"error": "trustedClick on Linux needs xdotool on PATH (for example sudo apt install xdotool)"}
    return None


def _linux_click_screen(x, y, restore_pointer=True, button="left", click_count=1, modifiers=(), hold=0.0):
    if unavailable := _linux_click_unavailable():
        return unavailable
    xdotool = shutil.which("xdotool")
    keys = "+".join(_XDOTOOL_KEYS[m] for m in modifiers)
    command = [xdotool, "mousemove", "--sync", str(int(round(x))), str(int(round(y)))]
    command += ["keydown", keys] if keys else []
    if hold:
        command += ["mousedown", _XDOTOOL_BUTTONS[button], "sleep", f"{hold:g}", "mouseup", _XDOTOOL_BUTTONS[button]]
    else:
        command += ["click"] + (["--repeat", "2"] if click_count == 2 else []) + [_XDOTOOL_BUTTONS[button]]
    command += ["keyup", keys] if keys else []
    if restore_pointer:
        # The X server handles the click before this move back to where the first mousemove started.
        command += ["mousemove", "restore"]
    # A failed run may have stopped after a key or the held button went down; release them.
    release = (["mouseup", _XDOTOOL_BUTTONS[button]] if hold else []) + (["keyup", keys] if keys else [])
    try:
        result = subprocess.run(command, capture_output=True, text=True, timeout=10 + hold)
    except (OSError, subprocess.SubprocessError) as e:
        _release_keys([xdotool, *release] if release else None)
        return {"error": f"xdotool failed: {e}"}
    if result.returncode != 0:
        _release_keys([xdotool, *release] if release else None)
        detail = (result.stderr or result.stdout or "").strip() or f"exit code {result.returncode}"
        return {"error": f"xdotool failed: {detail}"}
    return {"ok": True, "backend": "xdotool", "pointerRestored": restore_pointer}


_WIN32_BUTTONS = {"left": (0x0002, 0x0004), "right": (0x0008, 0x0010), "middle": (0x0020, 0x0040)}  # DOWN, UP
_WIN32_KEYS = {"Shift": 0x10, "Control": 0x11, "Alt": 0x12, "Meta": 0x5B}  # VK_SHIFT, VK_CONTROL, VK_MENU, VK_LWIN
KEYEVENTF_KEYUP = 0x0002


def _windows_click_screen(x, y, restore_pointer=True, button="left", click_count=1, modifiers=(), hold=0.0):
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    saved = wintypes.POINT()
    read_error = None
    if restore_pointer and not user32.GetCursorPos(ctypes.byref(saved)):
        read_error = "could not read the pointer position: GetCursorPos failed"
    user32.SetCursorPos(int(round(x)), int(round(y)))
    time.sleep(0.05)
    down, up = _WIN32_BUTTONS[button]
    for modifier in modifiers:
        user32.keybd_event(_WIN32_KEYS[modifier], 0, 0, 0)
    try:
        # A double click is two down/up pairs within the system double-click time.
        for press in range(click_count):
            if press:
                time.sleep(DOUBLE_CLICK_GAP)
            user32.mouse_event(down, 0, 0, 0, 0)
            try:
                time.sleep(hold or CLICK_PRESS)
            finally:
                user32.mouse_event(up, 0, 0, 0, 0)
    finally:
        for modifier in reversed(modifiers):
            user32.keybd_event(_WIN32_KEYS[modifier], 0, KEYEVENTF_KEYUP, 0)

    def restore():
        if not user32.SetCursorPos(saved.x, saved.y):
            raise OSError("SetCursorPos failed")

    return _with_pointer_restore({"ok": True, "backend": "win32"}, restore_pointer, read_error, restore)


def _native_click_screen(x, y, restore_pointer=True, button="left", click_count=1, modifiers=(), hold=0.0):
    if sys.platform == "darwin":
        return _mac_click_screen(x, y, restore_pointer, button, click_count, modifiers, hold)
    if sys.platform.startswith("linux"):
        return _linux_click_screen(x, y, restore_pointer, button, click_count, modifiers, hold)
    if sys.platform.startswith("win"):
        return _windows_click_screen(x, y, restore_pointer, button, click_count, modifiers, hold)
    return {"error": "trustedClick is only implemented on Windows, macOS and Linux (X11)"}


def _pointer_restore_fields(clicked):
    return {key: clicked[key] for key in ("pointerRestored", "pointerRestoreError") if key in clicked}


TRUSTED_CLICK_RESTORE_DELAY = 0.3


def _target_window(point):
    """The tab's window as (left, top, width, height) from a screenPoint result, or None."""
    window = point.get("window")
    keys = ("left", "top", "width", "height")
    if isinstance(window, dict) and all(isinstance(window.get(key), (int, float)) for key in keys):
        return tuple(window[key] for key in keys)
    return None


def _focus_check_click(point, focus, title, process, restore_pointer, button="left", click_count=1, modifiers=(),
                       hold=0.0):
    """(focused, click result or refusal) for an OS click at a screenPoint result; blocking."""
    window = _target_window(point)
    focused = _focus_browser_window(title or point.get("title", ""), process, window) if focus else None
    refusal = _browser_not_at_point(point["screenX"], point["screenY"], process, focused,
                                    BROWSER_AT_POINT_WAIT if focus else 0.0, window)
    return focused, refusal or _native_click_screen(point["screenX"], point["screenY"], restore_pointer,
                                                    button, click_count, modifiers, hold)


def _unbound_screen_click(params):
    spaces = [params[key] for key in ("coordinateSpace", "space") if key in params]
    if "screen" in spaces:
        return _action_error("Screen coordinates cannot be bound to an owned tab; nothing was done",
                             "unsupported_target", retryable=False,
                             hint="Use a ref or viewport coordinates on an originally agent-created tab, not absolute screen coordinates.")
    if any(space != "viewport" for space in spaces):
        return _action_error("Native clicks require coordinateSpace=viewport", "unsupported_target", retryable=False,
                             hint="Use viewport coordinates or a ref on an originally agent-created tab.")
    return None


def _trusted_click_coordinates(params):
    coords = params.get("coords") or {}
    if not isinstance(coords, dict):
        return _action_error("coords must contain numeric x and y", "invalid_coordinates", retryable=False)
    x, y = params.get("x", coords.get("x")), params.get("y", coords.get("y"))
    # Missing coordinates are checked by the required-target validation; supplied ones must be numeric.
    screen = (params.get("coordinateSpace") or params.get("space")) == "screen"
    if any(type(value) not in (int, float) or not math.isfinite(value) or (not screen and value < 0)
           for value in (x, y) if value is not None):
        return _action_error("OS click coordinates must be finite numbers inside the page viewport",
                             "invalid_coordinates", retryable=False,
                             hint="Use finite in-page viewport coordinates or a visible element ref.")
    return None


async def _handoff_native_refusal(params, point):
    """Late bound check for session callers; handoff targets are refused by the extension.

    Native input remains supported on originally agent-created tabs. This check does not
    make their extension-to-OS dispatch atomic or cancel an OS operation already started.
    """
    if _handoff_identity.get() is None:
        return None
    tab_id = point.get("tabId", params.get("tabId"))
    if tab_id is None:
        return _action_error("Native input has no bound tab", "user_tab_read_only", retryable=False,
                             hint="Name an owned tab explicitly; no OS input was sent.")
    result = await send_to_extension("checkTabWrite", {"tabId": tab_id, "writeAction": "trustedClick"})
    if isinstance(result, dict) and result.get("ok") is True:
        return None
    if isinstance(result, dict) and result.get("error"):
        return result
    return _action_error("Native tab authorization could not be verified", "user_tab_read_only", retryable=False,
                         hint="No OS input was sent; use DOM operations or create a new own tab for native input.")


async def trusted_click(params):
    """Use a real OS-level mouse click at a browser viewport coordinate."""
    if refusal := _unbound_screen_click(params) or _trusted_click_coordinates(params):
        return refusal
    selector = params.get("selector") or ""
    coords = params.get("coords") or {}
    focus = params.get("focus", False)
    x = params.get("x", coords.get("x"))
    y = params.get("y", coords.get("y"))

    if not selector and (x is None or y is None):
        return {"error": "trustedClick requires selector or x/y coordinates"}
    options = _trusted_click_options(params)
    if isinstance(options, dict):
        return options
    button, click_count, modifiers, hold = options

    title = params.get("title") or ""
    process = params.get("process") or ""
    restore_pointer = params.get("restorePointer", True) is not False

    mac_backend = _mac_click_backend() if sys.platform == "darwin" else None
    # Refuse before focusing the browser or showing the tab for a click that cannot be sent.
    if mac_backend == "cliclick" and (refusal := _cliclick_refusal(button, click_count, hold)):
        return refusal

    point_params = {"selector": selector, "x": x, "y": y, "click": True}
    if params.get("first"):
        point_params["first"] = True
    if params.get("tabId") is not None:
        point_params["tabId"] = params.get("tabId")
    if modifiers and mac_backend != "quartz":
        # Their key presses (cliclick, xdotool, Windows) are the agent's, not the user's typing.
        # Quartz sets event flags and presses no keys, so the user's own keys still count.
        point_params["modifiers"] = list(modifiers)
    # The extension shows a target tab that is not shown for the click (previousTabId) and
    # refuses with user_active when the user is using either tab.
    point = await send_to_extension("screenPoint", point_params)

    if "error" in point:
        return point

    # Focus (up to about 1 s of frontmost polling), the window check (up to BROWSER_AT_POINT_WAIT)
    # and the click's own sleeps all run off the event loop, which serves every client (#336).
    try:
        if refusal := await _handoff_native_refusal(params, point):
            return refusal
        focused, clicked = await asyncio.to_thread(_focus_check_click, point, focus, title, process,
                                                   restore_pointer, button, click_count, modifiers, hold)
    finally:
        if point.get("previousTabId") is not None:
            # The OS delivers the click asynchronously; let it land before showing the user's tab again.
            await asyncio.sleep(TRUSTED_CLICK_RESTORE_DELAY)
            await send_to_extension("restoreActiveTab", {"tabId": point["previousTabId"], "from": point.get("tabId")})
    if "error" in clicked:
        return clicked

    return {
        "ok": True,
        "trusted": True,
        "screenX": point["screenX"],
        "screenY": point["screenY"],
        "viewportX": point["viewportX"],
        "viewportY": point["viewportY"],
        # The page zoom the extension converted the viewport point with (#307).
        "zoom": point.get("zoom", 1),
        "title": point.get("title", ""),
        "focused": bool(focused),
        "focusRequested": bool(focus),
        "clickBackend": clicked.get("backend"),
        **_pointer_restore_fields(clicked),
    }


# ── Trusted drag (#351) ──
# Synthetic drags let a page capture their pointer (#721), but a pointer-capture handle that
# checks isTrusted still ignores them and needs a real OS drag. macOS only, through Quartz: the
# press, the moves and the release go to the window under the pointer, so both ends must be in
# the tab's own window.

TRUSTED_DRAG_DEFAULT_STEPS = 10
TRUSTED_DRAG_MAX_STEPS = 50
# Between moves, about as often as a real pointer reports them.
TRUSTED_DRAG_STEP_DELAY = 0.016
# After the press, so the page's pointerdown handler captures the pointer before it moves.
TRUSTED_DRAG_PRESS_DELAY = 0.05


def _mac_drag_unavailable():
    """The {error} when this process cannot send an OS drag, else None."""
    if sys.platform != "darwin":
        return {"error": "Trusted drag is only implemented on macOS; nothing was dragged",
                "code": "unsupported_platform", "retryable": False}
    try:
        import Quartz  # noqa: F401
    except ImportError:
        return {"error": "Trusted drag on macOS needs pyobjc Quartz (run Kitsune with "
                         "uvx --from 'kitsune-browser-mcp[macos]' kitsune); nothing was dragged",
                "code": "unsupported_platform", "retryable": False}
    return _mac_accessibility_refusal("Trusted drag", "nothing was dragged")


def _mac_drag_screen(start, end, steps):
    """Press the left button at desktop point start, move to end in steps and release there, then
    move the pointer back; blocking."""
    import Quartz
    saved, read_error = _quartz_pointer(Quartz)
    button = Quartz.kCGMouseButtonLeft

    def post(kind, point):
        event = Quartz.CGEventCreateMouseEvent(None, kind, (float(point[0]), float(point[1])), button)
        if kind in (Quartz.kCGEventLeftMouseDown, Quartz.kCGEventLeftMouseUp):
            Quartz.CGEventSetIntegerValueField(event, Quartz.kCGMouseEventClickState, 1)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)

    held_at = None  # where the button is down; None while it is up
    try:
        post(Quartz.kCGEventMouseMoved, start)
        time.sleep(0.05)
        post(Quartz.kCGEventLeftMouseDown, start)
        held_at = start
        time.sleep(TRUSTED_DRAG_PRESS_DELAY)
        for step in range(1, steps + 1):
            point = tuple(a + (b - a) * step / steps for a, b in zip(start, end))
            post(Quartz.kCGEventLeftMouseDragged, point)
            held_at = point
            time.sleep(TRUSTED_DRAG_STEP_DELAY)
        post(Quartz.kCGEventLeftMouseUp, end)
        held_at = None
        result = {"ok": True, "backend": "quartz"}
    except Exception as e:  # pyobjc raises its own error types
        result = {"error": f"The trusted drag stopped partway: {e}", "code": "drag_interrupted",
                  "retryable": False,
                  "hint": "The button was released where the drag stopped, so the page may have seen part of "
                          "the drag or a drop there. Check the page before dragging again.",
                  "backend": "quartz"}
    finally:
        if held_at is not None:
            # Never leave the user's button held down; release where the pointer is, not at the end.
            post(Quartz.kCGEventLeftMouseUp, held_at)
    return _with_pointer_restore(result, True, read_error, lambda: _quartz_warp(Quartz, saved))


def _focus_check_drag(start, end, focus, process, steps):
    """(focused, drag result or refusal) for an OS drag between two screenPoint results; blocking."""
    focused = _focus_browser_window(start.get("title", ""), process) if focus else None
    window = _target_window(start)
    for point, wait in ((start, BROWSER_AT_POINT_WAIT if focus else 0.0), (end, 0.0)):
        refusal = _browser_not_at_point(point["screenX"], point["screenY"], process, focused, wait, window)
        if refusal:
            return focused, refusal
    return focused, _mac_drag_screen((start["screenX"], start["screenY"]), (end["screenX"], end["screenY"]), steps)


async def trusted_drag(params):
    """Drag with the OS pointer from the selector's element to the `to` element (#351)."""
    selector, to = params.get("selector") or "", params.get("to") or ""
    if not selector or not to:
        return {"error": "trustedDrag needs selector and to (CSS selectors or refs): the element to press "
                         "and the element to release over"}
    steps = params.get("steps", TRUSTED_DRAG_DEFAULT_STEPS)
    if type(steps) is not int or not 1 <= steps <= TRUSTED_DRAG_MAX_STEPS:
        return {"error": f"trustedDrag steps must be an integer from 1 to {TRUSTED_DRAG_MAX_STEPS}"}
    if refusal := _mac_drag_unavailable():
        return refusal
    target = {"click": True, **({"first": True} if params.get("first") else {})}
    if params.get("tabId") is not None:
        target["tabId"] = params["tabId"]
    # The extension shows a target tab that is not shown (previousTabId) and refuses with
    # user_active when the user is using it. The source is scrolled into view; the destination is
    # measured without scrolling, so the source's point stays valid.
    start = await send_to_extension("screenPoint", {**target, "selector": selector})
    if "error" in start:
        return start
    end = {}
    try:
        end = await send_to_extension("screenPoint", {**target, "selector": to, "scroll": False})
        if "error" in end:
            return end
        # Focus, the window checks and the drag's sleeps run off the event loop (#336).
        # focus=false (bridge callers only) leaves bringing the browser to the front to the caller.
        if refusal := await _handoff_native_refusal(params, start):
            return refusal
        focused, dragged = await asyncio.to_thread(_focus_check_drag, start, end,
                                                   params.get("focus", True) is not False,
                                                   params.get("process") or "", steps)
    finally:
        # The destination's screenPoint showed the tab again if the user had switched tabs meanwhile;
        # the tab they switched to comes back first, and the earlier one only if the agent's tab is
        # still shown then (restoreActiveTab checks).
        shown = [point for point in (end, start) if point.get("previousTabId") is not None]
        if shown:
            await asyncio.sleep(TRUSTED_CLICK_RESTORE_DELAY)
        for point in shown:
            await send_to_extension("restoreActiveTab", {"tabId": point["previousTabId"], "from": point.get("tabId")})
    if "error" in dragged:
        return dragged
    return {"ok": True, "trusted": True, "steps": steps, "focused": bool(focused),
            "from": {key: start[key] for key in ("screenX", "screenY", "viewportX", "viewportY")},
            "to": {key: end[key] for key in ("screenX", "screenY", "viewportX", "viewportY")},
            "zoom": start.get("zoom", 1), "clickBackend": dragged.get("backend"), **_pointer_restore_fields(dragged)}


# ── Trusted keyboard (#346, #347) ──
# Real OS key events, for pages that ignore synthetic input (one-time-code fields) and for
# commands only a real keyboard runs (paste, copy, find). On macOS through Quartz, on Windows
# through SendInput (#718): OS keys go to the frontmost app, so every key is sent only while the
# browser is frontmost and the target field has the page's focus; the first key that would land
# elsewhere stops the command.

TRUSTED_TYPE_MAX_CHARS = 1000
TRUSTED_KEY_DEFAULT_DELAY_MS = 30
TRUSTED_KEY_MAX_DELAY_MS = 1000
# macOS virtual key codes (US ANSI positions; layouts move characters, not these keys).
_MAC_KEY_CODES = {
    **dict(zip("asdfhgzxcv", range(10))),
    "b": 11, "q": 12, "w": 13, "e": 14, "r": 15, "y": 16, "t": 17, "1": 18, "2": 19, "3": 20, "4": 21,
    "6": 22, "5": 23, "=": 24, "9": 25, "7": 26, "-": 27, "8": 28, "0": 29, "]": 30, "o": 31, "u": 32,
    "[": 33, "i": 34, "p": 35, "l": 37, "j": 38, "'": 39, "k": 40, ";": 41, "\\": 42, ",": 43, "/": 44,
    "n": 45, "m": 46, ".": 47, "`": 50,
    "Enter": 36, "Tab": 48, "Space": 49, "Backspace": 51, "Escape": 53, "Delete": 117, "Home": 115,
    "End": 119, "PageUp": 116, "PageDown": 121, "ArrowLeft": 123, "ArrowRight": 124, "ArrowDown": 125,
    "ArrowUp": 126, "F1": 122, "F2": 120, "F3": 99, "F4": 118, "F5": 96, "F6": 97, "F7": 98, "F8": 100,
    "F9": 101, "F10": 109, "F11": 103, "F12": 111,
}
# Windows virtual-key codes for the same keys (US layout positions for the punctuation, as above).
_WIN32_KEY_CODES = {
    **{key: ord(key.upper()) for key in "abcdefghijklmnopqrstuvwxyz0123456789"},
    "=": 0xBB, "-": 0xBD, "]": 0xDD, "[": 0xDB, "'": 0xDE, ";": 0xBA, "\\": 0xDC, ",": 0xBC, "/": 0xBF,
    ".": 0xBE, "`": 0xC0,
    "Enter": 0x0D, "Tab": 0x09, "Space": 0x20, "Backspace": 0x08, "Escape": 0x1B, "Delete": 0x2E, "Home": 0x24,
    "End": 0x23, "PageUp": 0x21, "PageDown": 0x22, "ArrowLeft": 0x25, "ArrowUp": 0x26, "ArrowRight": 0x27,
    "ArrowDown": 0x28, **{f"F{n}": 0x6F + n for n in range(1, 13)},
}
# Keys outside the numeric keypad that share its scan codes, and the Windows key: sent as extended
# keys, or Windows reads the arrows and the navigation keys as keypad keys.
_WIN32_EXTENDED_KEYS = frozenset((0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2E, 0x5B))


def _parse_trusted_chord(keys):
    """(modifiers, key, canonical name) of a Playwright-style chord ("Meta+V"), or an {error}."""
    if not isinstance(keys, str) or not keys.strip():
        return {"error": "keys must be a chord such as Meta+V"}
    *mods, key = keys.split("+") if len(keys) > 1 and not keys.endswith("+") else [keys]
    if any(mod not in TRUSTED_CLICK_MODIFIERS for mod in mods) or len(set(mods)) != len(mods):
        return {"error": f"keys modifiers must be Shift, Control, Alt and Meta, not {keys!r}"}
    key = key.lower() if len(key) == 1 else key
    if key not in _MAC_KEY_CODES:
        return {"error": f"keys names an unknown key: {key!r}"}
    modifiers = tuple(m for m in TRUSTED_CLICK_MODIFIERS if m in mods)
    return modifiers, key, "+".join((*modifiers, key))


# Chords that close or quit the browser, or leave it for another app, are never sent.
_TRUSTED_KEY_DENIED = frozenset(_parse_trusted_chord(c)[2] for c in (
    "Meta+Q", "Meta+W", "Meta+Shift+W", "Meta+Alt+W", "Meta+Alt+Escape", "Meta+H", "Meta+Alt+H", "Meta+M",
    "Meta+Tab", "Meta+Space", "Control+Space", "Control+Q", "Control+W", "Control+Shift+W", "Alt+F4"))
# On Windows, Meta is the Windows key, whose chords are shell shortcuts (Win+L locks the session),
# and these switch to another window, open the Start menu or the Task Manager: none is ever sent there.
_TRUSTED_KEY_DENIED_WINDOWS = frozenset(_parse_trusted_chord(c)[2] for c in (
    "Alt+Tab", "Shift+Alt+Tab", "Alt+Escape", "Control+Escape", "Alt+Space", "Control+Shift+Escape"))
# Chords that act outside the page (save and open dialogs, printing): held in ask mode.
TRUSTED_KEY_OUTSIDE_PAGE = frozenset(_parse_trusted_chord(c)[2] for c in (
    "Meta+S", "Meta+Shift+S", "Meta+P", "Meta+O", "Control+S", "Control+Shift+S", "Control+P", "Control+O"))


def _trusted_key_refusal(params):
    """Browser target shortcuts cannot be authorized by ownership of the focused page field."""
    chord = _parse_trusted_chord(params.get("keys"))
    if isinstance(chord, dict):
        return chord
    modifiers, key, name = chord
    if name in _TRUSTED_KEY_DENIED:
        return {"error": f"{name} closes, quits or leaves the browser; trusted keys never send it",
                "code": "key_denied", "retryable": False}
    if sys.platform.startswith("win") and ("Meta" in modifiers or name in _TRUSTED_KEY_DENIED_WINDOWS):
        return {"error": f"{name} is a Windows shortcut that may leave the browser; trusted keys never send it "
                         "on Windows", "code": "key_denied", "retryable": False,
                "hint": "Meta is the Windows key there; browser and editing shortcuts use Control (Control+V pastes)."}
    if _user_tabs_writable.get():
        return None
    mods = set(modifiers)
    browser_modifier = bool(mods & {"Meta", "Control"})
    escapes = (
        (key in "0123456789" and bool(mods & {"Meta", "Control", "Alt"}))
        or (key in {"Tab", "PageUp", "PageDown", "`"} and bool(mods & {"Meta", "Control", "Alt"}))
        or (browser_modifier and key in {"t", "n", "w", "q", "l", "k", "e", "r", "o", "b", "h", "j", "u", "[", "]"})
        or (browser_modifier and bool(mods & {"Alt", "Shift"}) and key in {"a", "p", "m", "i", "j", "c", "k", "u"})
        or ("Alt" in mods and key in {"d", "Home", "ArrowLeft", "ArrowRight"})
        or ("Meta" in mods and key in {"ArrowLeft", "ArrowRight"})
        or key in {"Tab", "F1", "F4", "F5", "F6", "F10", "F11", "F12"}
    )
    if escapes:
        return {"error": f"{name} may target browser tabs, windows or navigation outside the owned page",
                "code": "key_denied", "retryable": False,
                "hint": "Use explicit element focus or a DOM/tab-scoped API on an owned tab instead; OS shortcut destinations cannot be authorized."}
    return None


def _trusted_type_refusal(params):
    # trustedType emits actual Tab keys, not Unicode text, for tabs embedded in a string.
    # Reject the whole string before focusing or typing any preceding characters.
    if not _user_tabs_writable.get() and isinstance(params.get("text"), str) and "\t" in params["text"]:
        return {"error": "Trusted Tab traversal may leave the owned page; no text was typed",
                "code": "key_denied", "retryable": False,
                "hint": "Use explicit element focus or a DOM-scoped fill to enter tab characters."}
    return None


def _keyboard_unavailable():
    """The {error} when this process cannot send OS keys, else None. Windows needs nothing more."""
    return None if sys.platform.startswith("win") else _mac_keyboard_unavailable()


def _mac_keyboard_unavailable():
    """The {error} when this process cannot send OS keys on macOS, else None."""
    if sys.platform != "darwin":
        return {"error": "Trusted keyboard input is only implemented on macOS and Windows; nothing was typed",
                "code": "unsupported_platform", "retryable": False}
    try:
        import AppKit  # noqa: F401
        import Quartz  # noqa: F401
    except ImportError:
        return {"error": "Trusted keyboard input on macOS needs pyobjc Quartz (run Kitsune with "
                         "uvx --from 'kitsune-browser-mcp[macos]' kitsune); nothing was typed",
                "code": "unsupported_platform", "retryable": False}
    # macOS drops posted events from untrusted processes without an error.
    return _mac_accessibility_refusal("Trusted keyboard input", "nothing was typed")


def _mac_frontmost_pid():
    """The pid of the frontmost app, which receives OS key events; 0 when unknown."""
    import AppKit
    app = AppKit.NSWorkspace.sharedWorkspace().frontmostApplication()
    return int(app.processIdentifier()) if app is not None else 0


def _mac_post_key(code, flags=0, text=None):
    """One key press (down and up). text: the characters it types, whatever the layout."""
    import Quartz
    for down in (True, False):
        event = Quartz.CGEventCreateKeyboardEvent(None, code, down)
        if text is not None:
            Quartz.CGEventKeyboardSetUnicodeString(event, len(text.encode("utf-16-le")) // 2, text)
        Quartz.CGEventSetFlags(event, flags)
        Quartz.CGEventPost(Quartz.kCGHIDEventTap, event)


def _mac_post_chord(modifiers, key):
    import Quartz
    flags = 0
    for modifier in modifiers:
        flags |= getattr(Quartz, _QUARTZ_MODIFIER_FLAGS[modifier])
    _mac_post_key(_MAC_KEY_CODES[key], flags)


def _mac_post_char(char):
    """A character as a key press carrying it as Unicode text; Enter and Tab as their keys."""
    if char == "\n":
        _mac_post_key(_MAC_KEY_CODES["Enter"])
    elif char == "\t":
        _mac_post_key(_MAC_KEY_CODES["Tab"])
    else:
        _mac_post_key(0, 0, char)


INPUT_KEYBOARD = 1
KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_UNICODE = 0x0004
MAPVK_VK_TO_VSC = 0


class _Win32KeyboardInput(ctypes.Structure):
    _fields_ = [("wVk", ctypes.c_uint16), ("wScan", ctypes.c_uint16), ("dwFlags", ctypes.c_uint32),
                ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t)]


class _Win32MouseInput(ctypes.Structure):
    # Never sent: as the union's largest member it sets sizeof(INPUT), which SendInput checks.
    _fields_ = [("dx", ctypes.c_int32), ("dy", ctypes.c_int32), ("mouseData", ctypes.c_uint32),
                ("dwFlags", ctypes.c_uint32), ("time", ctypes.c_uint32), ("dwExtraInfo", ctypes.c_size_t)]


class _Win32InputUnion(ctypes.Union):
    _fields_ = [("ki", _Win32KeyboardInput), ("mi", _Win32MouseInput)]


class _Win32Input(ctypes.Structure):
    _fields_ = [("type", ctypes.c_uint32), ("u", _Win32InputUnion)]


def _windows_foreground_window():
    """The top-level window that receives OS key events, 0 when there is none."""
    user32 = ctypes.windll.user32
    hwnd = user32.GetForegroundWindow()
    return user32.GetAncestor(hwnd, GA_ROOT) if hwnd else 0


def _windows_send_keys(events):
    """Send (virtual key, scan code, flags) key events in one SendInput call, which no other input
    interleaves. None, or the {error} when Windows inserted fewer events than asked (UIPI blocks
    input to a process of higher integrity, such as a browser run as administrator)."""
    user32 = ctypes.windll.user32

    def send(batch):
        inputs = (_Win32Input * len(batch))(*(
            _Win32Input(INPUT_KEYBOARD, _Win32InputUnion(ki=_Win32KeyboardInput(vk, scan, flags, 0, 0)))
            for vk, scan, flags in batch))
        return user32.SendInput(len(batch), inputs, ctypes.sizeof(_Win32Input))

    inserted = send(events)
    if inserted == len(events):
        return None
    # Best effort: never leave a modifier or key down that a partial insert pressed.
    send([event for event in events if event[2] & KEYEVENTF_KEYUP])
    return {"error": f"Windows accepted {inserted} of {len(events)} key events; the key was not typed",
            "code": "keyboard_input_blocked", "retryable": False,
            "hint": "Windows blocks OS input to a browser that runs as administrator when the Kitsune bridge "
                    "does not; run both at the same level. Check the field before typing again.",
            "state": {"reason": "send_input_short", "inserted": inserted, "requested": len(events)}}


def _windows_post_chord(modifiers, key):
    """Press the modifiers, press and release the key, release the modifiers; None or the {error}."""
    user32 = ctypes.windll.user32
    codes = [_WIN32_KEYS[modifier] for modifier in modifiers] + [_WIN32_KEY_CODES[key]]

    def event(code, flags):
        flags |= KEYEVENTF_EXTENDEDKEY if code in _WIN32_EXTENDED_KEYS else 0
        # The scan code gives the page's KeyboardEvent.code.
        return code, user32.MapVirtualKeyW(code, MAPVK_VK_TO_VSC), flags

    return _windows_send_keys([event(code, 0) for code in codes] +
                              [event(code, KEYEVENTF_KEYUP) for code in reversed(codes)])


def _windows_post_char(char):
    """A character as Unicode key events (one per UTF-16 unit), whatever the layout; Enter and Tab
    as their keys. None or the {error}."""
    if char == "\n":
        return _windows_post_chord((), "Enter")
    if char == "\t":
        return _windows_post_chord((), "Tab")
    data = char.encode("utf-16-le")
    events = []
    for unit in (int.from_bytes(data[i:i + 2], "little") for i in range(0, len(data), 2)):
        events += [(0, unit, KEYEVENTF_UNICODE), (0, unit, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)]
    return _windows_send_keys(events)


def _trusted_chord_name(keys):
    chord = _parse_trusted_chord(keys)
    return None if isinstance(chord, dict) else chord[2]


def _trusted_keys_timeout(body):
    """A direct trustedType's request timeout: the click, then each key with its checks and delay."""
    text, delay = body.get("text"), body.get("delayMs", TRUSTED_KEY_DEFAULT_DELAY_MS)
    keys = len(text) if isinstance(text, str) else 0
    per_key = (delay if type(delay) in (int, float) and delay >= 0 else TRUSTED_KEY_DEFAULT_DELAY_MS) + 150
    return 35 + min(keys, TRUSTED_TYPE_MAX_CHARS) * per_key / 1000


def _trusted_key_stopped(reason, sent, hint):
    return {"error": "The trusted keyboard command stopped before a key could land outside its target",
            "code": "keyboard_focus_lost", "retryable": True, "hint": hint,
            "state": {"reason": reason, "keysSent": sent}}


async def _trusted_keys(params, units, post_unit):
    """Shows the target's tab, clicks the target with the OS pointer to focus it, then sends
    each unit with post_unit (blocking, off the event loop; it returns None or an {error}) while
    the browser stays frontmost and the target keeps the page's focus. Cleanup restores the
    previous tab only if the temporarily shown tab is idle and its authenticated transition is
    still valid."""
    selector = params.get("selector") or ""
    if not selector:
        return {"error": "Trusted keyboard input needs selector or ref: the field it focuses and types into"}
    if refusal := _keyboard_unavailable():
        return refusal
    delay = params.get("delayMs", TRUSTED_KEY_DEFAULT_DELAY_MS)
    if type(delay) not in (int, float) or not 0 <= delay <= TRUSTED_KEY_MAX_DELAY_MS:
        return {"error": f"delayMs must be between 0 and {TRUSTED_KEY_MAX_DELAY_MS}"}
    target = {"selector": selector, **({"first": True} if params.get("first") else {})}
    point_params = {**target, "click": True}
    if params.get("tabId") is not None:
        point_params["tabId"] = target["tabId"] = params["tabId"]
    process = params.get("process") or ""
    point = await send_to_extension("screenPoint", point_params)
    if "error" in point:
        return point
    target.setdefault("tabId", point.get("tabId"))
    if target["tabId"] is None:
        target.pop("tabId")
    sent = 0
    try:
        # The click that focuses the field also proves the tab's window is at its point (#336).
        # focus=false (bridge callers only) leaves bringing the browser to the front to the caller.
        if refusal := await _handoff_native_refusal(params, point):
            return refusal
        focused, clicked = await asyncio.to_thread(_focus_check_click, point, params.get("focus", True) is not False,
                                                   "", process, True)
        if "error" in clicked:
            return clicked
        if sys.platform.startswith("win"):
            # Stricter than the frontmost app on macOS: keys go to the foreground window, which must
            # stay the tab's own window (the one the click checked), not another of the same browser.
            front = await asyncio.to_thread(_windows_root_window_at, point["screenX"], point["screenY"])
            frontmost = _windows_foreground_window
        else:
            window = await asyncio.to_thread(_mac_window_at, point["screenX"], point["screenY"])
            front, frontmost = (window[0] if window else 0), _mac_frontmost_pid
        prepared = await send_to_extension("agentInput", {**target, "ms": 2000 + len(units) * (delay + 200)})
        if isinstance(prepared, dict) and prepared.get("error"):
            return prepared
        for unit in units:
            if not front or await asyncio.to_thread(frontmost) != front:
                return _trusted_key_stopped("not_frontmost", sent, "Another app or window came to the front; nothing "
                                            "more was typed. Ask the user to leave the browser in front, then retry.")
            state = await send_to_extension("focusState", target)
            if "error" in state:
                return {**state, "state": {**(state.get("state") or {}), "keysSent": sent}}
            if not state.get("focused"):
                return _trusted_key_stopped("target_not_focused", sent, "The target lost the page's focus (the "
                                            "user or the page moved it); nothing more was typed.")
            if failed := await asyncio.to_thread(post_unit, unit):
                return {**failed, "state": {**(failed.get("state") or {}), "keysSent": sent}}
            sent += 1
            if delay:
                await asyncio.sleep(delay / 1000)
    finally:
        if point.get("previousTabId") is not None:
            await asyncio.sleep(TRUSTED_CLICK_RESTORE_DELAY)
            await send_to_extension("restoreActiveTab", {"tabId": point["previousTabId"], "from": point.get("tabId")})
    return {"ok": True, "trusted": True, "keysSent": sent, "focused": bool(focused),
            "clickBackend": clicked.get("backend")}


async def trusted_type(params):
    """Type text into a field with the OS keyboard (#346). The text is never reported."""
    if refusal := _trusted_type_refusal(params):
        return refusal
    text = params.get("text")
    if not isinstance(text, str) or not text:
        return {"error": "trustedType needs non-empty text"}
    if len(text) > TRUSTED_TYPE_MAX_CHARS:
        return {"error": f"trustedType text is limited to {TRUSTED_TYPE_MAX_CHARS} characters"}
    clear = [("select_all", None), ("key", "Backspace")] if params.get("clear") else []
    units = clear + [("char", c) for c in text] + ([("key", "Enter")] if params.get("submit") else [])

    windows = sys.platform.startswith("win")

    def post(unit):
        kind, value = unit
        if windows:
            if kind == "char":
                return _windows_post_char(value)
            return _windows_post_chord(("Control",), "a") if kind == "select_all" else _windows_post_chord((), value)
        if kind == "char":
            _mac_post_char(value)
        elif kind == "select_all":
            _mac_post_chord(("Meta",), "a")
        else:
            _mac_post_key(_MAC_KEY_CODES[value])

    result = await _trusted_keys(params, units, post)
    if result.get("ok"):
        result["typed"] = sum(1 for kind, _ in units if kind == "char")
    return result


async def trusted_press_key(params):
    """Press one chord with the OS keyboard after focusing its target (#347)."""
    chord = _parse_trusted_chord(params.get("keys"))
    if isinstance(chord, dict):
        return chord
    modifiers, key, name = chord
    if refusal := _trusted_key_refusal(params):
        return refusal
    post_chord = _windows_post_chord if sys.platform.startswith("win") else _mac_post_chord
    result = await _trusted_keys(params, [chord], lambda unit: post_chord(unit[0], unit[1]))
    if result.get("ok"):
        result["keys"] = name
    return result


def _log(msg):
    """Tee print() to in-memory ring buffer so /api/logs can read it back."""
    line = f"[{now()}] {msg}"
    print(line)
    _log_buffer.append(line)
    if len(_log_buffer) > _LOG_MAX:
        del _log_buffer[: len(_log_buffer) - _LOG_MAX]


AUDIT_REDACTED = "[redacted]"
# Params holding typed text or stored secrets (cookie, storage and clipboard
# contents); selectors, refs, tabId, op, name, url and key stay, except a
# keypress key that types itself (_typed_key).
# selectOption values are always redacted: the bridge only sees a selector/ref,
# and whether the <select> is sensitive (isSensitiveField) is known only in the page.
_AUDIT_SECRET_PARAMS = {
    "type": ("text",),
    "fill": ("value",),
    "setEditableContent": ("value",),
    "keypress": ("text",),
    "selectOption": ("value", "values"),
    "handleDialog": ("prompt_text",),
    "cookies": ("value",),
    "storageOp": ("value",),
    "clipboard": ("text",),
    "trustedType": ("text",),
    "uploadFile": ("data",),
}

# JS bodies are dropped: "code" everywhere, plus the JS expressions that
# control-flow steps evaluate in the page.
_AUDIT_JS_PARAMS = {
    "if": ("condition",),
    "while": ("condition",),
    "syncBarrier": ("predicate",),
}


def _typed_key(key, modifiers) -> bool:
    """Whether a keypress key types itself into a field: one character without Control, Alt or
    Meta (#267). Named keys (Enter, Backspace) and shortcuts stay in the audit log."""
    mods = modifiers if isinstance(modifiers, dict) else {}
    return isinstance(key, str) and len(key) == 1 and not any(mods.get(m) for m in ("ctrl", "alt", "meta"))


def _audit_params(action, params):
    """Copy params for the audit log without JS bodies, typed values or secrets.

    Nested commands (batch, parallel, broadcast, retry, if/while/try, sequence)
    are dicts with their own "action" and get the same treatment.
    """
    def scrub(value):
        if isinstance(value, dict):
            if isinstance(value.get("action"), str):
                return _audit_params(value["action"], value)
            return {k: scrub(v) for k, v in value.items()}
        if isinstance(value, list):
            return [scrub(v) for v in value]
        return value

    secret = _AUDIT_SECRET_PARAMS.get(action, ())
    js = _AUDIT_JS_PARAMS.get(action, ())
    out = {}
    for k, v in (params or {}).items():
        if k == "code" or k in js:  # don't log JS bodies
            continue
        if k in secret or (action == "keypress" and k == "key" and _typed_key(v, params.get("modifiers"))):
            out[k] = AUDIT_REDACTED
        elif action == "formFill" and k == "fields":
            # Keys are selectors/labels and stay; every value is typed content.
            out[k] = dict.fromkeys(v, AUDIT_REDACTED) if isinstance(v, dict) else AUDIT_REDACTED
        else:
            out[k] = scrub(v)
    return out


def _audit(action, params, ok, error, ms, **fields):
    """Record one command; fields adds entry keys, such as a history lookup's count and filters."""
    entry = {
        "ts": int(time.time() * 1000),
        "action": action,
        "params": _audit_params(action, params),
        "ok": bool(ok),
        "error": error,
        "ms": int(ms),
        **fields,
    }
    parent = _audit_parent.get()
    if parent is not None:
        entry["parent"] = parent
    if _gateway_tool.get():
        entry["via"] = {"gateway": "browser_tools_call", "tool": _gateway_tool.get()}
    if _client_id.get():
        entry["client"] = _client_id.get()
    if _owner_id.get():
        entry["owner"] = _owner_id.get()
    hold = _direct_hold.get()
    if parent is None and hold is not None and hold["call"] is not None:
        entry["call"] = hold["call"]
    approval = _request_approval.get()
    # A request that spent a user_tab confirm token can still be held by ask-before-act; that hold is not approved.
    if (approval is not None and approval["via"]
            and not (isinstance(params, dict) and params.get("confirmation") == "required")):
        entry["approval"] = approval["via"]
    _audit_log.append(entry)
    if len(_audit_log) > _AUDIT_MAX:
        del _audit_log[: len(_audit_log) - _AUDIT_MAX]


WRITE_ACTIONS = {
    "requestTab",
    "click", "type", "setEditableContent", "scroll", "hover", "fill",
    "navigate", "newTab", "closeTab", "switchTab", "executeJS", "trustedClick", "trustedType", "trustedPressKey",
    "trustedDrag",
    "selectOption", "checkBox", "keypress", "doubleClick", "submitForm",
    "formFill", "fillCredentials", "drag", "cookies", "clipboard", "downloads",
    "clearBrowsingData", "intercept", "clickAndWaitNavigation",
    "pinTab", "muteTab", "duplicateTab", "reloadTabBrowser", "goBack", "goForward",
    "setZoom", "createWindow", "closeWindow", "resizeWindow", "moveTab", "detachTab",
    "storageOp", "reloadExtension", "wakeTab", "highlight", "clearHighlight",
    "uploadFile", "handleDialog", "media", "loadSession",
}


# Composite writes prepare files/OS input before their eventual extension mutation.
# They need an ownership probe even when ask-before-act is disabled.
_PREPARED_TAB_WRITES = {"trustedClick", "trustedDrag", "trustedType", "trustedPressKey", "uploadFile"}


# Repeating these after an unknown outcome could duplicate a side effect (a submit,
# message, payment or deletion), so their timeouts and disconnects are not retryable.
_REPEAT_UNSAFE_ACTIONS = WRITE_ACTIONS | {"uploadCommit", "focusElement", "blurElement"}
# Nothing reached the page, but repeating cannot succeed: until the tab navigates (error_page),
# because the command names several targets (ambiguous_target) or its target selector failed
# to parse or validate before anything was dispatched (unsupported_selector), until the user
# approves closing their tab (needs_user; a v0.7.1 extension's user_tab), until the user grants a
# browser permission (permission_required), until the container step names a batch action
# (unknown_action), until the navigation names a URL that parses (invalid_url), or because the
# target is not what the action sets (wrong_element_type), its <select> has no such option
# (no_such_option) or the Chrome build cannot capture a tab that is not shown (background_tab).
_PERSISTENT_FAILURE_CODES = {"error_page", "ambiguous_target", "unsupported_selector", "needs_user", "user_tab",
                             "user_tab_read_only", "invalid_tab_id", "invalid_window_id", "window_unavailable",
                             "invalid_coordinates", "permission_required", "unknown_action", "invalid_url",
                             "wrong_element_type", "no_such_option", "background_tab"}


def _url_matches(pattern, url, flags=0):
    """re.search for a policy pattern; an invalid pattern matches nothing."""
    try:
        return bool(_re.search(pattern, url, flags))
    except _re.error:
        return False


def _normalize_tab_target(params):
    """Canonicalize scalar IDs before admission; falsy/array values never mean the active tab."""
    raw = (params or {}).get("tabId")
    if raw is None:
        return None
    tab_id = _explicit_tab_id(raw)
    if tab_id is None:
        return _action_error("tabId must be a positive integer or decimal digits", "invalid_tab_id", retryable=False,
                             hint="Use one tab id from browser_tabs; omit tabId for the implicit target.", tabId=raw)
    params["tabId"] = tab_id
    return None


def _normalize_window_target(action, params):
    """Window aliases are not API targets; admission and dispatch use concrete IDs only."""
    if action == "checkTabWrite":
        action = params.get("writeAction")
    raw = (params or {}).get("windowId")
    if raw is None and action not in {"closeWindow", "focusWindow"}:
        return None
    window_id = _explicit_tab_id(raw)
    if window_id is None:
        return _action_error("windowId must be a positive integer or decimal digits", "invalid_window_id",
                             retryable=False, hint="Use a concrete window id from browser_windows; aliases are unsupported.",
                             windowId=raw)
    params["windowId"] = window_id
    return None


def _check_policy(action, params):
    """Return error dict if action/url violates current policy, else None."""
    if invalid := _normalize_tab_target(params) or _normalize_window_target(action, params):
        return invalid
    # Agent JavaScript (an if/while condition, waitForResult, syncBarrier) is refused like js.
    if _policy["readonly"] and (action in WRITE_ACTIONS or action in _ASK_JS_ACTIONS):
        # Read-only sub-ops on cookies/storage/etc. stay allowed.
        sub_op = params.get("op") if isinstance(params, dict) else None
        if action in ("cookies", "clipboard", "storageOp", "downloads") and sub_op in ("get", "read", "list", "snapshot"):
            return None
        return {"error": f"Read-only mode is active; refusing action: {action}"}
    url = params.get("url") if isinstance(params, dict) else None
    if url:
        for pat in _policy.get("deny", []):
            if _url_matches(pat, url):
                return {"error": f"URL denied by policy ({pat}): {url}"}
        allow = _policy.get("allow", [])
        if allow and not any(_url_matches(pat, url) for pat in allow):
            return {"error": f"URL not in allowlist: {url}"}
    return None


# ── History and bookmark lookup (#140, docs/api-reference.md#history-and-bookmarks) ──
# The extension reads history and bookmarks only after the user granted its optional permission
# on the options page; it applies the domain lists and time window sent here and redacts URLs.
# The bridge owns that scope: it starts from the environment, and browser_set_policy can only
# tighten it, so an agent never widens what it may read. These actions are not in
# BATCH_ACTION_MAP, so batch, parallel, broadcast, retry and workflows cannot send them unscoped.
HISTORY_ACTIONS = ("historySearch", "historyVisits", "bookmarksSearch")
HISTORY_ALLOW_ENV = "KITSUNE_HISTORY_ALLOW_DOMAINS"
HISTORY_DENY_ENV = "KITSUNE_HISTORY_DENY_DOMAINS"
HISTORY_MAX_DAYS_ENV = "KITSUNE_HISTORY_MAX_DAYS"
HISTORY_DEFAULT_MAX_DAYS = 30
HISTORY_DEFAULT_LIMIT = 20
HISTORY_LIMIT_MAX = 100  # also HISTORY_LIMIT_MAX in extension/background/history.js
_HISTORY_DOMAIN = _re.compile(r"^[a-z0-9-]+(?:\.[a-z0-9-]+)*$")
_DAY_MS = 86_400_000


def _history_domains(values, source):
    """Normalized domains from a list or a comma-separated string; ValueError names source."""
    if isinstance(values, str):
        values = values.split(",")
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        raise ValueError(f"{source} must be a list of domains")
    domains = []
    for value in values:
        domain = value.strip().lower().removeprefix("*.").strip(".")
        if not domain:
            continue
        if not _HISTORY_DOMAIN.match(domain):
            raise ValueError(f"{source}: {value!r} is not a domain (write example.com; subdomains match too)")
        if domain not in domains:
            domains.append(domain)
    return domains


def _history_max_days(value, source):
    if isinstance(value, str) and value.strip().isdigit():
        value = int(value)
    if type(value) is not int or value < 1:
        raise ValueError(f"{source} must be a whole number of days, at least 1")
    return value


def _history_policy_from_env(environ):
    days = environ.get(HISTORY_MAX_DAYS_ENV, "").strip()
    return {
        "historyAllowDomains": _history_domains(environ.get(HISTORY_ALLOW_ENV, ""), HISTORY_ALLOW_ENV),
        "historyDenyDomains": _history_domains(environ.get(HISTORY_DENY_ENV, ""), HISTORY_DENY_ENV),
        "historyMaxDays": _history_max_days(days, HISTORY_MAX_DAYS_ENV) if days else HISTORY_DEFAULT_MAX_DAYS,
    }


_policy.update(_history_policy_from_env(os.environ))
if os.environ.get("KITSUNE_ASK_NAVIGATION", "").lower() in {"1", "true", "yes", "on"}:
    _policy["askNavigation"] = True
# Every URL deny pattern and non-empty allow list browser_set_policy ever set. History results
# stay filtered by all of them, so loosening the URL policy for page actions never widens history.
_history_url_floor = {"deny": [], "allow": []}


def _covered_by(domain, domains):
    return any(domain == d or domain.endswith("." + d) for d in domains)


def _history_policy_update(body):
    """(updates, problems) for a set-policy body's history keys; ValueError for invalid values.

    The keys may only tighten the current scope: add deny domains, narrow the allow list
    (each entry within a current one), or lower the time window.
    """
    updates, problems = {}, []
    if "historyDenyDomains" in body:
        deny = _history_domains(body["historyDenyDomains"], "historyDenyDomains")
        dropped = [d for d in _policy["historyDenyDomains"] if d not in deny]
        if dropped:
            problems.append(f"historyDenyDomains cannot drop {', '.join(dropped)}")
        updates["historyDenyDomains"] = deny
    if "historyAllowDomains" in body:
        allow = _history_domains(body["historyAllowDomains"], "historyAllowDomains")
        current = _policy["historyAllowDomains"]
        if current and not allow:
            problems.append("historyAllowDomains cannot be emptied, which allows every domain")
        wider = [d for d in allow if current and not _covered_by(d, current)]
        if wider:
            problems.append(f"historyAllowDomains cannot add {', '.join(wider)}")
        updates["historyAllowDomains"] = allow
    if "historyMaxDays" in body:
        days = _history_max_days(body["historyMaxDays"], "historyMaxDays")
        if days > _policy["historyMaxDays"]:
            problems.append(f"historyMaxDays cannot rise above {_policy['historyMaxDays']}")
        updates["historyMaxDays"] = days
    return updates, problems


def _raise_history_url_floor(body):
    for pattern in body.get("deny") or []:
        if pattern not in _history_url_floor["deny"]:
            _history_url_floor["deny"].append(pattern)
    allow = list(body.get("allow") or [])
    if allow and allow not in _history_url_floor["allow"]:
        _history_url_floor["allow"].append(allow)


def _history_url_blocked(url):
    """Whether the URL policy floor hides url from history results (patterns as in _check_policy)."""
    return (any(_url_matches(pattern, url) for pattern in _history_url_floor["deny"])
            or any(not any(_url_matches(pattern, url) for pattern in allow) for allow in _history_url_floor["allow"]))


def _history_request(action, body, now_ms):
    """(extension params, audited params, filters) for a lookup, or an error dict first."""
    filters = {"allowDomains": list(_policy["historyAllowDomains"]),
               "denyDomains": list(_policy["historyDenyDomains"])}
    if action == "historyVisits":
        url = body.get("url")
        if not isinstance(url, str) or not _re.match(r"(?i)https?://", url):
            return {"error": "url must be an http(s) URL"}, None, None
        if _history_url_blocked(url):
            return {"error": f"URL denied by policy: {url}"}, None, None
        params, audited = {"url": url}, {"url": url}
    else:
        query = body.get("query", "")
        limit = body.get("limit", HISTORY_DEFAULT_LIMIT)
        if not isinstance(query, str):
            return {"error": "query must be a string"}, None, None
        if type(limit) is not int or not 1 <= limit <= HISTORY_LIMIT_MAX:
            return {"error": f"limit must be a whole number from 1 to {HISTORY_LIMIT_MAX}"}, None, None
        # Ask for the most results when the URL policy floor may drop some of them.
        params = {"query": query, "limit": HISTORY_LIMIT_MAX if any(_history_url_floor.values()) else limit}
        audited = {"query": query, "limit": limit}
    if action != "bookmarksSearch":
        window_start = now_ms - _policy["historyMaxDays"] * _DAY_MS
        since = body.get("since")
        if since is not None and (isinstance(since, bool) or not isinstance(since, (int, float))
                                  or not math.isfinite(since)):
            return {"error": "since must be epoch milliseconds"}, None, None
        if action == "historySearch":
            audited["since"] = since
        filters.update(maxDays=_policy["historyMaxDays"], startTime=int(max(window_start, since or 0)))
    return {**params, **filters}, audited, filters


async def _history_lookup(action, body):
    """Run one scoped history/bookmark lookup and audit it with its count, never result URLs."""
    t0 = time.time()
    params, audited, filters = _history_request(action, body, int(t0 * 1000))
    if audited is None:
        given = {key: body[key] for key in ("query", "url", "limit", "since") if key in body}
        _audit(action, given, False, params["error"], (time.time() - t0) * 1000, count=0)
        return params
    # A read of browser data, not of a tab: it needs no scheduler scope.
    result = await _send_to_extension_raw(action, params)
    if isinstance(result, dict) and isinstance(result.get("results"), list):
        limit = audited["limit"]
        kept = [item for item in result["results"] if not _history_url_blocked(str(item.get("url", "")))]
        if len(kept) > limit:
            result["truncated"] = True
        result["results"] = kept[:limit]
        result["count"] = len(result["results"])
    if isinstance(result, dict) and "startTime" in filters and not result.get("error"):
        result["since"] = datetime.fromtimestamp(filters["startTime"] / 1000, timezone.utc).isoformat()
    error = result.get("error") if isinstance(result, dict) else "invalid extension reply"
    count = result.get("count", 0) if isinstance(result, dict) and not error else 0
    _audit(action, audited, not error, error, (time.time() - t0) * 1000, count=count,
           filters={**filters, "urlPolicy": any(_history_url_floor.values())})
    return result


# ── needs_user (docs/api-reference.md#action-errors, #376) ──
# A refusal only the user's approval lifts returns code needs_user with state.reason "approval"
# and the code it replaces in state.detail: user_tab (a v0.7.1 extension's refusal
# to close a user tab, mapped in send_to_extension) or confirmation_required (ask-before-act). A
# reason the old state carried moves to state.holdReason. state.approval is "token" where a
# confirm token approves it. A
# direct request's hold takes an audit call id (call), which the MCP server's direct-call checkpoint
# goes by (docs/checkpoint-resume.md).
APPROVAL_DETAILS = ("user_tab", "confirmation_required")


def _approval_detail(result):
    """The code an approval needs_user result replaces (APPROVAL_DETAILS), else None."""
    if isinstance(result, dict) and result.get("code") == "needs_user":
        state = result.get("state") or {}
        if state.get("reason") == "approval":
            return state.get("detail")
    return None


def _hold_call():
    """The audit call id of this direct request's hold, taken on first use; None in a container step."""
    hold = _direct_hold.get()
    if hold is None or _audit_parent.get() is not None:
        return None
    if hold["call"] is None:
        hold["call"] = next(_audit_call_ids)
    return hold["call"]


def _needs_approval(result, message):
    """The approval needs_user result of a refusal with one of APPROVAL_DETAILS' codes; message asks the user."""
    state = dict(result.get("state") or {})
    if "reason" in state:
        state["holdReason"] = state.pop("reason")
    call = _hold_call()
    return {**result, "code": "needs_user", "retryable": False,
            "state": {"reason": "approval", "detail": result["code"], **state, "message": message},
            **({"call": call} if call is not None else {})}


def _tab_label(state):
    return state.get("title") or state.get("url") or f"tab {state.get('tabId')}"


def _refusal_message(action, result):
    """state.message of the extension's user_tab refusal."""
    state = result.get("state") or {}
    if action == "closeWindow":
        return f"Allow the agent to close window {state.get('windowId')}, which has tabs it did not open?"
    return f"Allow the agent to close a tab it did not open ({_tab_label(state)})?"


# ── needs_user hints (docs/api-reference.md#needs_user-hints, #376) ──
# What only the user can do, as Kitsune sees it: the extension reports a sign-in field, a blocked
# sign-in popup or a CAPTCHA frame (sign_in, human_check), or a link only a trusted click opens
# (trusted_input), and an unmet click outcome whose target is still shown is trusted_input too. Each
# is a needs_user object on the result, never a failure: nothing was held or refused for it. The
# bridge adds its message, for the user, and its hint.
NEEDS_USER_HINT = ("Kitsune noticed this; nothing was held for it. If you cannot go on without the user, "
                   "ask them: browser_ask_user(reason, message).")
_HUMAN_CHECK_WIDGETS = {"recaptcha": "reCAPTCHA", "hcaptcha": "hCaptcha", "turnstile": "Cloudflare Turnstile"}


def _needs_user_message(reason, evidence):
    if reason == "sign_in" and evidence.get("popup"):
        host = urlsplit(str(evidence["popup"])).hostname or "a sign-in page"
        return (f"Sign in: the browser blocked the sign-in window ({host}) the agent's click opened. "
                "Click the sign-in button yourself.")
    if reason == "sign_in" and evidence.get("field") == "one-time-code":
        return "Enter the verification code this page asks for."
    if reason == "sign_in":
        return "Sign in on this page."
    if reason == "human_check":
        return f"Complete the {_HUMAN_CHECK_WIDGETS.get(evidence.get('widget'), 'verification')} check on this page."
    if evidence.get("popup_blocked") == "link":
        return "Click the link yourself: the browser blocked the tab the agent's click opened."
    return "Click it yourself: the page ignored the agent's click."


def _needs_user_hint(reason, evidence):
    """A needs_user hint object: reason, message, evidence and hint."""
    return {"reason": reason, "message": _needs_user_message(reason, evidence), "evidence": evidence,
            "hint": NEEDS_USER_HINT}


def _described_needs_user(result):
    """result with the extension's needs_user hint given its message and hint."""
    hint = result.get("needs_user") if isinstance(result, dict) else None
    if (not isinstance(hint, dict) or "message" in hint
            or hint.get("reason") not in ("sign_in", "human_check", "trusted_input")):
        return result
    evidence = hint.get("evidence") if isinstance(hint.get("evidence"), dict) else {}
    return {**result, "needs_user": _needs_user_hint(hint["reason"], evidence)}


# ── browser_ask_user (docs/api-reference.md#browser_ask_userreason-message-tab_idnone, #376) ──
# The agent asks the user for what Kitsune cannot see or do. Nothing reaches the page: the result is a
# needs_user stop (reason agent_request, detail what it asks for) with an audit call id. When its tab
# shows the needs_user hint the agent asks about, state.evidence has it, so the MCP server's
# browser_resume can wait for it to go away.
AGENT_REQUESTS = ("sign_in", "human_check", "trusted_input", "other")
AGENT_REQUEST_MESSAGE_CHARS = 1000


async def _agent_request(body):
    reason, message = body.get("reason"), body.get("message")
    if reason not in AGENT_REQUESTS:
        return {"error": f"reason must be one of {', '.join(AGENT_REQUESTS)}", "code": "invalid_argument",
                "retryable": False}
    if not isinstance(message, str) or not message.strip():
        return {"error": "message must tell the user what to do", "code": "invalid_argument", "retryable": False}
    message = message.strip()[:AGENT_REQUEST_MESSAGE_CHARS]
    state = {"reason": "agent_request", "detail": reason, "message": message}
    tab_id = _coerce_tab_id(body.get("tabId"))
    if tab_id is not None:
        info = await send_to_extension("getPageInfo", {"tabId": tab_id}, timeout=10)
        if not isinstance(info, dict) or info.get("code") == "tab_closed":
            return info
        state["tabId"] = tab_id
        if not info.get("error"):  # an about: page or one still loading is asked about without its details
            state.update({key: info[key] for key in ("url", "title") if info.get(key)})
            seen = info.get("needs_user")
            if isinstance(seen, dict) and seen.get("reason") == reason and isinstance(seen.get("evidence"), dict):
                state["evidence"] = seen["evidence"]
                if reason == "sign_in" and (credential := await _offer_credentials(tab_id)):
                    state["credential"] = credential
    call = _hold_call()  # before the audit entry, which records it
    _audit("askUser", {"reason": reason, **({"tabId": tab_id} if tab_id is not None else {})},
           False, "needs_user", 0)
    hint = "Nothing was done. Ask the user in your reply (state.message) and wait for their answer."
    if "credential" in state:
        hint += " " + login.AGENT_HINT.format(code=state["credential"]["code"])
    return {"ok": False, "error": "The agent needs the user", "code": "needs_user", "retryable": False,
            "state": state, **({"call": call} if call is not None else {}), "hint": hint}


async def _tab_needs_user(body):
    """{tabId, needs_user} of the hint a tab shows now (needs_user null without one), for browser_resume.
    With credential, the code of a terminal sign-in, also how that stands (_credential_status)."""
    tab_id = _coerce_tab_id(body.get("tabId"))
    if tab_id is None:
        return {"error": "tabId is required", "code": "invalid_argument", "retryable": False}
    credential = _credential_status(body.get("credential"))
    info = await send_to_extension("getPageInfo", {"tabId": tab_id}, timeout=10)
    if not isinstance(info, dict) or info.get("error"):
        # A sign-in can close its tab; how the terminal sign-in ended is still known.
        return {**info, "credential": credential} if isinstance(info, dict) and credential else info
    return {"ok": True, "tabId": tab_id, "needs_user": info.get("needs_user"),
            **({"credential": credential} if credential else {})}


# ── Terminal sign-in (docs/api-reference.md#terminal-sign-in, #717) ──
# browser_ask_user(sign_in) on a tab that shows sign-in fields also issues a short code. The user runs
# `kitsune login <code>` in a terminal on this machine, confirms the site there, and types the ID,
# password or verification code; POST /api/credentials sends them to the extension, which fills and
# submits the form. The values go from that request to the page and nowhere else: not into a result an
# agent reads, the request's record, the audit log or the bridge log. The code is no secret: it names
# the request, and the bearer token authorizes the fill as it does every request.
CREDENTIAL_TTL = 300
# One code covers the steps of one sign-in (ID, then password, then a verification code) and a retry or two.
CREDENTIAL_MAX_FILLS = 6
CREDENTIAL_MAX_REQUESTS = 50
# How long a submitted page may take to show the sign-in's next field: a single-page sign-in shows a
# spinner while it asks its server. A finished sign-in shows none, so its last step waits this long.
CREDENTIAL_NEXT_SECONDS = 5
CREDENTIAL_NEXT_POLL_SECONDS = 0.3
CREDENTIAL_FIELDS = ("username", "password", "otp")
CREDENTIAL_VALUE_CHARS = 1000
_CREDENTIAL_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"  # read aloud or typed on a phone: no 0/o or 1/l/i
# code -> {"tabId", "origin", "owner", "client", "userTab", "expires", "status", "fills", "typing",
# "submitted"}; status is pending, done or declined, and typing whether a fill is under way or the
# command asks for the sign-in's next page. Never a value the user typed.
_credential_requests = {}


async def _offer_credentials(tab_id):
    """state.credential of a sign-in the user can type in a terminal: {code, origin, expiresInSeconds}.
    None when the tab shows no field to fill, or its extension is too old to. Asked again for the same
    tab and site, the client gets the same code, for longer."""
    page = await send_to_extension("credentialFields", {"tabId": tab_id}, timeout=10)
    if not isinstance(page, dict) or page.get("error") or not page.get("fields"):
        return None
    origin = page.get("origin")
    if not isinstance(origin, str) or not origin.startswith(("http://", "https://")):
        return None
    now_s = time.monotonic()
    for code in [code for code, entry in _credential_requests.items() if entry["expires"] < now_s]:
        del _credential_requests[code]
    owner = _owner_id.get()
    code = next((code for code, entry in _credential_requests.items() if entry["status"] == "pending"
                 and (entry["tabId"], entry["origin"], entry["owner"]) == (tab_id, origin, owner)), None)
    if code is None:
        # The agent's own write is refused on a tab that is the user's: the terminal says whose it is.
        writable = await send_to_extension("checkTabWrite", {"tabId": tab_id, "writeAction": "fill"}, timeout=10)
        identity = _handoff_identity.get()
        while len(_credential_requests) >= CREDENTIAL_MAX_REQUESTS:
            del _credential_requests[next(iter(_credential_requests))]
        letters = "".join(secrets.choice(_CREDENTIAL_ALPHABET) for _ in range(8))
        code = f"{letters[:4]}-{letters[4:]}"
        _credential_requests[code] = {
            # The client's name where it opened a handoff session, else its owner id, such as claude-4821.
            "tabId": tab_id, "origin": origin, "owner": owner,
            "client": identity["clientName"] if identity else owner,
            "userTab": not (isinstance(writable, dict) and writable.get("ok") is True),
            "status": "pending", "fills": 0, "typing": False, "submitted": False}
    _credential_requests[code]["expires"] = now_s + CREDENTIAL_TTL
    await _publish_sign_ins()
    return {"code": code, "origin": origin, "expiresInSeconds": CREDENTIAL_TTL}


async def _publish_sign_ins():
    """Send the pending requests to an extension whose toolbar popup lists them: the code, the site, the
    tab, the client and when the code expires (ms since the epoch). The popup can decline one."""
    socket = extension_ws
    if socket is None or not extension_info.get("signIns"):
        return
    now_s, wall = time.monotonic(), time.time()
    requests = [{"code": code, "origin": entry["origin"], "tabId": entry["tabId"], "client": entry["client"],
                 "expires": int((wall + entry["expires"] - now_s) * 1000)}
                for code, entry in _credential_requests.items() if _credential_usable(entry)]
    try:
        async with _get_ws_send_lock():
            if socket is extension_ws:
                await socket.send(json.dumps({"type": "signIns", "requests": requests}))
    except websockets.exceptions.ConnectionClosed:
        pass


def _credential_usable(entry):
    """Whether a request can still be described, filled or declined."""
    return (entry is not None and entry["status"] == "pending" and entry["expires"] >= time.monotonic()
            and entry["fills"] < CREDENTIAL_MAX_FILLS)


async def _decline_credentials(entry):
    """The user will not sign in: in the terminal, or in the toolbar popup."""
    entry["status"] = "declined"
    _audit("fillCredentials", {"tabId": entry["tabId"], "origin": entry["origin"]}, False, "declined", 0)
    await _publish_sign_ins()


def _credential_code(code):
    """A code as issued, however the user typed it: any case, with or without the dash."""
    letters = _re.sub(r"[^a-z0-9]", "", code.lower()) if isinstance(code, str) else ""
    return f"{letters[:4]}-{letters[4:]}"


def _credential_status(code):
    """{status, submitted} of the request an issued code names, for the MCP server that asked; else None.
    status is pending, done or declined, or started: pending while a fill is under way or the user types
    the sign-in's next page, when a page without a sign-in field in between does not mean it is done."""
    entry = _credential_requests.get(_credential_code(code))
    if entry is None:
        return None
    started = entry["status"] == "pending" and entry["typing"] and entry["expires"] >= time.monotonic()
    return {"status": "started" if started else entry["status"], "submitted": entry["submitted"]}


def _credential_error(message, code, hint, **state):
    return _action_error(message, code, retryable=False, hint=hint, **state)


async def _credential_page(entry):
    """{origin, title, fields, needs_user} of the request's tab now, or the error: also when the tab
    shows another site than the one the request was made on."""
    page = await send_to_extension("credentialFields", {"tabId": entry["tabId"]}, timeout=10)
    if not isinstance(page, dict) or page.get("error"):
        return page if isinstance(page, dict) else {"error": "invalid extension reply"}
    if page.get("origin") != entry["origin"]:
        return _credential_error(
            "The tab shows another site than the one this sign-in was requested on; nothing was filled",
            "credential_origin_changed", "Ask the agent for a new sign-in on the page the tab shows now.",
            origin=page.get("origin"), expected=entry["origin"])
    return page


async def _credentials(body):
    """POST /api/credentials, for `kitsune login`: op describe says what a code would sign in to, fill
    sends values ({username, password, otp}) to the page and submits, decline answers that the user
    will not. An unknown, expired, answered or used-up code gets one error, whichever it is."""
    op = body.get("op")
    if op not in ("describe", "fill", "decline"):
        return {"error": "op must be describe, fill or decline", "code": "invalid_argument", "retryable": False}
    entry = _credential_requests.get(_credential_code(body.get("code")))
    if not _credential_usable(entry):
        return _credential_error("This sign-in code is not valid: it is unknown, expired or already used",
                                 "credential_code_invalid", "Ask the agent for a new sign-in code.")
    request = {"tabId": entry["tabId"], "origin": entry["origin"]}
    if op == "decline":
        await _decline_credentials(entry)
        return {"ok": True}
    if op == "describe":
        page = await _credential_page(entry)
        if page.get("error"):
            return page
        return {"ok": True, **request, "title": page.get("title") or "", "fields": page["fields"],
                "userTab": entry["userTab"], "client": entry["client"],
                "expiresInSeconds": int(entry["expires"] - time.monotonic())}
    values = body.get("values")
    if (not isinstance(values, dict) or not values or set(values) - set(CREDENTIAL_FIELDS)
            or any(not isinstance(value, str) or not 0 < len(value) <= CREDENTIAL_VALUE_CHARS
                   for value in values.values())):
        return {"error": f"values must give text for at least one of {', '.join(CREDENTIAL_FIELDS)}",
                "code": "invalid_argument", "retryable": False}
    if refused := _check_policy("fillCredentials", request):
        return refused
    t0 = time.time()
    # The user's confirmation in the terminal is their consent to this one fill and submit, also on a
    # tab of their own: the agent's other writes there stay refused.
    writable = _user_tabs_writable.set(True)
    entry["typing"], result = True, {}
    try:
        result = await _fill_credentials(entry, values, body.get("focus") is not False)
    finally:
        _user_tabs_writable.reset(writable)
        entry["typing"] = "next" in result
    _invalidate_cache_for_action("fillCredentials")
    await _publish_sign_ins()
    _audit("fillCredentials", {**request, "fields": sorted(values), **({"trusted": result["trusted"]}
                                                                      if result.get("trusted") else {})},
           not result.get("error"), result.get("error"), (time.time() - t0) * 1000)
    return result


async def _fill_credentials(entry, values, focus=True):
    """One step of a terminal sign-in: fill, submit, and what the page asks for next. focus false leaves
    bringing the browser to the front for the OS keyboard to the caller, as trusted_type's does.

    {ok, submitted}, with trusted (the fields the OS keyboard typed, where the page ignored a synthetic
    value), next (the fields the same site shows now, for the same code), moved (the other site the
    tab went to) and human_check. Without next the request is done. An error leaves it pending."""
    command = {"tabId": entry["tabId"], "origin": entry["origin"], "values": values, "submit": True}
    entry["fills"] += 1
    filled = await send_to_extension("fillCredentials", command, timeout=30)
    if not isinstance(filled, dict) or filled.get("error"):
        return filled if isinstance(filled, dict) else {"error": "invalid extension reply"}
    trusted = [item["field"] for item in filled.get("rejected") or []]
    for item in filled.get("rejected") or []:
        if "target" not in item:  # a code's boxes: the keyboard's focus would have to follow the page's
            return _credential_error(
                f"The page ignored the {item['field']} Kitsune filled into its boxes; nothing was submitted",
                "credential_not_filled", "Sign in on the page yourself.", field=item["field"], reason="code_boxes")
        typed = await trusted_type({"tabId": entry["tabId"], "selector": item["target"], "clear": True,
                                    "text": values[item["field"]], **({} if focus else {"focus": False})})
        if typed.get("error"):
            return _credential_error(
                f"The page ignored the {item['field']} Kitsune filled, and typing it with the OS keyboard failed: "
                f"{typed['error']}", "credential_not_filled", "Sign in on the page yourself.",
                field=item["field"], **({"reason": typed["code"]} if typed.get("code") else {}))
    if trusted:
        filled = await send_to_extension("fillCredentials", {**command, "write": False}, timeout=30)
        if not isinstance(filled, dict) or filled.get("error"):
            return filled if isinstance(filled, dict) else {"error": "invalid extension reply"}
        if filled.get("rejected"):
            return _credential_error("The page did not keep what the OS keyboard typed; nothing was submitted",
                                     "credential_not_filled", "Sign in on the page yourself.")
    result = {"ok": True, "submitted": filled.get("submitted") is True, **({"trusted": trusted} if trusted else {})}
    deadline = time.monotonic() + (CREDENTIAL_NEXT_SECONDS if result["submitted"] else 0)
    while True:
        page = await send_to_extension("credentialFields", {"tabId": entry["tabId"]}, timeout=15)
        read = isinstance(page, dict) and not page.get("error")
        # A field or a CAPTCHA is what comes next; another site means this one's sign-in is over.
        if (read and (page.get("fields") or page.get("needs_user") or page.get("origin") != entry["origin"])
                or time.monotonic() >= deadline):
            break
        await asyncio.sleep(CREDENTIAL_NEXT_POLL_SECONDS)
    if isinstance(page, dict) and not page.get("error"):
        if (page.get("needs_user") or {}).get("reason") == "human_check":
            result["human_check"] = True
        elif page.get("origin") != entry["origin"]:
            if page.get("fields"):
                result["moved"] = page.get("origin")
        elif page.get("fields") and result["submitted"] and entry["fills"] < CREDENTIAL_MAX_FILLS:
            result["next"] = page["fields"]
    if "next" in result:
        # The next page may ask for a code that is still on its way to the user's phone.
        entry["expires"] = time.monotonic() + CREDENTIAL_TTL
    elif entry["status"] == "pending":  # not declined in the toolbar popup meanwhile
        entry.update(status="done", submitted=result["submitted"])
    return result


# ── Ask-before-act (docs/api-reference.md#ask-before-act) ──
# Held actions do not run: they return needs_user (detail confirmation_required) with a token bound
# to the exact action, parameters and tab. Without MCP elicitation the token goes back to the agent,
# so it enforces an explicit second step, not proof that a human approved (#374).
ASK_BEFORE_ACT_ENV = "KITSUNE_ASK_BEFORE_ACT"
# A locked start leaves this file behind, so a later bridge started from an environment
# without KITSUNE_ASK_BEFORE_ACT=1 (stop, idle shutdown, outdated-bridge replacement) is
# locked too. Only deleting the file unlocks.
ASK_LOCK_FILE = os.path.join(DATA_DIR, "ask-before-act-locked")
CONFIRM_TOKEN_TTL = 120
_UNKNOWN_OUTCOME_TTL = 600
_ASK_JS_ACTIONS = {"executeJS", "waitForResult", "syncBarrier", "if", "while"}
_ASK_COOKIE_ACTIONS = {"cookies", "saveSession", "loadSession"}
# Held on every page and for every op, reads included: page storage often holds session
# tokens, the clipboard reaches outside the browser, and downloads write to disk or list
# local paths.
_ASK_DATA_ACTIONS = {
    "storageOp": ("storage", "reads or writes page storage (localStorage/sessionStorage)"),
    "clipboard": ("clipboard", "reads or writes the system clipboard"),
    "downloads": ("downloads", "starts, lists or cancels browser downloads"),
}
_ASK_NAVIGATION_ACTIONS = {"navigate", "newTab", "createWindow"}
_ASK_CLICK_ACTIONS = {"click", "doubleClick", "trustedClick", "clickAndWaitNavigation"}
# Clicks whose selector may match several equivalent elements and act on one (#573): the
# inspection resolves the selector the same way, so the checks apply to the element clicked.
_EQUIVALENT_MATCH_CLICKS = {"click", "clickAndWaitNavigation"}
# Page actions held on payment-like pages; they target one tab, which the token is bound to.
_ASK_PAGE_ACTIONS = _ASK_CLICK_ACTIONS | {
    "keypress", "type", "setEditableContent", "fill", "formFill", "selectOption", "checkBox",
    "drag", "submitForm", "uploadFile", "handleDialog", "storageOp", "executeJS", "waitForResult",
    "trustedType", "trustedPressKey", "trustedDrag",
}
_ASK_TAB_ACTIONS = _ASK_PAGE_ACTIONS | {"navigate"}
_confirm_tokens = {}     # token -> {"binding", "expires", "used"}
_unknown_outcomes = {}   # outcome key -> expiry, for writes that ended retryable: false


def _ask_url_match(url):
    if url:
        for pat in _policy.get("askUrls", []):
            if _url_matches(pat, url, _re.I):
                return pat
    return None


def _outcome_key(action, params):
    payload = {"action": action, "params": {k: v for k, v in (params or {}).items() if k != "confirmToken"}}
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str).encode()).hexdigest()


def _confirmation_binding(action, params, tab_id):
    return _outcome_key(action, {**(params or {}), "__tab": tab_id})


def _remember_outcome(action, params, result):
    """Under ask mode, remember writes whose outcome is unknown so repeating them is held."""
    if (not _ask_enabled() or not isinstance(result, dict) or result.get("retryable") is not False
            or result.get("code") in _PERSISTENT_FAILURE_CODES):
        return
    now_s = time.monotonic()
    for key in [k for k, exp in _unknown_outcomes.items() if exp < now_s]:
        del _unknown_outcomes[key]
    _unknown_outcomes[_outcome_key(action, params)] = now_s + _UNKNOWN_OUTCOME_TTL
    while len(_unknown_outcomes) > 200:
        del _unknown_outcomes[next(iter(_unknown_outcomes))]


def _issue_confirm_token(binding):
    now_s = time.monotonic()
    for token in [t for t, entry in _confirm_tokens.items() if entry["expires"] < now_s]:
        del _confirm_tokens[token]
    while len(_confirm_tokens) >= 100:
        del _confirm_tokens[next(iter(_confirm_tokens))]
    token = secrets.token_urlsafe(24)
    approval = _request_approval.get()
    _confirm_tokens[token] = {"binding": binding, "expires": now_s + CONFIRM_TOKEN_TTL, "used": False,
                              "approver": approval["approver"] if approval is not None else None}
    return token


def _approved_by(entry):
    """How the user approved a token's call (#376): "elicitation" when this request claims it
    (APPROVAL_HEADER) and comes from the client the token was issued to (APPROVER_HEADER), else "token"."""
    approval = _request_approval.get()
    issued_to = entry.get("approver")
    if (approval is not None and approval["claim"] and approval["approver"] and issued_to
            and hmac.compare_digest(approval["approver"], issued_to)):
        return "elicitation"
    return "token"


def _note_approval(via):
    """Record how this request was approved ("elicitation" or "token"), for its audit entries."""
    approval = _request_approval.get()
    if approval is not None:
        approval["via"] = via


def _spend_confirm_token(token, binding):
    """Burn a presented token; return None if it confirms binding, else why it was rejected."""
    entry = _confirm_tokens.get(token) if isinstance(token, str) else None
    if entry is None:
        return "unknown"
    if entry["used"]:
        return "used"
    entry["used"] = True
    if entry["expires"] < time.monotonic():
        return "expired"
    if entry["binding"] != binding:
        return "mismatch"
    return None


async def _describe_target(action, params, inspect):
    target = {key: params[key] for key in ("tabId", "selector", "ref", "key", "first") if params.get(key) is not None}
    coords = params.get("coords") or ({"x": params["x"], "y": params["y"]} if "x" in params and "y" in params else None)
    if coords and not target.get("selector") and not target.get("ref"):
        target["coords"] = coords
    if action in _EQUIVALENT_MATCH_CLICKS and target.get("selector"):
        target["equivalent"] = True
    return await send_to_extension("describeTarget", {**target, "inspect": inspect}, timeout=10)


def _click_verb(action, params):
    """How a held click reads, naming a trusted click's variant: "clicks", "Shift+right-clicks"."""
    options = _trusted_click_options(params) if action == "trustedClick" else None
    if not isinstance(options, tuple):
        return "clicks"
    button, click_count, modifiers, hold = options
    verb = "double-clicks" if click_count == 2 else "clicks"
    verb = "+".join([*modifiers, verb if button == "left" else f"{button}-{verb}"])
    return f"{verb} and holds" if hold else verb


async def _held_reason(action, params):
    """Return a hold tuple, an ambiguity error, or None when ask mode permits the action."""
    reason = description = None
    url = params.get("url") if action in _ASK_NAVIGATION_ACTIONS else None
    if action in _ASK_JS_ACTIONS:
        reason, description = "javascript", "runs agent-supplied JavaScript in the page"
    elif action in _ASK_COOKIE_ACTIONS:
        reason, description = "cookies", "reads or writes browser cookies"
    elif action in _ASK_DATA_ACTIONS:
        reason, description = _ASK_DATA_ACTIONS[action]
    elif action == "submitForm":
        reason, description = "submit", "submits a form"
    elif action == "trustedType" and params.get("submit"):
        reason, description = "submit", "types with the OS keyboard and presses Enter"
    elif action == "trustedPressKey" and _trusted_chord_name(params.get("keys")) in TRUSTED_KEY_OUTSIDE_PAGE:
        reason, description = ("outside_page_keys", f"presses {_trusted_chord_name(params.get('keys'))} with the "
                               "OS keyboard, a browser command that acts outside the page (save, open, print)")
    elif pattern := _ask_url_match(url):
        reason, description = "payment_url", f"opens a payment-like URL ({pattern}): {url}"
    elif _policy.get("askNavigation") and action in _ASK_NAVIGATION_ACTIONS and url:
        # The fork's whole-navigation hold: same shape as a payment hold, so the person sees the
        # tab and the URL they are approving.
        verb = "opens" if action == "newTab" else "navigates to"
        reason, description = "navigation", f"{verb} {url}"
    elif _outcome_key(action, params) in _unknown_outcomes:
        reason, description = "unknown_outcome", "repeats a write whose previous outcome is unknown"

    tab_id = url_now = None
    if action in _ASK_TAB_ACTIONS:
        submit_key = action == "keypress" and params.get("key") in {"Enter", "Return"}
        screen = action == "trustedClick" and (params.get("coordinateSpace") or params.get("space")) == "screen"
        # A check clicks an element with role checkbox, switch or radio (#574), so its target is
        # inspected like a click's.
        inspect = (action in _ASK_CLICK_ACTIONS or submit_key or action == "checkBox") and not screen
        described = await _describe_target(action, params, inspect)
        if isinstance(described, dict) and described.get("code") == "ambiguous_target":
            return described
        if not isinstance(described, dict) or described.get("error"):
            # Fail closed: an action that cannot be inspected is held.
            error = described.get("error") if isinstance(described, dict) else described
            return (reason or "uninspectable_target",
                    description or f"acts on a target that could not be inspected ({error})",
                    _coerce_tab_id(params.get("tabId")), None)
        tab_id, url_now = described.get("tabId"), described.get("url")
        target = described.get("target") or {}
        # A target inside a cross-origin frame (#343) is another site's page: an embedded
        # payment form, sign-in widget or chat.
        frame = described.get("frame")
        if reason is None and isinstance(frame, dict):
            frame_url = frame.get("url") if isinstance(frame.get("url"), str) else ""
            if pattern := _ask_url_match(frame_url):
                reason, description = "payment_frame", f"acts inside a payment-like frame ({pattern}): {frame_url}"
            else:
                reason, description = ("cross_origin_frame",
                                       f"acts inside a frame from another site ({frame_url or 'origin unknown'})")
        if reason is None:
            verb = "presses Enter on" if submit_key else _click_verb(action, params)
            if action in _ASK_PAGE_ACTIONS and (pattern := _ask_url_match(url_now)):
                reason, description = "payment_page", f"acts on a payment-like page ({pattern})"
            elif screen:
                reason, description = "uninspectable_target", f"{verb} screen coordinates that cannot be inspected"
            elif target.get("submits"):
                what = "presses Enter in a form field" if submit_key else f"{verb} a submit control"
                label = target.get("text") or target.get("tag") or ""
                reason, description = "submit_control", f"{what} ({label})" if label else what
            elif target.get("submitLabel"):
                reason, description = "submit_label", f"{verb} a button labeled like a submit or payment ({target.get('text')})"
            elif target.get("consequentialLabel"):
                reason, description = ("consequential_label", f"{verb} a button or link labeled like a send, "
                                       f"transfer, delete or account change ({target.get('text')})")
    if reason is None:
        return None
    return reason, description, tab_id, url_now or url


async def _tab_write_refusal(action, params):
    """Check permissions without acting, before any approval or trusted-input preparation."""
    if action == "syncBarrier":
        for tab_id in params.get("tabIds", []):
            refusal = await _tab_write_refusal("executeJS", {"tabId": tab_id})
            if refusal:
                return refusal
        return None
    if action in {"if", "while"}:
        action = "executeJS"
    tab_actions = (WRITE_ACTIONS - {"newTab", "createWindow", "duplicateTab", "cookies", "clipboard",
                                    "downloads", "clearBrowsingData", "intercept", "reloadExtension", "loadSession"})
    native = action in {"trustedClick", "trustedDrag", "trustedType", "trustedPressKey",
                        "screenPoint", "agentInput", "focusState"}
    if (_user_tabs_writable.get() and not native) or action not in tab_actions | {
            "screenPoint", "agentInput", "focusState",
            "find", "waitForResult", "focusElement", "blurElement", "focusWindow", "elementScreenshot", "fullPageScreenshot"}:
        return None
    # Non-finite coordinates cannot even be represented on the extension's JSON transport.
    if action == "trustedClick" and (invalid := _trusted_click_coordinates(params)):
        return invalid
    result = await send_to_extension("checkTabWrite", {**params, "writeAction": action})
    if isinstance(result, dict) and result.get("error"):
        return result
    if action == "trustedPressKey":
        return _trusted_key_refusal(params)
    if action == "trustedType":
        return _trusted_type_refusal(params)
    return (_unbound_screen_click(params) or _trusted_click_coordinates(params)) if action == "trustedClick" else None


async def _ask_before_act(action, params, *, direct):
    """Return an ambiguity or confirmation_required error before dispatch, else None.

    Removes confirmToken from params. Tokens are only honored on direct calls, so batch,
    retry, parallel, broadcast and workflows never confirm an action.
    """
    token = params.pop("confirmToken", None) if isinstance(params, dict) else None
    asking = _ask_enabled()
    if not asking and action not in _PREPARED_TAB_WRITES:
        return None
    refusal = await _tab_write_refusal(action, params)
    if refusal:
        return refusal
    if not asking:
        return None
    held = await _held_reason(action, params)
    if held is None:
        return None
    if isinstance(held, dict):
        return held
    reason, description, tab_id, url = held
    # A user_tab approval (_take_user_tab_approval) is not part of the call the user approves here,
    # so a token issued before it still confirms the call after it.
    binding = _confirmation_binding(action, {k: v for k, v in params.items() if k != "userTabApproved"}, tab_id)
    rejected = None
    if token is not None:
        rejected = _spend_confirm_token(token, binding)
        if rejected is None and not direct:
            rejected = "not_direct"
        if rejected is None:
            _note_approval(_approved_by(_confirm_tokens[token]))
            _unknown_outcomes.pop(_outcome_key(action, params), None)
            _audit(action, {**params, "confirmation": "accepted", "reason": reason}, True, None, 0)
            if action in _TAB_NAVIGATIONS and tab_id is not None:
                # Pinned to the approved tab, so the approval cannot reach whatever tab is active at dispatch.
                params["tabId"] = tab_id
            return None
    _hold_call()  # before the audit entry, which records it
    _audit(action, {**params, "confirmation": "required", "reason": reason}, False, "confirmation_required", 0)
    issued = _issue_confirm_token(binding)
    state = {"confirmToken": issued, "expiresInSeconds": CONFIRM_TOKEN_TTL, "approval": "token",
             "action": action, "reason": reason, "description": description,
             "tabId": tab_id, "url": url, "params": {k: v for k, v in params.items() if k != "userTabApproved"}}
    if rejected:
        state["tokenRejected"] = rejected
    return _needs_approval(_action_error(
        f"Confirmation required: {description}", "confirmation_required", retryable=False,
        hint=("Nothing ran. Ask the user to approve this exact action (state.message), then repeat the identical "
              f"call with confirmToken (MCP: confirm_token) within {CONFIRM_TOKEN_TTL}s. The token works once, "
              "only for this action, parameters and tab, and only on a direct tool call (never inside "
              "batch, retry, parallel, broadcast or workflows)."),
        **state,
    ), f"Allow the agent's {action}? It {description}.")


# ── User tabs (docs/api-reference.md#agent-owned-tabs) ──
# A v0.7.1 extension closes only tabs (closeTab) and windows (closeWindow) the agent opened; the
# current one admits closes by tab permissions instead. The old extension's user_tab refusal of a
# direct close carries a confirm token, issued and spent like ask-before-act's; the identical
# direct call with it sends userTabApproved, which callers can never set themselves.
def _user_tab_binding(action, params):
    return _confirmation_binding(
        action, {k: v for k, v in params.items() if k not in ("confirmToken", "userTabApproved")}, "user_tab")


def _take_user_tab_approval(action, params):
    """Spend a user_tab confirm token for this exact close; return why it was rejected, if it was.

    A token issued for anything else stays in params for ask-before-act.
    """
    token = params.get("confirmToken")
    entry = _confirm_tokens.get(token) if isinstance(token, str) else None
    binding = _user_tab_binding(action, params)
    if entry is None or entry["binding"] != binding:
        return None
    del params["confirmToken"]
    rejected = _spend_confirm_token(token, binding)
    if rejected is None:
        params["userTabApproved"] = True
        _note_approval(_approved_by(entry))
        _audit(action, {**params, "confirmation": "accepted", "reason": "user_tab"}, True, None, 0)
    return rejected


def _offer_user_tab_approval(action, params, result, rejected=None):
    """Add a confirm token to a user_tab refusal of a direct close."""
    if _approval_detail(result) != "user_tab":
        return result
    state = result.setdefault("state", {})
    state.update(confirmToken=_issue_confirm_token(_user_tab_binding(action, params)),
                 expiresInSeconds=CONFIRM_TOKEN_TTL, approval="token")
    if rejected:
        state["tokenRejected"] = rejected
    result["hint"] = ("Nothing was closed: the agent did not open this tab. Leave it open, or ask the user to "
                      "approve closing it, then repeat the identical call with confirmToken (MCP: confirm_token) "
                      f"within {CONFIRM_TOKEN_TTL}s. The token works once and only for this close.")
    return result


def _ask_locked_on_start(flag):
    """Return whether this bridge starts with ask mode locked on; persist a newly requested lock."""
    requested = flag or os.environ.get(ASK_BEFORE_ACT_ENV, "").lower() in {"1", "true", "yes", "on"}
    # lexists: a dangling symlink in place of the file still locks.
    if os.path.lexists(ASK_LOCK_FILE):
        return True
    if requested:
        try:
            fd = os.open(ASK_LOCK_FILE, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(f"Kitsune ask-before-act is locked on for every bridge using this directory "
                        f"(since {datetime.now().isoformat(timespec='seconds')}).\n"
                        f"To unlock: remove {ASK_BEFORE_ACT_ENV}=1 from every MCP server config, "
                        "delete this file, then run `kitsune-bridge stop`.\n")
        except OSError as exc:
            print(f"[{now()}] Warning: ask-before-act is locked for this bridge only; "
                  f"could not write {ASK_LOCK_FILE}: {exc}")
    return requested


def _invalid_ask_policy(body):
    """Return why set-policy's ask/askUrls are invalid, else None; nothing is coerced."""
    if "ask" in body and not isinstance(body["ask"], bool):
        return "ask must be true or false"
    if "askNavigation" in body and not isinstance(body["askNavigation"], bool):
        return "askNavigation must be true or false"
    if "askUrls" in body:
        urls = body["askUrls"]
        if not isinstance(urls, list):
            return "askUrls must be a list of regular expressions"
        for pat in urls:
            if not isinstance(pat, str) or not pat:
                return f"askUrls entries must be non-empty strings: {pat!r}"
            try:
                _re.compile(pat)
            except _re.error as exc:
                return f"askUrls entry {pat!r} is not a valid regular expression: {exc}"
    return None


def _is_held(result):
    return _approval_detail(result) == "confirmation_required"


def _invalidate_cache_for_action(action):
    """Clear the short-lived read cache after browser/page mutations."""
    if action in WRITE_ACTIONS or action in ("elementScreenshot", "fullPageScreenshot"):
        _cache.clear()


# ── Orchestration: broadcast and syncBarrier ──

async def _broadcast_async(tab_ids, command, timeout=30):
    """Send the same command (minus tabId) to each tab in parallel."""
    if not tab_ids:
        return {"error": "broadcast requires at least one tabId"}
    action = command.get("action")
    if not action:
        return {"error": "broadcast command needs an action"}
    base_params = {k: v for k, v in command.items() if k != "action"}
    call = _audit_call()

    async def one(tid):
        # Route through the same logic batch uses so behavior is identical.
        cmd = {**base_params, "action": action, "tabId": tid}
        try:
            res = await asyncio.wait_for(_run_step(cmd, call, action="broadcast", tabId=tid), timeout=timeout)
            return tid, res
        except asyncio.TimeoutError:
            return tid, {"error": f"timed out after {timeout}s"}

    results = await asyncio.gather(*[one(t) for t in tab_ids])
    return {"results": {str(t): r for t, r in results}}


async def _sync_barrier_async(tab_ids, predicate, timeout=30000, poll_interval=300):
    """Wait until a JS predicate returns truthy on every listed tab.
    Returns per-tab status and overall ok flag."""
    if not tab_ids:
        return {"error": "syncBarrier requires at least one tabId"}
    deadline = time.monotonic() + (timeout / 1000)
    last = {}
    while time.monotonic() < deadline:
        all_pass = True
        for tid in tab_ids:
            r = await send_to_extension("executeJS", {"tabId": tid, "code": predicate}, timeout=10)
            # Permissions cannot change by polling.
            if isinstance(r, dict) and (r.get("devBuildRequired") or r.get("code") == "user_tab_read_only"):
                return {"ok": False, **r}
            last[tid] = r
            val = (r or {}).get("result")
            if val in (None, "", "0", "false", "null", "undefined"):
                all_pass = False
        if all_pass:
            return {"ok": True, "results": last}
        await asyncio.sleep(poll_interval / 1000)
    return {"ok": False, "results": last, "error": "syncBarrier timed out"}


# ── Tab pool ──

async def _ensure_tab_pool(target_size, url):
    """Grow/shrink only this owner's pool. A refusal never forgets a still-open tab."""
    pool = _owner_pool()
    while len(pool["available"]) + len(pool["in_use"]) < target_size:
        r = await send_to_extension("newTab", {"url": url})
        tid = r.get("tabId") if isinstance(r, dict) else None
        if not tid:
            return {"error": "failed to create pool tab: " + str(r)}
        pool["available"].append(tid)
    while len(pool["available"]) + len(pool["in_use"]) > target_size and pool["available"]:
        tid = pool["available"][-1]
        result = await send_to_extension("closeTab", {"tabId": tid})
        if isinstance(result, dict) and result.get("error"):
            return result
        pool["available"].pop()
    pool["size"] = target_size
    pool["url"] = url
    return _pool_status()


def _pool_status():
    pool = _owner_pool()
    return {"size": pool["size"], "available": list(pool["available"]),
            "in_use": list(pool["in_use"]), "url": pool["url"]}


async def _pool_operation(op, body):
    lock = _tab_pool_locks.setdefault(_owner_id.get(), asyncio.Lock())
    async with lock:
        pool = _owner_pool()
        if op == "resize":
            return await _ensure_tab_pool(int(body.get("size", 0)), body.get("url", "about:blank"))
        if op == "acquire":
            if not pool["available"]:
                if pool["size"] == 0:
                    return {"error": "Tab pool not initialized; call /api/tab-pool first"}
                grow = await _ensure_tab_pool(pool["size"] + 1, pool["url"])
                if "error" in grow:
                    return grow
            tab_id = pool["available"].pop(0)
            pool["in_use"].add(tab_id)
            return {"ok": True, "tabId": tab_id, **_pool_status()}
        tab_id = body.get("tabId")
        if tab_id not in pool["in_use"] and tab_id not in pool["available"]:
            return {"error": "tabId is not in this client's pool"}
        pool["in_use"].discard(tab_id)
        if tab_id not in pool["available"]:
            pool["available"].append(tab_id)
        return {"ok": True, **_pool_status()}


# ── Session save/load (cookies + localStorage) ──

def _session_path(name):
    safe = _re.sub(r"[^\w\-]", "_", name or "")
    return os.path.join(_sessions_dir, safe + ".json")


def _session_failure(url, step, result):
    """One failed extension command of a session save/load, with its error details."""
    if not isinstance(result, dict):
        result = {"error": f"unexpected result: {result!r}"}
    failure = {"url": url, "step": step, "error": result.get("error") or "no result"}
    failure.update({key: result[key] for key in ("code", "state") if key in result})
    return failure


def _session_cookie_url(cookie):
    return ("https://" if cookie.get("secure") else "http://") + str(cookie.get("domain", "")).lstrip(".") + str(cookie.get("path", "/"))


def _session_policy_error(action, urls):
    """Apply the URL allow/deny policy to every URL a session save or load reads or writes."""
    for url in urls:
        policy_err = _check_policy(action, {"url": url})
        if policy_err:
            return policy_err
    return None


async def _save_session_async(name, urls):
    policy_err = _session_policy_error("saveSession", urls or [])
    if policy_err:
        return policy_err
    bundle = {"name": name, "saved": int(time.time()), "cookies": [], "storage": {}}
    failures = []
    urls = urls or []
    for u in urls:
        r = await send_to_extension("cookies", {"op": "get", "url": u}, timeout=10)
        if isinstance(r, dict) and "cookies" in r:
            bundle["cookies"].extend(r["cookies"])
        else:
            failures.append(_session_failure(u, "cookies", r))
    # localStorage snapshot of each url, in a temporary tab
    for u in urls:
        t = await send_to_extension("newTab", {"url": u})
        tid = t.get("tabId") if isinstance(t, dict) else None
        if not tid:
            failures.append(_session_failure(u, "newTab", t))
            continue
        await asyncio.sleep(1)  # let the page load
        snap = await send_to_extension("storageOp", {"tabId": tid, "kind": "local", "op": "snapshot"}, timeout=10)
        if isinstance(snap, dict) and snap.get("ok"):
            bundle["storage"][u] = snap.get("items", {})
        else:
            failures.append(_session_failure(u, "storage", snap))
        await send_to_extension("closeTab", {"tabId": tid})
    # A partial bundle must not replace a saved session.
    if failures:
        return {"error": f"Session {name!r} not saved: {len(failures)} read(s) failed", "failures": failures}
    os.makedirs(_sessions_dir, mode=0o700, exist_ok=True)
    with open(_session_path(name), "w", encoding="utf-8") as f:
        json.dump(bundle, f, indent=2)
    return {"ok": True, "name": name, "path": _session_path(name), "cookies": len(bundle["cookies"]), "origins": len(bundle["storage"])}


async def _load_session_async(name):
    path = _session_path(name)
    if not os.path.isfile(path):
        return {"error": f"Session not found: {name}"}
    with open(path, "r", encoding="utf-8") as f:
        bundle = json.load(f)
    cookies, storage = bundle.get("cookies", []), bundle.get("storage") or {}
    policy_err = _session_policy_error("loadSession", [_session_cookie_url(c) for c in cookies] + list(storage))
    if policy_err:
        return policy_err
    set_count = 0
    failures = []
    for c in cookies:
        url = _session_cookie_url(c)
        try:
            r = await send_to_extension("cookies", {
                "op": "set", "url": url, "name": c.get("name"), "value": c.get("value"),
                "domain": c.get("domain"), "path": c.get("path"), "secure": c.get("secure"),
            }, timeout=10)
        except Exception as e:
            r = {"error": str(e)}
        if isinstance(r, dict) and not r.get("error"):
            set_count += 1
        else:
            failures.append(_session_failure(url, "cookies", r))
    storage_restored = 0
    for u, items in storage.items():
        t = await send_to_extension("newTab", {"url": u})
        tid = t.get("tabId") if isinstance(t, dict) else None
        if not tid:
            failures.append(_session_failure(u, "newTab", t))
            continue
        await asyncio.sleep(0.8)
        r = await send_to_extension("storageOp", {"tabId": tid, "kind": "local", "op": "restore", "value": items}, timeout=10)
        await send_to_extension("closeTab", {"tabId": tid})
        if isinstance(r, dict) and not r.get("error") and r.get("ok") is not False:
            storage_restored += 1
        else:
            failures.append(_session_failure(u, "storage", r))
    result = {"ok": True, "name": name, "cookies_set": set_count, "origins_restored": storage_restored}
    if failures:
        # Restoring is idempotent, so repeating the load after fixing the cause is safe.
        del result["ok"]
        result = {"error": f"Session {name!r} partly restored: {len(failures)} write(s) failed",
                  **result, "failures": failures}
    return result


def _list_sessions():
    if not os.path.isdir(_sessions_dir):
        return []
    out = []
    for fn in os.listdir(_sessions_dir):
        if fn.endswith(".json"):
            p = os.path.join(_sessions_dir, fn)
            try:
                with open(p, "r", encoding="utf-8") as f:
                    b = json.load(f)
                out.append({
                    "name": b.get("name", fn[:-5]),
                    "path": p,
                    "saved": b.get("saved"),
                    "cookies": len(b.get("cookies", [])),
                    "origins": len(b.get("storage", {})),
                })
            except Exception:
                pass
    return out


# ── Variable substitution in batch ──

def _substitute_vars(cmd, prior_results):
    """Replace ${$N.path.to.value} tokens anywhere in cmd with values from prior_results.

    Example: ${$0.tabId} pulls .tabId from the first prior result.
    """
    if isinstance(cmd, dict):
        return {k: _substitute_vars(v, prior_results) for k, v in cmd.items()}
    if isinstance(cmd, list):
        return [_substitute_vars(x, prior_results) for x in cmd]
    if isinstance(cmd, str):
        def repl(m):
            path = m.group(1)
            try:
                if not path.startswith("$"):
                    return m.group(0)
                # $N.foo.bar
                head, *rest = path[1:].split(".")
                idx = int(head)
                val = prior_results[idx]
                for k in rest:
                    if isinstance(val, dict):
                        val = val.get(k)
                    elif isinstance(val, list) and k.isdigit():
                        val = val[int(k)]
                    else:
                        return m.group(0)
                return val if isinstance(val, str) else json.dumps(val)
            except Exception:
                return m.group(0)
        return _re.sub(r"\$\{(\$[^}]+)\}", repl, cmd)
    return cmd


async def _keep_alive_loop(tab_id, interval):
    """Fire a cheap script eval at a tab on every interval so Zen's unloader
    keeps resetting its idle timer. Any failure is swallowed — the loop keeps
    going until cancelled, since the tab may briefly be navigating or closing
    without us needing to bail."""
    try:
        while True:
            await asyncio.sleep(interval)
            try:
                await send_to_extension("keepAlive", {"tabId": tab_id}, timeout=10)
            except Exception:
                pass
    except asyncio.CancelledError:
        pass


async def _start_keep_alive_async(tab_ids, interval):
    started = []
    for tid in tab_ids:
        existing = _keep_alive_tasks.get(tid)
        if existing and not existing.done():
            existing.cancel()
        task = asyncio.create_task(_keep_alive_loop(tid, interval))
        _keep_alive_tasks[tid] = task
        started.append(tid)
    return started


async def _stop_keep_alive_async(tab_ids):
    stopped = []
    if tab_ids is None:
        tab_ids = list(_keep_alive_tasks.keys())
    for tid in tab_ids:
        task = _keep_alive_tasks.pop(tid, None)
        if task and not task.done():
            task.cancel()
            stopped.append(tid)
    return stopped


def _active_keep_alive_tabs():
    return [tid for tid, t in _keep_alive_tasks.items() if not t.done()]


def _workflow_names():
    if not os.path.isdir(WORKFLOW_DIR):
        return []
    return [f[:-3] for f in os.listdir(WORKFLOW_DIR) if f.endswith('.md')]


def _parse_workflow_text(content, variables=None):
    """Parse a workflow .md file's text into a list of batch commands."""
    variables = variables or {}
    blocks = _re.findall(r'```json\s*\n(.*?)\n```', content, _re.DOTALL)

    commands = []
    for block in blocks:
        text = block
        for key, val in variables.items():
            # For placeholders embedded inside a JSON string that itself contains JS code.
            text = text.replace('{{jslit:' + key + '}}', json.dumps(json.dumps(val))[1:-1])
            text = text.replace('{{json:' + key + '}}', json.dumps(val))
            text = text.replace('{{' + key + '}}', str(val))
        try:
            cmd = json.loads(text)
            commands.append(cmd)
        except json.JSONDecodeError as e:
            return None, f"Invalid JSON in workflow block: {e}"

    if not commands:
        return None, "No JSON command blocks found in workflow"
    return commands, None


# ══════════════════════════════════════════════
#  WebSocket Server (Extension connects here)
# ══════════════════════════════════════════════

# websockets rejects any other Origin (or a missing one) with HTTP 403 during
# the handshake, before ws_handler runs: a web page connecting here would
# otherwise replace the real extension and receive its commands.
CHROME_EXTENSION_IDS = _env_names(CHROME_EXTENSION_IDS_ENV, ())
ALLOWED_WS_ORIGINS = [_re.compile(_re.escape(ALLOWED_WS_ORIGIN_PREFIX) + ".*"),
                      *(f"chrome-extension://{extension_id}" for extension_id in CHROME_EXTENSION_IDS)]


async def _publish_popup_usage():
    socket = extension_ws
    if socket is None or not extension_info.get("popupUsage"):
        return
    async with _get_ws_send_lock():
        if socket is extension_ws:
            await socket.send(json.dumps({"type": "usage", **_popup_usage}))


async def _record_mcp_activity():
    # Called on the bridge loop, so concurrent clients cannot lose increments.
    if extension_ws is not None:
        _popup_usage["calls"] += 1
        _popup_usage["lastActivity"] = int(time.time() * 1000)
        try:
            await _publish_popup_usage()
        except websockets.exceptions.ConnectionClosed:
            pass
    return {"ok": True}


async def ws_handler(websocket):
    global extension_ws, extension_ws_generation, extension_info, _popup_usage
    old_ws = extension_ws
    extension_ws_generation += 1
    my_generation = extension_ws_generation
    if old_ws is not None:
        _close_handoff_channels(old_ws)
    extension_ws = websocket
    extension_info = {}
    _popup_usage = {"calls": 0, "lastActivity": None}
    _tab_openers.clear()

    if old_ws is not None and old_ws is not websocket:
        _log("New extension connection replacing existing one")
        try:
            await old_ws.close(code=1012, reason="replaced by newer Kitsune connection")
        except Exception:
            pass
    _log(f"Browser extension connected (generation {my_generation})")

    try:
        async for message in websocket:
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, UnicodeDecodeError) as e:
                _log(f"Bad message from extension: {e}")
                continue
            cmd_id = data.get("id")

            # Heartbeat ping - just ignore
            if data.get("type") == "ping":
                continue
            if data.get("type") == "hello":
                if extension_ws is websocket:
                    extension_info = {"version": data.get("version"), "build": data.get("build")}
                    # Extensions before #34's build check omit sourceHash; before #118, manifestHash.
                    for key in ("sourceHash", "manifestHash"):
                        if key in data:
                            extension_info[key] = data[key]
                    _log(f"Extension {extension_info['version']} ({extension_info['build']} build)")
                    if data.get("popupUsage") is True:
                        extension_info["popupUsage"] = True
                        await _publish_popup_usage()
                    if data.get("signIns") is True:
                        extension_info["signIns"] = True
                        await _publish_sign_ins()
                continue
            if data.get("type") == "signInDecline":  # the toolbar popup's Decline on a terminal sign-in (#717)
                entry = _credential_requests.get(_credential_code(data.get("code")))
                if extension_ws is websocket and _credential_usable(entry):
                    await _decline_credentials(entry)
                continue
            if data.get("type") == "state":
                if extension_ws is websocket:
                    extension_info["browser"] = {"windows": data.get("windows"), "allSites": data.get("allSites")}
                continue
            if data.get("type") == "browser_info":
                if extension_ws is websocket:
                    extension_info["runtime"] = browser_diagnostics.browser_info(data.get("info"))
                continue
            if data.get("type") == "approvals":
                if extension_ws is websocket:
                    _set_approval_tools(data.get("tools"))
                continue

            if cmd_id and cmd_id in pending_commands:
                future = pending_commands[cmd_id]["future"]
                if not future.done():
                    future.set_result(data.get("result", {}))
            else:
                _log(f"← Extension: {json.dumps(data)[:200]}")
    except websockets.exceptions.ConnectionClosed:
        _log(f"Extension disconnected (generation {my_generation})")
    finally:
        _close_handoff_channels(websocket)
        if extension_ws is websocket:
            extension_ws = None
            extension_info = {}
        else:
            _log(f"↩ Stale extension connection closed (generation {my_generation}); active connection kept")

        # Fail only commands that were sent over this websocket. A replaced
        # connection must not wipe commands or connection state for the newer
        # websocket.
        for cmd_id, entry in list(pending_commands.items()):
            future = entry["future"]
            if entry.get("ws") is websocket:
                if not future.done():
                    future.set_result(_disconnected_error("Extension disconnected", entry.get("action")))
                pending_commands.pop(cmd_id, None)


def _log_rejected_ws_origin(connection, request, response):
    if response.status_code == 403:
        _log(f"Rejected WebSocket connection from origin {request.headers.get('Origin') or '(none)'!r}")


async def serve_extension_ws(port):
    # websockets defaults to a 1 MiB message cap - a full-page screenshot is several MB and the
    # oversized frame closed the socket ("Extension disconnected"). Allow big frames.
    options = {"origins": ALLOWED_WS_ORIGINS, "process_response": _log_rejected_ws_origin,
               "max_size": 256 * 1024 * 1024}
    if CHROME_EXTENSION_IDS:
        _log(f"Also accepting the Chrome build from extension IDs {', '.join(CHROME_EXTENSION_IDS)}")
    if os.name != "nt":
        return await ws_serve(ws_handler, "127.0.0.1", port, **options)
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        listener.bind(("127.0.0.1", port))
        listener.setblocking(False)
        return await ws_serve(ws_handler, sock=listener, **options)
    except BaseException:
        listener.close()
        raise


# Action error contract (docs/api-reference.md#action-errors): `error` keeps its text;
# code, retryable, hint and state are additive and machine-readable.
def _action_error(message, code, *, retryable, hint, **state):
    error = {"error": message, "code": code, "retryable": retryable, "hint": hint}
    if state:
        error["state"] = state
    return error


def _safe_to_repeat(action):
    """Whether repeating a command whose outcome is unknown cannot duplicate a side effect."""
    return action is not None and action not in _REPEAT_UNSAFE_ACTIONS


def _timeout_error(action, timeout):
    return _action_error(
        f"Command timed out after {timeout}s", "timeout",
        retryable=_safe_to_repeat(action),
        hint="No reply arrived in time, so the command's effect is unknown; check the page "
             "with browser_snapshot before repeating it.",
        timeoutSeconds=timeout,
    )


WAIT_TIMEOUT_HINT = ("The condition did not hold in time. Take a browser_snapshot to see what the page shows; "
                     "wait again only for something the page is still loading.")


def _coded_wait_timeout(result):
    """A wait route's result, whose timeout is coded like other failures (#574).

    A wait that ran out of time answers ok=false with the page's message and what it read. It
    gains code, retryable (a wait changes nothing) and a hint; a text wait keeps the hint that
    its text is an element's name. Other failures are returned as they are.
    """
    if (isinstance(result, dict) and result.get("ok") is False and not result.get("code")
            and str(result.get("error") or "").startswith("Timed out")):
        return {**result, "code": "timeout", "retryable": True, "hint": result.get("hint") or WAIT_TIMEOUT_HINT}
    return result


def _connection_diagnosis():
    """browser_status diagnosis from bridge state (docs/api-reference.md#connection-diagnosis)."""
    if extension_ws is None:
        # An extension that connected once knows the port; one that never did may use another.
        extension_port = None if extension_ws_generation else _extension_source_ws_port()
        if WS_PORT != (extension_port or EXTENSION_WS_PORT) and not extension_ws_generation:
            uses = (f"the extension in {EXTENSION_SOURCE_DIR} connects to {extension_port} (WS_URL in "
                    "background/background.js)" if extension_port else
                    f"the extension connects to {EXTENSION_WS_PORT} unless WS_URL in "
                    "extension/background/background.js was changed to match")
            return {"code": "port_conflict",
                    "hint": f"The bridge waits for the extension on port {WS_PORT} (KITSUNE_WS_PORT), but {uses}. "
                            "Set KITSUNE_WS_PORT to the extension's port, or change WS_URL and reload the "
                            "developer build.",
                    "state": {"port": WS_PORT, "reason": "extension_ws_port",
                              "extensionPort": extension_port or EXTENSION_WS_PORT}}
        return {"code": "extension_disconnected",
                "hint": "Open the browser profile where Kitsune is installed and check that Kitsune is enabled in "
                        "about:addons (load a developer build again in about:debugging after a browser restart). "
                        "The extension reconnects within 15 s of a bridge start; check browser_status again."}
    version = extension_info.get("version")
    if version != BRIDGE_VERSION:
        return {"code": "extension_version_mismatch",
                "hint": f"Install the Kitsune extension for bridge {BRIDGE_VERSION} (about:addons; reload a "
                        "developer build in about:debugging), or update the server if the extension is newer. "
                        "Then reload open tabs.",
                "state": {"extensionVersion": version, "bridgeVersion": BRIDGE_VERSION}}
    stale = _stale_developer_build()
    if stale:
        return {"code": "extension_version_mismatch",
                "hint": f"The developer build in the browser differs from {EXTENSION_SOURCE_DIR} (edited but not "
                        "reloaded): reload it in about:debugging → This Firefox → Kitsune, then reload open tabs. "
                        "Set KITSUNE_EXTENSION_DIR if the browser loads it from another directory.",
                "state": {"extensionVersion": version, "bridgeVersion": BRIDGE_VERSION,
                          "reason": "stale_developer_build", **stale}}
    browser = extension_info.get("browser") or {}
    if browser.get("windows") == 0:
        return {"code": "browser_window_unavailable", "hint": _BROWSER_WINDOW_HINT, "state": {"windows": 0}}
    if browser.get("allSites") is False:
        return {"code": "host_permission_denied",
                "hint": "Kitsune may not read or change websites: allow its site access in about:addons → "
                        "Kitsune → Permissions.",
                "state": {"reason": "not_granted"}}
    return {"code": "connected"}


def _stale_developer_build():
    """The fingerprints that differ when a connected developer build differs from EXTENSION_SOURCE_DIR.

    Scripts (sourceHash) and manifest.json (manifestHash) are compared separately. Read from disk
    at every diagnosis: the question is whether the files were edited since the browser loaded
    them. Unknown on either side (an older extension, the signed build, no unpacked extension next
    to the bridge) is never a mismatch.
    """
    if extension_info.get("build") != "dev":
        return None
    stale = {}
    for key, name, fingerprint in (("sourceHash", "SourceHash", extension_source_hash),
                                   ("manifestHash", "ManifestHash", extension_manifest_hash)):
        loaded = extension_info.get(key)
        if not isinstance(loaded, str):
            continue
        on_disk = fingerprint(EXTENSION_SOURCE_DIR)
        if on_disk is not None and on_disk != loaded:
            stale.update({f"extension{name}": loaded[:16], f"expected{name}": on_disk})
    return stale or None


# `const WS_URL = 'ws://host:port'` in background.js
_WS_URL_PORT = _re.compile(r"""\bconst\s+WS_URL\s*=\s*['"`]wss?://[^'"`/]*:(\d+)""")


def _extension_source_ws_port():
    """The port WS_URL names in EXTENSION_SOURCE_DIR's background.js; None if unreadable.

    Read at each diagnosis like _stale_developer_build. Only a developer build loaded from that
    directory is known to use it; the signed build always uses EXTENSION_WS_PORT.
    """
    try:
        source = (EXTENSION_SOURCE_DIR / "background" / "background.js").read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    match = _WS_URL_PORT.search(source)
    return int(match[1]) if match and 0 < int(match[1]) < 65536 else None


# Matches the extension's browser_window_unavailable hint.
_BROWSER_WINDOW_HINT = ("Open a normal browser window in the profile where Kitsune is installed (private windows "
                        "need Run in Private Windows in about:addons), or pass tab_id.")


def _disconnected_error(message, action, sent=True):
    if not sent and extension_ws is None:
        diagnosis = _connection_diagnosis()
        return _action_error(message, diagnosis["code"], retryable=True, hint=diagnosis["hint"],
                             connected=False, **diagnosis.get("state", {}))
    return _action_error(
        message, "extension_disconnected",
        retryable=not sent or _safe_to_repeat(action),
        hint=("The extension disconnected after the command was sent, so its effect is unknown; "
              "check the page with browser_snapshot before repeating it." if sent else
              "Check browser_status; the extension reconnects automatically while the browser runs."),
        connected=extension_ws is not None,
    )


async def send_to_extension(action, params=None, timeout=30):
    """Send command to extension and wait for response."""
    params = dict(params or {})
    if invalid := _normalize_tab_target(params) or _normalize_window_target(action, params):
        return invalid
    result = await _run_in_command_scope(
        action,
        params,
        lambda: _send_to_extension_raw(action, params=params, timeout=timeout),
    )
    _remember_outcome(action, params, result)
    _note_tab_openers(action, params, result)
    if isinstance(result, dict) and result.get("code") == "user_tab":
        # The held action, so a repeat of a tool call that sent several knows which one was held (#376).
        result = {**result, "state": {"action": action, **(result.get("state") or {})}}
        result = _needs_approval(result, _refusal_message(action, result))
    return _described_needs_user(result)


def _note_tab_openers(action, params, result):
    """Record the tabs a command opened as its client's (#325), and forget tabs that closed.

    Every extension command passes here, so a tab counts whether a direct call, a container step,
    the tab pool or a session opened it: a newTab's tabId and the tabs in opened_tabs (an action's,
    link_fallback included). A tab keeps its first owner. A closeTab and a tab list without the tab
    forget it.
    """
    if not isinstance(result, dict):
        return
    if action == "closeTab":
        if not result.get("error"):
            _tab_openers.pop(_explicit_tab_id((params or {}).get("tabId")), None)
        return
    if action == "getTabs":
        tabs = result.get("tabs")
        if isinstance(tabs, list):
            listed = {tab.get("id") for tab in tabs if isinstance(tab, dict)}
            for tab_id in [tab_id for tab_id in _tab_openers if tab_id not in listed]:
                del _tab_openers[tab_id]
        return
    owner = _owner_id.get()
    if owner is None:
        return
    opened = [result.get("tabId")] if action == "newTab" else []
    if isinstance(result.get("opened_tabs"), list):
        opened += [tab.get("tabId") for tab in result["opened_tabs"] if isinstance(tab, dict)]
    for tab_id in opened:
        if type(tab_id) is int and tab_id not in _tab_openers:
            _tab_openers[tab_id] = {"owner": owner, "opened": time.monotonic()}


def _with_own_tabs(result, own_only):
    """A getTabs result whose tabs the calling client opened carry mine: true (#325).

    own_only keeps only those, most recently opened first. Without an owner id no tab is mine, and
    neither is a tab the extension no longer counts as this client's (owned), nor a shared pool tab.
    Modern extensions decide ownership from persistent session values; older extensions use the
    bridge's opener cache conservatively. It runs in the HTTP thread, so it
    reads copies of _tab_openers and the pool.
    """
    tabs = result.get("tabs") if isinstance(result, dict) else None
    if not isinstance(tabs, list):
        return result
    owner = _owner_id.get()
    openers = dict(_tab_openers)
    pool = {tid for state in list(_tab_pools.values()) for tid in list(state["available"]) + list(state["in_use"])}

    per_client = result.get("ownershipByClient") is True
    if not per_client and owner is not None:
        # An older extension's global flag is not proof this client owns the tab.
        tabs = [{**tab, "owned": tab.get("owned") is True
                 and (openers.get(tab.get("id")) or {}).get("owner") == owner}
                if isinstance(tab, dict) else tab for tab in tabs]

    def mine(tab):
        return (owner is not None and isinstance(tab, dict) and tab.get("owned") is True
                and tab.get("id") not in pool)

    if own_only:
        tabs = sorted(filter(mine, tabs),
                      key=lambda tab: (openers.get(tab["id"]) or {}).get("opened", 0), reverse=True)
    return {**{key: value for key, value in result.items() if key != "ownershipByClient"},
            "tabs": [{**tab, "mine": True} if mine(tab) else tab for tab in tabs]}


async def _send_to_extension_raw(action, params=None, timeout=30):
    """Send a command over the active extension WebSocket without scheduling."""
    global command_counter

    if action in {"openHandoffSession", "endHandoffSession"} and not _handoff_lifecycle.get():
        return {"error": "Session lifecycle is transport-only", "code": "session_required"}
    params = dict(params or {})
    if invalid := _normalize_tab_target(params) or _normalize_window_target(action, params):
        return invalid
    # Identity is transport metadata, never a tool/container argument supplied by the caller.
    params.pop("holdViewedTab", None)
    params.pop("protectUserTabs", None)
    params.pop("viewedTabApproved", None)
    params.pop("userTabsWritable", None)
    if _user_tabs_writable.get():
        params["userTabsWritable"] = True
    params.pop("ownerId", None)
    if _owner_id.get() is not None:
        params["ownerId"] = _owner_id.get()
    params.pop("followSameLink", None)
    if _script_request.get() and _audit_parent.get() is None:
        params["followSameLink"] = True
    for key in ("sessionId", "clientName", "handoffApproved"):
        params.pop(key, None)
    identity = _handoff_identity.get()
    if identity is not None:
        with _handoff_sessions_lock:
            live = _handoff_sessions.get(identity["sessionId"]) is identity
        if live or action == "endHandoffSession":
            params.update(sessionId=identity["sessionId"], clientName=identity["clientName"])
    post_action_snapshot = os.environ.get("KITSUNE_POST_ACTION_SNAPSHOT", "1").lower()
    params.setdefault("includeSnapshot", post_action_snapshot not in {"0", "false", "no", "off"})
    if post_action_snapshot == "text":
        params.setdefault("snapshotText", True)
    elif post_action_snapshot == "full":
        params.setdefault("snapshot", "full")
    ws = extension_ws
    if not ws:
        return _disconnected_error(
            "Kitsune extension not connected. Open Firefox or Zen and make sure the Kitsune extension is loaded.",
            action, sent=False)
    
    if action == "openHandoffSession" and identity is not None:
        identity["ws"] = ws
    command_counter += 1
    cmd_id = f"cmd_{command_counter}_{int(time.time())}"
    
    # Spread params FIRST so that the command name is never clobbered by a
    # `params["action"]` field. (Some endpoints — captureNetwork, intercept —
    # legitimately use "action" as a sub-op name; without this ordering, the
    # extension receives the sub-op as the top-level action and reports
    # "Unknown action: start"/"block".)
    command = {
        "id": cmd_id,
        **params,
        "action": action,
    }
    
    future = asyncio.get_running_loop().create_future()
    pending_commands[cmd_id] = {
        "future": future,
        "ws": ws,
        "action": action,
        "tabId": params.get("tabId"),
        "started": time.time(),
    }
    
    try:
        async with _get_ws_send_lock():
            if extension_ws is not ws:
                return _disconnected_error("Extension reconnected before command could be sent", action, sent=False)
            await ws.send(json.dumps(command))
        result = await asyncio.wait_for(future, timeout=timeout)
        if action == "closeTab" and not (isinstance(result, dict) and result.get("error")):
            _cleanup_tab_scheduler_state(params.get("tabId"))
        # An extension of another version may not know the action; nothing ran.
        if isinstance(result, dict) and str(result.get("error", "")).startswith("Unknown action:"):
            diagnosis = _connection_diagnosis()
            if diagnosis["code"] == "extension_version_mismatch":
                return _action_error(result["error"], diagnosis["code"], retryable=True,
                                     hint=diagnosis["hint"], **diagnosis["state"])
        # An extension older than a drag's offsets (#721) ignores them and answers without points.
        if (action == "drag" and (params.get("fromOffset") or params.get("toOffset")) and isinstance(result, dict)
                and result.get("ok") is True and "points" not in result):
            return _action_error("The extension dragged from center to center and ignored the offsets; it is "
                                 "older than this bridge", "extension_version_mismatch", retryable=False,
                                 hint="Update and reload the Kitsune extension. The drag already happened; check "
                                      "the page before dragging again.", reason="drag_offsets_unsupported")
        # The extension cannot tell reads from writes; repeating a read is always safe.
        if (isinstance(result, dict) and result.get("code") and _safe_to_repeat(action)
                and result["code"] not in _PERSISTENT_FAILURE_CODES):
            result["retryable"] = True
        return result
    except asyncio.TimeoutError:
        return _timeout_error(action, timeout)
    except websockets.exceptions.ConnectionClosed:
        return _disconnected_error("Extension disconnected while waiting for response", action)
    except Exception as e:
        return {"error": str(e)}
    finally:
        pending_commands.pop(cmd_id, None)


# Action outcome contract (docs/api-reference.md#action-outcomes): a reply without an
# error only proves the command was dispatched. With `expect`, the bridge then checks,
# within a bounded time, that the caller's expected outcome actually happened.
OUTCOME_TIMEOUT_MS = 5000
OUTCOME_POLL_SECONDS = 0.2
# The reads after an unmet outcome (tab state, opened tabs, the click hint) share this
# allowance, which starts when the observation ends (#295).
OUTCOME_DIAGNOSIS_SECONDS = 2
_OUTCOME_CONDITIONS = ("url", "url_changed", "new_tab", "selector", "text", "text_gone")
# A check that hit one of these may succeed on the next document, so keep polling.
_OUTCOME_TRANSIENT_CODES = {"navigating", "content_unavailable"}
# Page actions on one existing tab; the outcome is observed in that tab.
_OUTCOME_ACTIONS = {
    "click", "doubleClick", "type", "fill", "setEditableContent", "selectOption", "checkBox",
    "keypress", "submitForm", "formFill", "hover", "scroll", "drag", "focusElement", "blurElement",
    "navigate", "goBack", "goForward", "reloadTabBrowser", "clickAndWaitNavigation",
}


def _parse_expect(action, expect):
    """Validate an `expect` object; return (spec, None) or (None, error message)."""
    if action not in _OUTCOME_ACTIONS:
        return None, f"expect is not supported for action: {action}"
    if not isinstance(expect, dict):
        return None, "expect must be an object"
    if "ref" in expect:
        return None, ("expect.ref is not supported because the post-action snapshot replaces refs; "
                      "use expect.selector")
    unknown = set(expect) - {*_OUTCOME_CONDITIONS, "gone", "value", "value_changed", "timeout"}
    if unknown:
        return None, "Unknown expect keys: " + ", ".join(sorted(unknown))
    kinds = [key for key in _OUTCOME_CONDITIONS if expect.get(key) is not None]
    if len(kinds) != 1:
        return None, "expect needs exactly one of " + ", ".join(_OUTCOME_CONDITIONS)
    kind = kinds[0]
    if kind in ("url_changed", "new_tab"):
        if expect[kind] is not True:
            return None, f"expect.{kind} must be true"
    elif not isinstance(expect[kind], str) or not expect[kind]:
        return None, f"expect.{kind} must be a non-empty string"
    gone, value = expect.get("gone", False), expect.get("value")
    value_changed = expect.get("value_changed", False)
    if not isinstance(gone, bool):
        return None, "expect.gone must be a boolean"
    if not isinstance(value_changed, bool):
        return None, "expect.value_changed must be a boolean"
    if (gone or value is not None or value_changed) and kind != "selector":
        return None, "expect.gone, expect.value and expect.value_changed require expect.selector"
    if [gone, value is not None, value_changed].count(True) > 1:
        return None, "expect.gone, expect.value and expect.value_changed are mutually exclusive"
    if value is not None and not isinstance(value, str):
        return None, "expect.value must be a string"
    timeout = expect.get("timeout", OUTCOME_TIMEOUT_MS)
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) \
            or not math.isfinite(timeout) or timeout <= 0:
        return None, "expect.timeout must be positive milliseconds"
    spec = {kind: expect[kind], "timeout": timeout}
    if gone:
        spec["gone"] = True
    if value is not None:
        spec["value"] = value
    if value_changed:
        spec["value_changed"] = True
    return spec, None


def _outcome_budget_seconds(spec):
    """Time to allow beyond dispatch: the bounded wait plus the tab reads around it."""
    return spec["timeout"] / 1000 + 45


async def _opened_tabs(tab_id, budget_s):
    """Tabs that tab_id opened since its last page action started ([] if unknown or not
    answered within budget_s)."""
    r = await _reply_within("getOpenedTabs", {"tabId": tab_id}, budget_s)
    return (r.get("opened_tabs") or []) if isinstance(r, dict) else []


async def _tab_state(tab_id, budget_s=None):
    """Current url/title of a tab, for outcome checks and failure state; only the tabId when
    unknown. With budget_s, the read answers within it (_reply_within)."""
    if budget_s is None:
        tabs = await send_to_extension("getTabs", {}, timeout=10)
    else:
        tabs = await _reply_within("getTabs", {}, budget_s)
    if not isinstance(tabs, dict) or tabs.get("error"):
        return {"tabId": tab_id}
    tab = next((t for t in tabs.get("tabs", []) if t.get("id") == tab_id), None)
    if tab is None:
        return {"tabId": tab_id, "closed": True}
    return {"tabId": tab_id, "url": tab.get("url"), "title": tab.get("title")}


async def _query_value(tab_id, selector):
    """Read the first match's value; returns the query reply and its first item (or None)."""
    r = await send_to_extension("query", {"tabId": tab_id, "selector": selector,
                                         "fields": ["value"], "limit": 1}, timeout=10)
    return r, (r.get("items") or [None])[0]


def _outcome_source(spec):
    """observed.source of the checks for spec."""
    if "url" in spec or "url_changed" in spec:
        return "tab"
    return "tabs" if "new_tab" in spec else "page"


async def _check_outcome(spec, tab_id, before, budget_s):
    """One check; returns (met, observed, final), or None when it does not answer within
    budget_s (_reply_within: the check's wait behind other commands on the tab included).

    before is the pre-dispatch observation: the tab URL for url_changed, or the
    first match's query item (None if absent) for value_changed.

    Page reads are single checks that the caller polls: a wait inside the page runs on
    its timers, which the browser throttles in background tabs, so it can end long
    after its timeout.
    """
    if "url" in spec or "url_changed" in spec:
        # Tab metadata survives document replacement, unlike content-script reads. The wait
        # runs in the extension until the last check's lead before the deadline (half of a
        # shorter budget), leaving its reply that time to arrive.
        pattern = spec.get("url") or "^(?!%s$)" % _re.escape(before or "")
        wait_ms = int(max(budget_s - PAGE_WAIT_LAST_READ_SECONDS, budget_s / 2) * 1000)
        r = await _reply_within("waitForUrl", {"tabId": tab_id, "pattern": pattern,
                                              "timeout": wait_ms}, budget_s)
        if r is None:
            return None
        observed = {"source": "tab", "url": r.get("url")}
        met = r.get("ok") is True
    elif "new_tab" in spec:
        # One read per poll: the extension records the tabs this tab opened.
        r = await _reply_within("getOpenedTabs", {"tabId": tab_id}, budget_s)
        if r is None:
            return None
        opened = r.get("opened_tabs") or []
        observed, met = {"source": "tabs", "opened_tabs": opened}, bool(opened)
    elif "text" in spec or "text_gone" in spec:
        # A 0 ms waitForText is a single read of the visible text.
        r = await _read_page_once("waitForText", {"tabId": tab_id, "text": spec.get("text"),
                                                 "text_gone": spec.get("text_gone")}, budget_s)
        if r is None:
            return None
        met = r.get("ok") is True
        observed = {"source": "page", "textVisible": met if "text" in spec else not met}
    elif "value" in spec or "value_changed" in spec:
        r = await _reply_within("query", {"tabId": tab_id, "selector": spec["selector"],
                                         "fields": ["value"], "limit": 1}, budget_s)
        if r is None:
            return None
        item = (r.get("items") or [None])[0]
        if item is None:
            observed, met = {"source": "page", "found": False}, False
        elif item.get("redacted"):
            # Sensitive values are never read back, so this outcome cannot be verified.
            return False, {"source": "page", "found": True, "redacted": True,
                           "hasValue": item.get("hasValue")}, True
        elif "value_changed" in spec:
            # A field absent before dispatch has changed once it is present.
            previous = before.get("value") if before else None
            observed = {"source": "page", "found": True, "value": item.get("value"),
                        "before": previous}
            met = before is None or item.get("value") != previous
        else:
            observed = {"source": "page", "found": True, "value": item.get("value")}
            met = item.get("value") == spec["value"]
    else:
        # A 0 ms waitForElement is a single visibility check.
        r = await _read_page_once("waitForElement", {"tabId": tab_id, "selector": spec["selector"]},
                                  budget_s)
        if r is None:
            return None
        visible = r.get("found") is True
        observed = {"source": "page", "visible": visible}
        met = r.get("found") is False if spec.get("gone") else visible
    # Waits report a timeout as ok:false with an error; anything else failed to observe.
    if r.get("error") and r.get("ok") is not False:
        observed = {"source": observed["source"], "error": r["error"],
                    **({"code": r["code"]} if r.get("code") else {})}
        return False, observed, r.get("code") not in _OUTCOME_TRANSIENT_CODES
    return met, observed, False


async def _observe_outcome(spec, tab_id, before, snapshot):
    """Check until the expected outcome is observed or spec['timeout'] ms pass.

    The checks are polled like a page wait's reads (_poll_reads): each answers by the
    deadline or is not an observation, so the check ends near spec['timeout'] (#295). When
    the check in progress at the deadline did not answer, the outcome is the last completed
    check with observationIncomplete; when none answered, whether it happened is unknown.
    """
    start = time.monotonic()
    # Reuse the post-action snapshot: text already in it needs no further read.
    if "text" in spec and isinstance(snapshot, str) and spec["text"] in snapshot:
        return {"met": True, "observed": {"source": "snapshot", "textVisible": True}, "elapsed": 0}
    timeout_s = spec["timeout"] / 1000
    completed, incomplete = await _poll_reads(
        start + timeout_s, timeout_s, OUTCOME_POLL_SECONDS,
        lambda budget_s, last: _check_outcome(spec, tab_id, before, budget_s),
        lambda check: check[0] or check[2])
    elapsed = int((time.monotonic() - start) * 1000)
    if completed is None:
        observed = {"source": _outcome_source(spec), "code": "timeout",
                    "error": f"No check answered within {spec['timeout']}ms, so whether the outcome "
                             "happened is unknown"}
        return {"met": False, "observed": observed, "elapsed": elapsed, "observationIncomplete": True}
    met, observed, _ = completed
    outcome = {"met": met, "observed": observed, "elapsed": elapsed}
    if incomplete:
        outcome["observationIncomplete"] = True
    return outcome


async def _click_target_visible(tab_id, params, result, budget_s):
    """Whether the clicked element is still visible: the post-action snapshot's target_ref,
    else, when no snapshot was taken, the request's ref or selector. False when unknown or
    not answered within budget_s."""
    target = result.get("target_ref")
    if not target and "snapshot" not in result:
        target = params.get("ref") or params.get("selector")
    if not target:
        return False
    r = await _read_page_once("waitForElement", {"tabId": tab_id, "selector": target}, budget_s)
    return isinstance(r, dict) and r.get("found") is True


# A zero-timeout page wait is one read, which may take up to this long (#292).
PAGE_WAIT_SINGLE_READ_SECONDS = 5
# A text wait met at its start (#402); the core browser_wait_for names its own newOnly.
WAIT_ALREADY_PRESENT_HINT = "Already on the page; new_only waits for a new occurrence."
# A page wait's last read starts this long before its deadline, which is how long it has
# to answer: a property of read latency, not of the caller's pollInterval (#292).
PAGE_WAIT_LAST_READ_SECONDS = 0.1


async def _reply_within(action, params, budget_s):
    """The extension's reply to a command; None when it does not answer within budget_s.

    The budget covers the whole command, including the wait for the tab's scheduler queue, so
    a command cut off while queued is never dispatched, and a late reply is not accepted.
    """
    if budget_s <= 0:
        return None  # asyncio.wait_for may still start a coroutine given no time
    try:
        r = await asyncio.wait_for(send_to_extension(action, params, timeout=budget_s), budget_s)
    except asyncio.TimeoutError:
        return None
    if isinstance(r, dict) and r.get("code") == "timeout":
        return None  # sent, but the reply did not arrive within the budget
    return r


async def _read_page_once(action, params, budget_s):
    """One single page read (timeout 0); None when it does not answer within budget_s."""
    return await _reply_within(action, {**params, "timeout": 0}, budget_s)


async def _poll_reads(deadline, allowance_s, poll_s, read, done):
    """Poll read(budget_s, last) until done(reply), the deadline, or a read that does not answer.

    Every read must answer by the deadline (read returns None when it does not), and no read
    starts after it (#292). Reads are poll_s apart until the last, which starts
    PAGE_WAIT_LAST_READ_SECONDS before the deadline (the whole of a shorter allowance_s), at
    once after a read that ran into that time; an unmet last read waits out the deadline.
    Returns (the last completed reply or None, whether a read was cut off at the deadline).
    """
    lead_s = min(PAGE_WAIT_LAST_READ_SECONDS, allowance_s)
    last = allowance_s <= lead_s
    completed, incomplete = None, False
    while True:
        remaining_s = deadline - time.monotonic()
        if remaining_s <= 0 and completed is not None:
            break  # a late poll timer: no read starts after the deadline
        r = await read(remaining_s, last)
        if r is None:
            incomplete = True
            break
        completed = r
        if done(r):
            break
        remaining_s = deadline - time.monotonic()
        if last:
            await asyncio.sleep(max(0, remaining_s))
            break
        if remaining_s <= 0:
            break
        to_last_s = remaining_s - lead_s
        last = to_last_s <= poll_s
        await asyncio.sleep(max(0, to_last_s) if last else poll_s)
    return completed, incomplete


async def _poll_page_wait(action, params):
    """Run a waitForText/waitForElement wait as single page reads polled until its timeout.

    A wait inside the page runs on its timers, which the browser throttles in background
    tabs, so it can end long after its timeout. Every read must answer by the deadline
    (#292). A reply other than a timed-out read (met, or an error) ends the wait; an unmet
    wait reports the requested timeout and elapsed from its last completed read, with
    observationIncomplete when the read in progress at the deadline did not answer.

    A text wait met by its first read reports already_present: the text was on the page
    when the wait began (#402). With new_only, that read instead counts the text's
    occurrences, and the wait is met only once more occur.
    """
    text_wait = action == "waitForText" and params.get("text") is not None
    new_only = text_wait and params.get("new_only") is True
    params = {key: value for key, value in params.items() if key != "new_only"}
    first_read = True
    already_present = False
    text_seen = 0

    async def read(extra, budget_s):
        nonlocal first_read, already_present, text_seen
        r = await _read_page_once(action, {**params, **({"text_seen": text_seen} if new_only else {}), **extra},
                                  budget_s)
        if not isinstance(r, dict) or not first_read:
            return r
        first_read = False
        if text_wait and r.get("ok") is True:
            if not new_only:
                already_present = True
            else:
                text_seen = r.get("text_count", 0)
                r = {**r, "ok": False, "error": "Timed out after 0ms waiting for new visible text"}
        return r

    timeout_ms = params.get("timeout", 10000)
    poll_s = (params.get("pollInterval") or 100) / 1000
    start = time.monotonic()
    deadline = start + timeout_ms / 1000
    # A text wait's last read also says whether unmet text is an element's name, not
    # page text (#275); earlier reads skip that search.
    diagnose = action == "waitForText" and params.get("text") is not None
    incomplete = False
    if timeout_ms <= 0:
        # No read fits a 0 ms deadline, so a zero timeout is one read with its own allowance.
        allowance_s = PAGE_WAIT_SINGLE_READ_SECONDS
        completed = await read({"diagnose": True} if diagnose else {}, allowance_s)
    else:
        allowance_s = timeout_ms / 1000
        completed, incomplete = await _poll_reads(
            deadline, allowance_s, poll_s,
            lambda budget_s, last: read({"diagnose": True} if diagnose and last else {}, budget_s),
            lambda r: not isinstance(r, dict) or r.get("ok") is not False)
    elapsed = int((time.monotonic() - start) * 1000)
    if completed is None:
        allowance_ms = int(allowance_s * 1000)
        return {**_action_error(
            f"The page did not answer a read within {allowance_ms}ms, so whether the wait's "
            "condition holds is unknown", "timeout", retryable=True,
            hint="The tab may be busy or unresponsive; check it with browser_snapshot, then wait again.",
            timeoutSeconds=allowance_s), "elapsed": elapsed}
    r = completed
    if new_only and isinstance(r, dict):
        r.pop("text_count", None)
    if isinstance(r, dict) and r.get("ok") is False:
        r["elapsed"] = elapsed
        r["error"] = _re.sub(r"^Timed out after 0ms", f"Timed out after {timeout_ms}ms", r.get("error", ""))
        if incomplete:
            r["observationIncomplete"] = True
            r["error"] += ("; the read in progress at the timeout did not finish, so this is the "
                           "last completed read")
    elif isinstance(r, dict) and r.get("ok") is True:
        r["elapsed"] = elapsed
        if already_present:
            r.update(already_present=True, hint=WAIT_ALREADY_PRESENT_HINT)
    return r


async def _send_with_expectation(action, params, spec, timeout=30, remember=None):
    result = await _dispatch_with_expectation(action, params, spec, timeout)
    if remember is not None:
        # Ask-before-act keys repeats by the caller's params, which include expect.
        _remember_outcome(action, remember, result)
    return result


async def _dispatch_with_expectation(action, params, spec, timeout):
    """Dispatch an action, then report whether the caller's expected outcome was observed."""
    params = dict(params)
    tab_id = params.get("tabId")
    if tab_id is None:
        # getZoom resolves a missing tabId exactly like the action will (the current
        # window's active tab), so dispatch and observation target the same tab.
        active = await send_to_extension("getZoom", {}, timeout=10)
        if not isinstance(active, dict) or active.get("error"):
            return active
        tab_id = params["tabId"] = active["tabId"]
    before = None
    if "url_changed" in spec:
        before = (await _tab_state(tab_id)).get("url")
        if before is None:
            return {"error": f"Cannot read the URL of tab {tab_id} before dispatch"}
    elif "value_changed" in spec:
        r, before = await _query_value(tab_id, spec["selector"])
        if r.get("error"):
            return {"error": f"Cannot read the value of {spec['selector']} before dispatch: {r['error']}"}
        if before and before.get("redacted"):
            return {"error": f"{spec['selector']} is a sensitive field whose value is never read back, "
                              "so expect.value_changed cannot be verified"}
    result = await send_to_extension(action, params, timeout=timeout)
    if not isinstance(result, dict) or result.get("error") or result.get("ok") is False:
        return result
    outcome = await _observe_outcome(spec, tab_id, before, result.get("snapshot"))
    expected = dict(spec)
    if outcome["observed"].get("redacted"):
        expected.pop("value", None)  # never echo a value meant for a sensitive field
    result["dispatched"] = True
    result["outcome"] = {"expected": expected, **outcome}
    if outcome["met"]:
        return result
    # The reads below share one allowance, and none starts once it is used up (#295).
    diagnosis_deadline = time.monotonic() + OUTCOME_DIAGNOSIS_SECONDS

    def diagnosis_left():
        return diagnosis_deadline - time.monotonic()

    state = await _tab_state(tab_id, diagnosis_left())
    result["outcome"]["state"] = state
    hint = ("The command was dispatched but the expected outcome did not happen; inspect the page "
            "with browser_snapshot before acting again.")
    # An outcome that happened in a tab the action opened is not a no-op.
    opened = [] if "new_tab" in spec else await _opened_tabs(tab_id, diagnosis_left())
    if opened:
        result["opened_tabs"] = opened
        ids = ", ".join(str(t.get("tabId")) for t in opened)
        tabs = "tab" if len(opened) == 1 else "tabs"
        hint = (f"The command was dispatched and opened {tabs} {ids}, where the outcome may have happened; "
                f"inspect it with browser_snapshot tab_id={opened[0].get('tabId')} instead of "
                "repeating the action.")
    elif (result.get("warning") or {}).get("code") == "popup_blocked":
        hint = result["warning"]["hint"]
    elif action == "click" and await _click_target_visible(tab_id, params, result, diagnosis_left()):
        hint += (" The clicked element is still visible: the page may accept only trusted input, "
                 "and browser_trusted_click is the alternative.")
        # This click's hint replaces the page's (#376).
        result["needs_user"] = _needs_user_hint("trusted_input", {"target_visible": True})
    error = f"Expected outcome not observed within {spec['timeout']}ms"
    if outcome.get("observationIncomplete"):
        # Not evidence that the action failed or that repeating it is safe (#295).
        error += ("; no check finished in time, so whether it happened is unknown"
                  if outcome["observed"].get("code") == "timeout" else
                  "; the check in progress at the timeout did not finish, so this is the last "
                  "completed check")
    result.update(_action_error(
        error, "outcome_not_observed",
        retryable=_safe_to_repeat(action), hint=hint, **state,
    ))
    result["ok"] = False
    return result


# ══════════════════════════════════════════════
#  File upload (browser_upload_file)
# ══════════════════════════════════════════════
# Pages can't read local files, so the bridge reads them and streams base64
# chunks to the content script, which rebuilds File objects and attaches them.
# Chunk size is a multiple of 3 so every chunk base64-decodes on its own, and
# stays well under the websocket's 1 MiB frame limit.
UPLOAD_CHUNK_BYTES = 384 * 1024
UPLOAD_MAX_BYTES = 1024 * 1024 * 1024


async def _upload_files_async(body):
    import mimetypes
    import uuid
    paths = body.get("paths") or ([body["path"]] if body.get("path") else [])
    data = body.get("data")
    if data is not None and not (isinstance(data, dict) and all(
            isinstance(key, str) and isinstance(value, str) for key, value in data.items())):
        return {"error": "data must map MIME types to strings"}
    if not paths and not (data and body.get("mode") == "drop"):
        return {"error": "path or paths is required"}
    resolved = []
    for p in paths:
        p = os.path.abspath(os.path.expandvars(os.path.expanduser(str(p))))
        if not os.path.isfile(p):
            return {"error": f"file not found: {p}"}
        if os.path.getsize(p) > UPLOAD_MAX_BYTES:
            return {"error": f"file over 1 GB: {p}"}
        resolved.append(p)
    tab_id = _coerce_tab_id(body.get("tabId"))
    if tab_id is None:
        tabs = await send_to_extension("getTabs", {})
        active = [t for t in (tabs or {}).get("tabs", []) if t.get("active")]
        if not active:
            return {"error": "no active tab - pass tabId"}
        tab_id = active[0]["id"]
    uid = uuid.uuid4().hex[:12]
    files, idx, total, t0 = [], 0, 0, time.time()
    for p in resolved:
        start = idx
        with open(p, "rb") as fh:
            while True:
                raw = fh.read(UPLOAD_CHUNK_BYTES)
                if not raw:
                    break
                b64 = base64.b64encode(raw).decode("ascii")
                r = await send_to_extension("uploadChunk", {"tabId": tab_id, "uploadId": uid, "index": idx, "data": b64}, timeout=30)
                if isinstance(r, dict) and r.get("error"):
                    return {"error": f"chunk {idx} failed: {r['error']}"}
                idx += 1
                total += len(raw)
        files.append({"name": os.path.basename(p), "type": mimetypes.guess_type(p)[0] or "application/octet-stream",
                      "start": start, "end": idx})
    sel, mode = body.get("selector"), body.get("mode") or "auto"
    commit = {"tabId": tab_id, "uploadId": uid, "selector": sel, "files": files, "mode": mode,
              "first": bool(body.get("first"))}
    if data:
        commit["data"] = data
    r = await send_to_extension("uploadCommit", commit, timeout=60)
    if isinstance(r, dict) and not r.get("error"):
        r.update({"tabId": tab_id, "chunks": idx, "bytes": total,
                  "seconds": round(time.time() - t0, 1)})
    return r


JS_FULL_CHUNK = 45000   # content.js caps executeJS results at 50,000 chars


async def _js_full_async(body):
    """/api/js with {"full": true}: run the code once, park the result in the content-script
    window, then read it back in slices so callers get results longer than one call's cap."""
    tab_id = body.get("tabId")
    wrapped = ("(function(){var __v=eval(%s);window.__zlBig=String(__v===undefined||__v===null?'':__v);"
               "return String(window.__zlBig.length);})()" % json.dumps(body.get("code", "")))
    r = await send_to_extension("executeJS", {"tabId": tab_id, "code": wrapped}, timeout=60)
    if not isinstance(r, dict) or r.get("error") or not str(r.get("result", "")).isdigit():
        return r if isinstance(r, dict) else {"error": "unexpected: %r" % (r,)}
    n, parts = int(r["result"]), []
    for i in range(0, n, JS_FULL_CHUNK):
        rr = await send_to_extension("executeJS", {"tabId": tab_id, "code": "window.__zlBig.slice(%d,%d)" % (i, i + JS_FULL_CHUNK)}, timeout=30)
        if not isinstance(rr, dict) or rr.get("error"):
            return {"error": "chunk at %d failed: %r" % (i, rr)}
        parts.append(rr.get("result", ""))
    await send_to_extension("executeJS", {"tabId": tab_id, "code": "delete window.__zlBig;'ok'"}, timeout=10)
    out = "".join(parts)
    return {"result": out, "length": len(out), "chunks": len(parts), "complete": len(out) == n}


_IMAGE_URL = _re.compile(r"^https?://[^?#]+\.(?:jpe?g|png|gif|webp|avif|bmp)(?:[?#].*)?$", _re.I)


def place_in_space(body, space):
    """Turn a space name into the container and marker URL that file the tab into it.

    Returns (status, payload) to refuse with, or None when body now names the space.
    """
    try:
        profile = zen_spaces.resolve_profile()
        target = zen_spaces.resolve_space(space, profile)
        health = zen_spaces.rule_health(profile)
    except zen_spaces.SpaceError as error:
        return 409, {"error": str(error), "code": error.code, "retryable": True,
                     "hint": error.hint, "state": error.state}
    entry = next((item for item in health["spaces"] if item["uuid"] == target["uuid"]), None)
    rule = entry["rule"] if entry else "rule_missing"
    if rule == "rule_missing":
        try:
            installed = zen_spaces.install_rules(profile)
        except zen_spaces.SpaceError as error:
            return 409, {"error": str(error), "code": error.code, "retryable": True,
                         "hint": error.hint, "state": error.state}
        return 409, {
            "error": "Wrote the Zen Space Routing rules this needs; Zen reads them at startup, "
                     "so restart it and repeat this call.",
            "code": "zen_rules_written",
            "retryable": True,
            "hint": "Restart Zen once, then open the tab again. Every bound space keeps its rule.",
            "state": {"space": target["name"], "added": installed["added"],
                      "rules": installed["spaces"]},
        }
    if rule != "ok":
        return 409, {
            "error": f"Zen space {target['name']!r} cannot be targeted: {rule.replace('_', ' ')}",
            "code": "space_not_targetable",
            "retryable": False,
            "hint": "Bind that space to its own container in Zen's space settings, or omit space "
                    "to open the tab in the current space.",
            "state": {"space": target["name"], "rule": rule},
        }
    body["cookieStoreId"] = target["cookieStoreId"]
    body["spaceMarker"] = zen_spaces.marker_url(target["cookieStoreId"])
    body["space"] = target["name"]
    return None


def _wrap_image_url(body):
    """Opening a bare image URL (an ImageDocument) knocks the extension offline. Serve it inside
    a tiny local page instead; the image is #zlimg. Pass {"raw": true} to skip."""
    url = (body or {}).get("url") or ""
    if url and not body.get("raw") and _IMAGE_URL.match(url):
        from urllib.parse import quote
        body = dict(body, url="http://127.0.0.1:%d/view?src=%s" % (HTTP_PORT, quote(url, safe="")), wrappedImage=url)
    return body


_URL_SCHEME = _re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def _is_relative_url(url):
    return isinstance(url, str) and bool(url.strip()) and not _URL_SCHEME.match(url.strip())


async def _resolve_relative_url(params):
    """#571 - make a navigate's relative url absolute against its tab's current URL, in place.

    It runs before _check_policy and ask-before-act, so they read the URL the tab loads, and the
    tab is pinned so the URL loads where it was resolved. A url that cannot be resolved (no tab, a
    tab on about:blank) stays as given; the extension refuses it with invalid_url.
    """
    if not _is_relative_url(params.get("url")):
        return
    described = await _describe_target("navigate", params, False)
    base = described.get("url") if isinstance(described, dict) else None
    if not isinstance(base, str):
        return
    try:
        resolved = urljoin(base, params["url"].strip())
    except ValueError:
        return
    if _URL_SCHEME.match(resolved):
        params["url"] = resolved
        if params.get("tabId") is None and described.get("tabId") is not None:
            params["tabId"] = described["tabId"]


# ══════════════════════════════════════════════
#  HTTP API Server (Claude Desktop calls this)
# ══════════════════════════════════════════════


# Every extension action a container step may run and the actions the bridge runs itself.
CONTAINER_ACTIONS = frozenset({
    "blurElement", "broadcast", "captureNetwork", "checkBox", "clearBrowsingData", "click", "clickAndWaitNavigation",
    "clipboard", "closeTab", "closeWindow", "consoleLogs", "cookies", "createWindow", "detachTab", "doubleClick",
    "downloads", "drag", "duplicateTab", "elementScreenshot", "executeJS", "explainSelector", "fill", "find",
    "focusElement", "focusWindow", "formFill", "fullPageMetrics", "fullPageScreenshot", "getAccessibilityTree",
    "getBounds", "getComputedStyle", "getFormFields", "getHTML", "getIframes", "getImages", "getLinks",
    "getMarkdown", "getMeta", "getPageInfo", "getPageText", "getPageTextFromTab", "getReadability", "getSnapshot",
    "getStructuredData", "getTabs", "getWindows", "getZoom", "goBack", "goForward", "highlight", "hover", "if",
    "intercept", "keypress", "media", "moveTab", "muteTab", "navigate", "newTab", "parallel", "pinTab", "query",
    "reloadExtension", "reloadTabBrowser", "resizeWindow", "retry", "screenshot", "scroll", "selectOption",
    "sequence", "setEditableContent", "setZoom", "sleep", "storageOp", "submitForm", "switchTab", "syncBarrier",
    "trustedClick", "try", "type", "waitForElement", "waitForNetworkIdle", "waitForResult", "waitForTitle",
    "waitForUrl", "wakeTab", "watchConsole", "while",
})

# Action name -> extension action name (for simple forwarding); most keep their name.
BATCH_ACTION_MAP = {
    'js': 'executeJS', 'pageInfo': 'getPageInfo', 'pageText': 'getPageText',
    'pageTextByTabId': 'getPageTextFromTab', 'tabs': 'getTabs', 'forms': 'getFormFields',
    'dom': 'getAccessibilityTree', 'snapshot': 'getSnapshot',
    **{action: action for action in (
        'navigate', 'newTab', 'closeTab', 'switchTab', 'click', 'type', 'setEditableContent', 'fill',
        'scroll', 'hover', 'find', 'highlight', 'wakeTab', 'reloadExtension', 'pinTab', 'muteTab',
        'duplicateTab', 'reloadTabBrowser', 'goBack', 'goForward', 'getZoom', 'setZoom', 'getWindows',
        'createWindow', 'closeWindow', 'focusWindow', 'resizeWindow', 'moveTab', 'detachTab', 'elementScreenshot',
        'fullPageScreenshot', 'cookies', 'clipboard', 'downloads', 'clearBrowsingData', 'intercept',
        'clickAndWaitNavigation', 'query', 'getHTML', 'getLinks', 'getImages', 'getMeta',
        'getStructuredData', 'getBounds', 'getComputedStyle', 'getReadability', 'getMarkdown',
        'selectOption', 'checkBox', 'focusElement', 'blurElement', 'keypress', 'doubleClick',
        'submitForm', 'formFill', 'media', 'drag', 'waitForUrl', 'waitForTitle', 'waitForNetworkIdle',
        'captureNetwork', 'watchConsole', 'consoleLogs', 'storageOp', 'getIframes', 'explainSelector',
        'fullPageMetrics',
    )},
}
# Names a batch step may use: BATCH_ACTION_MAP's and the actions the bridge runs itself, not the
# extension actions the map's aliases forward to.
_BATCH_ACTION_NAMES = sorted(set(BATCH_ACTION_MAP) | (
    set(CONTAINER_ACTIONS) - {name for alias, name in BATCH_ACTION_MAP.items() if alias != name}))


def _unknown_action_error(action):
    """The error for a container step whose action is no batch action, naming the closest one."""
    names = {name.lower(): name for name in _BATCH_ACTION_NAMES}
    close = difflib.get_close_matches(action.lower(), names, n=1) if isinstance(action, str) else []
    suggestion = names[close[0]] if close else None
    if suggestion is None:
        return _action_error(f"Unknown batch action: {action}", "unknown_action", retryable=False,
                             hint="Nothing was dispatched. Use an action browser_batch lists.", action=action)
    return _action_error(f"Unknown batch action: {action} (did you mean {suggestion}?)", "unknown_action",
                         retryable=False, hint=f"Nothing was dispatched. Use {suggestion}.", action=action,
                         suggestion=suggestion)


def _audit_call():
    """Return the container call nested steps are grouped under; a top-level container starts one."""
    return _audit_parent.get() or {"call": next(_audit_call_ids), "path": []}


# ── Container progress and tab ownership (docs/api-reference.md#container-progress) ──

# Worst first: a container step takes the first of these that it or a nested step has.
_STEP_STATUSES = ("unknown", "held", "failed", "skipped", "ok")
# Actions that act on no page tab, so a parallel step may omit tabId; containers are checked by
# their nested steps. screenshot captures the visible tab and ignores tabId.
_TABLESS_ACTIONS = {
    "sleep", "newTab", "getTabs", "getWindows", "createWindow", "closeWindow", "focusWindow",
    "cookies", "clipboard", "downloads", "clearBrowsingData", "intercept", "reloadExtension",
    "screenshot", "broadcast", "syncBarrier", "parallel", "sequence", "retry", "try",
}
# Their condition is JavaScript run on their tab (executeJS, a write), so like js they claim it.
_CONDITION_ACTIONS = {"if", "while"}
_UNFINISHED = object()


def _explicit_tab_id(value):
    """The tab id value names (a positive integer or its digits), else None."""
    if isinstance(value, str) and _re.fullmatch(r"[0-9]+", value):
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and 0 < value <= 2**53 - 1 else None


def _container_default_tab(body):
    """(default tab, None) from a container request's top-level tabId, else (None, 400 refusal)."""
    raw = body.pop("tabId", None)
    tab_id = _explicit_tab_id(raw)
    if raw is not None and tab_id is None:
        return None, (400, _action_error(f"tabId {raw!r} is not a tab id", "invalid_tab_id", retryable=False,
                                         hint="Nothing was dispatched. Use a tab id from browser_tabs.",
                                         tabId=raw))
    return tab_id, None


def _tab_required_error(action, sequence, **state):
    return _action_error(
        f'Sequence {sequence}: "{action}" inside parallel requires explicit tabId to avoid race conditions',
        "tab_required", retryable=True,
        hint="Nothing was dispatched. Give every step that acts on a tab its tabId; browser_tabs lists them.",
        sequence=sequence, **state)


def _tab_owned_error(action, sequence, tab_id, owner, **state):
    return _action_error(
        f'Sequence {sequence}: "{action}" on tab {tab_id} inside parallel conflicts with sequence {owner}, '
        "which also writes that tab",
        "tab_owned", retryable=True,
        hint=("Nothing was dispatched. Let one sequence write each tab; put every write to a tab in its sequence. "
              "An if/while condition runs JavaScript on its tab, so it counts as a write."),
        sequence=sequence, tabId=tab_id, owner=owner, **state)


def _nested_commands(cmd):
    """cmd and every command nested in it (sequence/if/while/try blocks, retry, parallel)."""
    if not isinstance(cmd, dict):
        return []
    action = cmd.get("action")
    if action == "parallel":
        nested = [c for seq in cmd.get("sequences") or [] for c in seq]
    elif action == "retry":
        nested = [cmd.get("command")]
    else:
        blocks = {"sequence": ("do",), "while": ("do",), "try": ("do", "catch"), "if": ("then", "else")}
        nested = [c for block in blocks.get(action, ()) for c in cmd.get(block) or []]
    return [cmd, *(c for n in nested for c in _nested_commands(n))]


def _parallel_tab_problem(sequences, writers):
    """Return why parallel sequences could act on a tab they do not own, before any step runs.

    Every step that acts on a tab must name it, so a focus change cannot redirect it to another
    sequence's tab, and no tab may be written by two sequences. Tab ids substituted at run time
    (${$N.tabId}) are checked by _check_step_tab when their step runs. Fills writers (tab id ->
    sequence) with the tabs the steps name.
    """
    for i, seq in enumerate(sequences):
        for j, cmd in enumerate(seq):
            for step in _nested_commands(cmd):
                action = _effective_action(step)
                if not isinstance(action, str):
                    continue
                raw = step.get("tabId")
                if action in _TABLESS_ACTIONS or (isinstance(raw, str) and "${" in raw):
                    continue
                tab_id = _explicit_tab_id(raw)
                if tab_id is None:
                    return _tab_required_error(action, i, index=j, tabId=raw)
                if _claims_tab(action) and writers.setdefault(tab_id, i) != i:
                    return _tab_owned_error(action, i, tab_id, writers[tab_id], index=j)
    return None


def _claims_tab(action):
    """Whether a parallel step owns its tab: a write, or an if/while whose condition runs on it."""
    return action in _REPEAT_UNSAFE_ACTIONS or action in _CONDITION_ACTIONS


def _check_step_tab(action, params):
    """Return an error when a container step names no usable tab, else None.

    The extension sends a step with a falsy tabId to the active tab, so a named tabId that is not
    a tab id (0, "", "null", an unresolved ${$N.tabId}) is refused; "12" becomes 12. A step that
    acts on a tab and names none runs on the call's default tab, if it has one. Inside a parallel
    sequence, a step that acts on a tab must name it, and a write or an if/while condition claims
    the tab for its sequence.
    """
    raw = params.get("tabId")
    chain = _tab_owners.get()
    if raw is None and not chain and action not in _TABLESS_ACTIONS and _default_tab.get() is not None:
        raw = params["tabId"] = _default_tab.get()
    tab_id = _explicit_tab_id(raw)
    if raw is not None:
        if tab_id is None:
            return _action_error(
                f'tabId {raw!r} is not a tab id; "{action}" was not sent to the active tab instead',
                "invalid_tab_id", retryable=True,
                hint=("Nothing was dispatched. Use a tab id from browser_tabs, or check the earlier "
                      "result a ${$N.tabId} substitution reads."),
                tabId=raw)
        params["tabId"] = tab_id
    if not chain or action in _TABLESS_ACTIONS:
        return None
    sequence = chain[-1][1]
    if tab_id is None:
        return _tab_required_error(action, sequence)
    if _claims_tab(action):
        for owners, claimant in chain:
            if owners.setdefault(tab_id, claimant) != claimant:
                return _tab_owned_error(action, sequence, tab_id, owners[tab_id])
    return None


def _result_status(result):
    """ok, failed, held or unknown (a write whose effect is unknown) for one command's result."""
    if _is_held(result):
        return "held"
    if not isinstance(result, dict):
        return "ok"
    if result.get("error"):
        if result.get("retryable") is False and result.get("code") not in _PERSISTENT_FAILURE_CODES:
            return "unknown"
        return "failed"
    return "failed" if result.get("ok") is False else "ok"


def _worst_status(statuses):
    statuses = set(statuses)
    return next((s for s in _STEP_STATUSES if s in statuses), "ok")


class _StepRecord(dict):
    """A progress record. Its result, nested records and (for a parallel) tab owners are attributes,
    so they stay out of the response but a checkpoint can resume from them."""
    result = None
    nested = ()
    owners = None

    def copy_with(self, **fields):
        record = _StepRecord({**self, **fields})
        record.result, record.nested, record.owners = self.result, self.nested, self.owners
        return record


def _step_record(cmd, status="running", **position):
    step = _StepRecord(position, action=cmd.get("action") if isinstance(cmd, dict) else None)
    if isinstance(cmd, dict) and cmd.get("tabId") is not None:
        step["tabId"] = cmd["tabId"]
    step["status"] = status
    return step


def _finish_step(step, cmd, result, nested):
    """Set a step's status from its result and its nested steps; a cancelled step is unknown."""
    step.result, step.nested = result, nested
    own = "unknown" if result is _UNFINISHED else _result_status(result)
    if own == "ok" and step["action"] == "retry":
        nested = []  # attempts that failed before one succeeded were safe to repeat
    step["status"] = _worst_status([own, *(s["status"] for s in nested)])
    if step["action"] == "parallel" and isinstance(cmd.get("sequences"), list):
        ran = {(s.get("sequence"), s.get("index")): s for s in nested}
        step["sequences"] = [
            [ran.get((i, j)) or _step_record(c, "skipped", sequence=i, index=j) for j, c in enumerate(seq)]
            for i, seq in enumerate(cmd["sequences"]) if isinstance(seq, list)]


def _container_progress(commands, steps):
    """progress (one record per command; skipped when it never started) and overall status."""
    ran = {s["index"]: s for s in steps}
    progress = [ran.get(i) or _step_record(c, "skipped", index=i) for i, c in enumerate(commands)]
    return {"progress": progress, "status": _worst_status(s["status"] for s in progress)}


# What each status means for the user, in the order the summary lists them; ok needs no list.
_SUMMARY_DETAILS = (
    ("unknown", "Unknown, may have taken effect (check the page before repeating)"),
    ("held", "Held for confirmation, not run (confirm each with a direct call)"),
    ("failed", "Failed, safe to repeat after its hint"),
    ("skipped", "Skipped, never started"),
)
_SUMMARY_LIST_MAX = 5


def _summary_commands(records, prefix=""):
    """(label, record) per command; a parallel that started is replaced by its sequences' commands."""
    for record in records:
        label = prefix + (f"sequence {record['sequence']} " if "sequence" in record else "") + f"step {record['index']}"
        nested = [step for seq in record.get("sequences", []) for step in seq]
        if any(step["status"] != "skipped" for step in nested):
            # browser_parallel sends one parallel command; its sequences need no "step 0, " prefix.
            yield from _summary_commands(nested, "" if len(records) == 1 and not prefix else label + ", ")
        else:
            yield label, record


def _container_summary(progress, deadline=None):
    """One human-readable paragraph of a container's progress, additive to progress itself."""
    commands = list(_summary_commands(progress))
    counts = Counter(record["status"] for _, record in commands)
    head = ", ".join(f"{counts[status]} {status}" for status in ("ok", *(s for s, _ in _SUMMARY_DETAILS))
                     if counts[status])
    parts = [f"Stopped at its {deadline:g}s deadline."] if deadline is not None else []
    parts.append(f"{len(commands)} command{'' if len(commands) == 1 else 's'}" + (f": {head}." if head else "."))
    for status, meaning in _SUMMARY_DETAILS:
        listed = [f"{label} ({record['action'] or 'command'}"
                  + (f" on tab {record['tabId']})" if "tabId" in record else ")")
                  for label, record in commands if record["status"] == status]
        if listed:
            more = len(listed) - _SUMMARY_LIST_MAX
            parts.append(f"{meaning}: {', '.join(listed[:_SUMMARY_LIST_MAX])}"
                         + (f", and {more} more." if more > 0 else "."))
    return " ".join(parts)


async def _within_deadline(coro, seconds):
    """Run a container; True if its deadline cancelled it, so no later step starts."""
    try:
        await asyncio.wait_for(coro, seconds)
        return False
    except asyncio.TimeoutError:
        return True


def _container_timeout_error(name, seconds):
    return _action_error(
        f"{name} stopped at its {seconds:g}s deadline", "container_timeout", retryable=False,
        hint=("Steps in progress have status unknown and may have taken effect; later steps were "
              "skipped. Check the page before resuming from the first step that is not ok."),
        deadlineSeconds=seconds)


# ── Checkpoint and resume (docs/checkpoint-resume.md) ──
# A batch, parallel or workflow call that did not finish ok keeps a checkpoint in bridge memory only:
# its commands (typed values included), results and step records. browser_resume needs the call's
# resume_token, which is stored as a hash and never logged or audited.
RESUME_MAX_CHECKPOINTS = 20
RESUME_TTL_SECONDS = 30 * 60
_checkpoints = {}  # call id -> checkpoint, oldest first
_checkpoint_lock = Lock()  # HTTP handler threads save and claim checkpoints
_checkpoint_clock = time.monotonic
_RESUME_KEPT = ("kept", "applied")
# A resumed step that ran ok is never sent again if it or a nested step may change the page or
# its data, and after an unknown outcome only when the caller observed it did not take effect.
_RESUME_WRITE_ACTIONS = (_REPEAT_UNSAFE_ACTIONS | _ASK_JS_ACTIONS | _ASK_COOKIE_ACTIONS | set(_ASK_DATA_ACTIONS)
                         | {"broadcast"})
_TEMPLATE_INDEX = _re.compile(r"\$\{\$(\d+)[.}]")


def _resume_token_digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _drop_checkpoint(call):
    """Forget a checkpoint and the command parameters and results it holds."""
    _checkpoints.pop(call).clear()


def _drop_expired_checkpoints():
    now_s = _checkpoint_clock()
    for call in [c for c, checkpoint in _checkpoints.items() if checkpoint["expires"] <= now_s]:
        _drop_checkpoint(call)


def _drop_all_checkpoints():
    with _checkpoint_lock:
        for call in list(_checkpoints):
            _drop_checkpoint(call)


def _save_checkpoint(call, **checkpoint):
    """Keep a container call that did not finish ok for browser_resume; return what its response adds."""
    token = secrets.token_urlsafe(24)
    with _checkpoint_lock:
        _drop_expired_checkpoints()
        if call in _checkpoints:
            _drop_checkpoint(call)
        _checkpoints[call] = {**checkpoint, "call": call, "token": _resume_token_digest(token),
                              "expires": _checkpoint_clock() + RESUME_TTL_SECONDS}
        while len(_checkpoints) > RESUME_MAX_CHECKPOINTS:
            _drop_checkpoint(next(iter(_checkpoints)))
    return {"call": call, "resume_token": token}


def _workflow_digest(path):
    try:
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


class _ResumeStep:
    """What a resume does with one step of a checkpoint (its decision):

    kept      it ran ok; not sent again, its result is reused
    applied   the caller observed that it took effect; not sent, reported ok
    run       it is sent (again)
    resume    a sequence or parallel that partly ran; its own steps are planned (children)
    refused   a step of a resumed parallel sequence whose tab was closed or claimed (error)
    """

    def __init__(self, key, cmd, record, frame):
        self.key, self.cmd, self.record, self.frame = key, cmd, record, frame
        self.decision, self.result, self.children, self.error = "run", None, None, None


class _ResumePlan(dict):
    """(sequence, index) -> _ResumeStep for the steps of one resumed container (sequence is None
    outside a parallel). A parallel's plan carries the tab claims its sequences made (owners)."""
    owners = None


def _effective_action(cmd):
    action = cmd.get("action") if isinstance(cmd, dict) else None
    return BATCH_ACTION_MAP.get(action, action) if isinstance(action, str) else action


def _resume_writes(cmd):
    """Whether cmd or a command nested in it may change the page or its data."""
    return any(_effective_action(step) in _RESUME_WRITE_ACTIONS for step in _nested_commands(cmd))


def _resume_committed(record):
    """Whether a write in this step, or nested in it, ran ok, so sending the step again repeats it."""
    action = _effective_action(record)
    if record["status"] == "ok" and action in _RESUME_WRITE_ACTIONS:
        return True
    result = record.result
    if action in _CONDITION_ACTIONS and isinstance(result, dict) and (
            "branch" in result or (isinstance(result.get("iterations"), int) and result["iterations"] > 0)):
        return True  # its condition ran
    return any(_resume_committed(n) for n in record.nested)


def _resume_uncertain(record):
    """Whether this unknown step may have changed the page: an unknown write, nested or its own."""
    if record["status"] != "unknown":
        return False
    action = _effective_action(record)
    return action in _RESUME_WRITE_ACTIONS or any(_resume_uncertain(n) for n in record.nested)


def _resumable_into(cmd, record):
    """Whether a sequence or parallel that started is resumed step by step rather than as a whole."""
    if not record.nested or not isinstance(cmd, dict):
        return False
    if cmd.get("action") == "sequence":
        return isinstance(cmd.get("do"), list)
    sequences = cmd.get("sequences")
    return (cmd.get("action") == "parallel" and isinstance(sequences, list)
            and all(isinstance(seq, list) for seq in sequences)
            and [len(seq) for seq in record.get("sequences", [])] == [len(seq) for seq in sequences])


def _kept_result(result):
    return {k: v for k, v in result.items() if k != "_stopped"} if isinstance(result, dict) else result


def _plan_steps(items, observed, problems, steps):
    """Plan one resumed command list from its last records; items are (position, key, cmd, record, frame).

    Pops the observed entries it uses; problems collects missing and invalid ones, steps every key.
    """
    plan = _ResumePlan()
    for position, key, cmd, record, frame in items:
        step = plan[position] = steps[key] = _ResumeStep(key, cmd, record, frame)
        status = record["status"]
        if status == "ok":
            step.decision, step.result = "kept", _kept_result(record.result)
        elif status == "skipped":
            pass
        elif _resumable_into(cmd, record):
            step.decision = "resume"
            step.children = _plan_children(cmd, record, key, observed, problems, steps)
        else:
            # Re-sending would repeat a write that ran ok, so only "applied" can move past it.
            accepts = ["applied"] if _resume_committed(record) else ["applied", "not_applied"]
            seen = observed.pop(key, None)
            if seen is None:
                if len(accepts) == 1 or _resume_uncertain(record):
                    problems["required"].append(
                        {"step": key, "action": record.get("action"),
                         **({"tabId": record["tabId"]} if "tabId" in record else {}),
                         "status": status, "accepts": accepts})
            elif seen not in accepts:
                problems["invalid"].append({"step": key, "reason": "value not accepted", "accepts": accepts})
            elif seen == "applied":
                step.decision, step.result = "applied", {"ok": True, "observed": "applied"}
    return plan


def _plan_children(cmd, record, key, observed, problems, steps):
    if cmd["action"] == "parallel":
        plan = _plan_steps(
            (((i, j), f"{key}.{i}.{j}", c, record["sequences"][i][j],
              {"action": "parallel", "sequence": i, "index": j})
             for i, seq in enumerate(cmd["sequences"]) for j, c in enumerate(seq)),
            observed, problems, steps)
        plan.owners = dict(record.owners or {})
        return plan
    ran = {n.get("index"): n for n in record.nested}
    plan = _plan_steps(
        (((None, j), f"{key}.{j}", c, ran.get(j) or _step_record(c, "skipped", index=j),
          {"action": "sequence", "index": j})
         for j, c in enumerate(cmd["do"])),
        observed, problems, steps)
    # ${$N...} templates resolve inside a sequence only: an ok read runs again when a step that
    # runs uses its result, so that step reads fresh state. A write's old result is reused.
    for j in reversed(range(len(cmd["do"]))):
        step = plan[(None, j)]
        if step.decision == "kept" and not _resume_writes(step.cmd) and any(
                later.decision in ("run", "resume") and str(j) in _TEMPLATE_INDEX.findall(json.dumps(later.cmd))
                for (_, k), later in plan.items() if k > j):
            step.decision, step.result = "run", None
    return plan


def _plan_resume(checkpoint, observed):
    """Return (plan, None), or (None, error) when observed is missing or invalid; nothing is sent."""
    observed = dict(observed)
    problems, steps = {"required": [], "invalid": []}, {}
    frame = {"action": checkpoint["kind"]}
    if checkpoint["kind"] == "workflow":
        frame["name"] = checkpoint["workflow"]
    plan = _plan_steps(
        (((None, i), str(i), c, checkpoint["progress"][i], {**frame, "index": i})
         for i, c in enumerate(checkpoint["commands"])),
        observed, problems, steps)
    for key in observed:
        step = steps.get(key) if isinstance(key, str) else None
        reason = ("no such step" if step is None
                  else "ok, never sent again" if step.record["status"] == "ok"
                  else "skipped, never started" if step.record["status"] == "skipped"
                  else f"a {step.cmd['action']} block: name the step inside it")
        problems["invalid"].append({"step": key, "reason": reason})
    if problems["invalid"]:
        return None, _action_error(
            "observed names steps that cannot take an observation", "observed_invalid", retryable=True,
            hint=('Nothing was sent. observed takes "applied" or "not_applied" for an unknown, held or failed '
                  'step, by its progress path ("2", "0.1.3" for a parallel sequence step).'),
            call=checkpoint["call"], steps=problems["invalid"])
    if problems["required"]:
        return None, _action_error(
            "Resume needs an observation for each step that may have taken effect", "observed_required",
            retryable=True,
            hint=('Nothing was sent. Check the page for each listed step, then resume with observed: '
                  '"not_applied" sends it again, "applied" marks it ok without sending it.'),
            call=checkpoint["call"], steps=problems["required"])
    return plan, None


def _claim_checkpoint(body):
    """Check a resume request and take its checkpoint out of the store while it runs.

    Returns (checkpoint, plan, None), or (None, None, (http status, error)); nothing is sent.
    """
    call = body.get("call")
    call = int(call) if isinstance(call, str) and call.isdigit() else call
    with _checkpoint_lock:
        _drop_expired_checkpoints()
        checkpoint = _checkpoints.get(call) if type(call) is int else None
        if checkpoint is None:
            return None, None, (404, _action_error(
                f"No checkpoint for call {call!r}", "checkpoint_not_found", retryable=False,
                hint=(f"It finished ok, expired ({RESUME_TTL_SECONDS // 60} minutes after the call), was one of "
                      f"more than {RESUME_MAX_CHECKPOINTS} newer checkpoints, is being resumed, stopped on an "
                      "internal error, or the bridge restarted. The checkpoint of a direct call held for the "
                      "user is kept by the MCP server that made the call, and lost when it restarts. Check "
                      "the page and continue by hand."),
                call=call))
        token = body.get("resume_token")
        if not isinstance(token, str) or not hmac.compare_digest(_resume_token_digest(token), checkpoint["token"]):
            return None, None, (403, _action_error(
                "resume_token does not match this call's checkpoint", "resume_token_invalid", retryable=False,
                hint="Nothing was sent. Pass the resume_token from the response that returned this call.",
                call=call))
        if checkpoint["kind"] == "workflow" and _workflow_digest(checkpoint["path"]) != checkpoint["digest"]:
            return None, None, (409, _action_error(
                f"Workflow '{checkpoint['workflow']}' changed since call {call}", "workflow_changed",
                retryable=False,
                hint="Nothing was sent. Its steps may differ now; check the page and run the workflow again.",
                call=call, workflow=checkpoint["workflow"]))
        observed = body.get("observed") or {}
        if not isinstance(observed, dict):
            return None, None, (400, _action_error(
                "observed must map step paths to applied or not_applied", "observed_invalid", retryable=True,
                hint="Nothing was sent.", call=call))
        plan, problem = _plan_resume(checkpoint, observed)
        if problem:
            return None, None, (400, problem)
        del _checkpoints[call]
    return checkpoint, plan, None


def _resumed_records(plan, parent):
    """Records of the steps a resumed container keeps or the caller reported applied.

    They are added when the container starts, so steps it does not reach still report ok. Each
    applied step is audited as not sent.
    """
    records = []
    for step in plan.values():
        if step.decision == "kept":
            record = step.record.copy_with(resumed="kept")
            record.result = step.result
            records.append(record)
        elif step.decision == "applied":
            params = {k: v for k, v in step.cmd.items() if k != "action"}
            token = _audit_parent.set({**parent, "path": [*parent["path"], step.frame]})
            try:
                _audit(_effective_action(step.cmd), {**params, "observed": "applied", "sent": False}, True, None, 0)
            finally:
                _audit_parent.reset(token)
            record = _StepRecord({k: v for k, v in step.record.items() if k != "sequences"},
                                 status="ok", resumed="applied")
            record.result = step.result
            records.append(record)
    return records


def _resume_pending_commands(step):
    """The commands a resumed step will send, nested ones included."""
    if step.decision == "run":
        return _nested_commands(step.cmd)
    if step.decision == "resume":
        return [c for child in step.children.values() for c in _resume_pending_commands(child)]
    return []


async def _refuse_unsafe_sequences(plan, owners, call):
    """Refuse each resumed parallel sequence whose tab was closed or is written by another sequence or call.

    The steps it would send fail with tab_closed, tab_owned or tab_claimed instead; none is sent.
    """
    pending = {}  # sequence -> (tabs its steps act on, tabs they write)
    for (sequence, _), step in sorted(plan.items()):
        acts, writes = pending.setdefault(sequence, (set(), set()))
        for cmd in _resume_pending_commands(step):
            action, tab_id = _effective_action(cmd), _explicit_tab_id(cmd.get("tabId"))
            if tab_id is not None and action not in _TABLESS_ACTIONS:
                acts.add(tab_id)
                if _claims_tab(action):
                    writes.add(tab_id)
    listed = None
    for sequence, (acts, writes) in sorted(pending.items()):
        hint = "Nothing in this sequence was sent; the other sequences resumed."
        error = None
        owned = sorted(t for t in writes if owners.get(t, sequence) != sequence)
        claimed = sorted((t, other) for other, other_writers, other_owners in _running_parallels.values()
                         if other != call for t in writes if t in other_writers or t in other_owners)
        if owned:
            error = _action_error(
                f"Sequence {sequence} was not resumed: tab {owned[0]} is written by sequence {owners[owned[0]]}",
                "tab_owned", retryable=True, hint=hint, sequence=sequence, tabId=owned[0], owner=owners[owned[0]])
        elif claimed:
            error = _action_error(
                f"Sequence {sequence} was not resumed: tab {claimed[0][0]} is written by call {claimed[0][1]}, "
                "which is in progress", "tab_claimed", retryable=True,
                hint=hint + " Resume again when that call has finished.",
                sequence=sequence, tabId=claimed[0][0], call=claimed[0][1])
        elif acts:
            if listed is None:
                listed = await send_to_extension("getTabs", {}, timeout=10)
                listed = listed if isinstance(listed, dict) else {"error": str(listed)}
            closed = sorted(acts - {t.get("id") for t in listed.get("tabs") or [] if isinstance(t, dict)})
            if listed.get("error"):
                error = {**listed, "error": f"Sequence {sequence} was not resumed: could not list tabs to check "
                                            f"them ({listed['error']})"}
            elif closed:
                error = _action_error(
                    f"Sequence {sequence} was not resumed: tab {closed[0]} was closed", "tab_closed",
                    retryable=True, hint=hint + " A closed tab is never replaced; redo its steps by hand.",
                    sequence=sequence, tabId=closed[0])
        if error is not None:
            for (s, _), step in plan.items():
                if s == sequence and step.decision in ("run", "resume"):
                    step.decision, step.error = "refused", error


async def _run_step(cmd, call, **frame):
    """Run a container's nested command; its audit entries carry the call id and the step's path.

    The step also adds a record to the enclosing container's progress (_container_steps). In a
    resumed container, a kept or applied step is not sent: its result comes from the plan.
    """
    plan = _resume_plan.get()
    resume = plan.get((frame.get("sequence"), frame.get("index"))) if plan is not None else None
    if resume is not None and resume.decision in _RESUME_KEPT:
        return resume.result  # _resumed_records added its record
    token = _audit_parent.set({**call, "path": [*call["path"], frame]})
    step = _step_record(cmd, **{k: v for k, v in frame.items() if k not in ("action", "name")})
    steps = _container_steps.get()
    if steps is not None:
        steps.append(step)
    nested = []
    steps_token = _container_steps.set(nested)
    plan_token = _resume_plan.set(resume.children if resume is not None else None)
    step_token = _running_step.set(step)
    result = _UNFINISHED
    try:
        if resume is not None and resume.decision == "refused":
            nested.extend(resume.record.nested)  # keep what it ran before for a later resume
            result = resume.error
        else:
            if resume is not None and resume.decision == "resume":
                nested.extend(_resumed_records(resume.children, _audit_parent.get()))
            result = await run_command(cmd)
            _note_container_tab(cmd, result)
        return result
    finally:
        _running_step.reset(step_token)
        _resume_plan.reset(plan_token)
        _container_steps.reset(steps_token)
        _audit_parent.reset(token)
        _finish_step(step, cmd, result, nested)


def _note_container_tab(cmd, result):
    """Record a tab a newTab step opened, or forget one a closeTab step closed, for newTabs."""
    new_tabs = _container_new_tabs.get()
    if new_tabs is None or not isinstance(result, dict) or result.get("error"):
        return
    action = _effective_action(cmd)
    if action == "newTab" and isinstance(result.get("tabId"), int):
        new_tabs.append(result["tabId"])
    elif action == "closeTab" and result.get("ok"):
        # A sequence's ${$N.tabId} reaches the step as digits.
        closed = _explicit_tab_id(cmd.get("tabId"))
        if closed in new_tabs:
            new_tabs.remove(closed)


async def _run_batch(commands, stop_on_warning, call, results):
    """Run a batch's commands in order, appending their results as they finish."""
    plan = _resume_plan.get()
    for i, cmd in enumerate(commands):
        r = await _run_step(cmd, call, action='batch', index=i)
        results.append(r)
        # Later commands may depend on a held one, so never run past it.
        if _is_held(r):
            r['_stopped'] = True
            break
        # Stop early if a command returned a warning/redirect and stopOnWarning is set; a resumed
        # batch does not stop again at a command it kept.
        kept = plan is not None and plan[(None, i)].decision in _RESUME_KEPT
        if stop_on_warning and not kept and isinstance(r, dict) and (r.get('warning') or r.get('error')):
            r['_stopped'] = True
            break


async def _run_workflow(name, commands, call, results):
    """Run a workflow's commands until one fails, appending their results as they finish."""
    for i, cmd in enumerate(commands):
        r = await _run_step(cmd, call, action='workflow', name=name, index=i)
        results.append(r)
        if isinstance(r, dict) and r.get('error'):
            break


async def run_command(cmd):
    """Execute a single batch command asynchronously.

    Inside a container step (_run_step) the command is audited like a direct call.
    """
    action = cmd.get('action', '')
    # Only a confirmed direct close approves closing a user tab (_take_user_tab_approval).
    params = {k: v for k, v in cmd.items() if k not in ('action', 'userTabApproved')}
    try:
        # Normalize find params: extension expects "query", users may send "selector"
        if action == 'find' and 'query' not in params and 'selector' in params:
            params['query'] = params.pop('selector')

        if action not in BATCH_ACTION_MAP and action not in CONTAINER_ACTIONS:
            return _unknown_action_error(action)
        effective_action = BATCH_ACTION_MAP.get(action, action)
        step_tool = tool_approvals.ACTION_TOOLS.get(effective_action)
        if _tool_needs_approval(step_tool):
            refused = await _ask_tool_in_browser(step_tool, json.dumps(params, default=str)[:500])
            if refused:
                return refused
        tab_err = _check_step_tab(effective_action, params)
        if tab_err:
            return tab_err
        if effective_action == "navigate":
            await _resolve_relative_url(params)
        policy_err = _check_policy(effective_action, params)
        if policy_err:
            return policy_err
        held = await _ask_before_act(effective_action, params, direct=False)
        if held:
            return held
        _invalidate_cache_for_action(effective_action)
    except Exception as e:
        return {'error': str(e)}
    if _audit_parent.get() is None:
        return await _execute_command(action, effective_action, params)
    audited = dict(params)
    t0 = time.time()
    try:
        result = await _execute_command(action, effective_action, params)
    except asyncio.CancelledError:
        _audit(effective_action, audited, False, 'cancelled', (time.time() - t0) * 1000)
        raise
    error = result.get('error') if isinstance(result, dict) else None
    ok = error is None and not (isinstance(result, dict) and result.get('ok') is False)
    _audit(effective_action, audited, ok, error, (time.time() - t0) * 1000)
    return result


def _condition_true(check):
    """Whether an if/while condition's executeJS reply is truthy."""
    return bool(check.get('result')) and check.get('result') not in ('false', '0', 'null', 'undefined', '')


def _dispatch_timeout(action, params, base=30):
    """WS timeout for an action: a wait's own timeout plus 5 s, else base plus any actionability wait."""
    if action in ('waitForUrl', 'waitForTitle', 'waitForElement'):
        return params.get('timeout', 10000) / 1000 + 5
    if action == 'waitForResult' or (action == 'newTab' and params.get('wait')):
        return params.get('timeout', 15000) / 1000 + 5
    return base + actionability_wait_seconds(action, params)


async def _run_parallel(params):
    """Run independent sequences with per-sequence tab ownership and resume plans."""
    sequences = params.get('sequences', [])
    writers = {}
    problem = _parallel_tab_problem(sequences, writers)
    if problem:
        return problem
    call = _audit_call()
    # A resumed parallel keeps the tab claims its sequences made before.
    plan = _resume_plan.get()
    owners = dict(plan.owners or {}) if plan is not None else {}
    if plan is not None:
        await _refuse_unsafe_sequences(plan, owners, call['call'])
    record = _running_step.get()
    if record is not None:
        record.owners = owners

    async def run_sequence(i, seq):
        _tab_owners.set((*_tab_owners.get(), (owners, i)))
        results = []
        for j, cmd in enumerate(seq):
            results.append(await _run_step(cmd, call, action='parallel', sequence=i, index=j))
            if _is_held(results[-1]):
                break  # later steps may depend on the held one
        return results

    _running_parallels[id(owners)] = (call['call'], writers, owners)
    try:
        return list(await asyncio.gather(*(run_sequence(i, seq) for i, seq in enumerate(sequences))))
    finally:
        del _running_parallels[id(owners)]


async def _run_retry(params):
    """Retry eligible failures without repeating held or non-retryable actions."""
    command = params.get('command') or {}
    attempts = max(1, int(params.get('maxAttempts', 3)))
    backoff_ms = int(params.get('backoffMs', 500))
    on_errors = params.get('onErrors')
    call = _audit_call()
    last = None
    for i in range(attempts):
        last = await _run_step(command, call, action='retry', attempt=i + 1)
        if not (isinstance(last, dict) and last.get('error')):
            return {'ok': True, 'attempts': i + 1, 'result': last}
        # Retrying cannot confirm a held action; only the caller can.
        if _is_held(last):
            return {'ok': False, 'attempts': i + 1, 'result': last, 'reason': 'confirmation required'}
        # Never blindly repeat a command that may already have taken effect.
        if last.get('retryable') is False:
            return {'ok': False, 'attempts': i + 1, 'result': last, 'reason': 'not retryable'}
        if on_errors and not any(substr in last.get('error', '') for substr in on_errors):
            return {'ok': False, 'attempts': i + 1, 'result': last, 'reason': 'error not in onErrors'}
        await asyncio.sleep((backoff_ms / 1000) * (2 ** i))
    return {'ok': False, 'attempts': attempts, 'result': last}


async def _run_if(params):
    """Evaluate the condition once; a failed evaluation runs neither branch."""
    check = await send_to_extension('executeJS', {
        'tabId': params.get('tabId'), 'code': params.get('condition') or '1'}, timeout=10)
    if check.get('error'):
        return check
    branch = 'then' if _condition_true(check) else 'else'
    call = _audit_call()
    results = [await _run_step(cmd, call, action='if', branch=branch, index=i)
               for i, cmd in enumerate(params.get(branch, []))]
    return {'branch': branch, 'condition': check.get('result'), 'results': results}


async def _run_while(params):
    """Run the body in order, retaining completed iterations when the condition fails."""
    condition = params.get('condition')
    tab_id = params.get('tabId')
    commands = params.get('do', [])
    max_iters = int(params.get('maxIterations', 20))
    call = _audit_call()
    results = []
    for i in range(max_iters):
        check = await send_to_extension('executeJS', {'tabId': tab_id, 'code': condition or '0'}, timeout=10)
        if check.get('error'):
            return {**check, 'iterations': i, 'results': results, 'stoppedBy': 'conditionError'}
        if not _condition_true(check):
            return {'iterations': i, 'results': results, 'stoppedBy': 'condition'}
        results.append([await _run_step(cmd, call, action='while', iteration=i, index=j)
                        for j, cmd in enumerate(commands)])
    return {'iterations': max_iters, 'results': results, 'stoppedBy': 'maxIterations'}


async def _run_try(params):
    """Stop the body at its first error and run the catch steps in order."""
    commands = params.get('do', [])
    catch = params.get('catch', [])
    call = _audit_call()
    try:
        results = []
        for i, cmd in enumerate(commands):
            result = await _run_step(cmd, call, action='try', block='do', index=i)
            results.append(result)
            if isinstance(result, dict) and result.get('error'):
                raise RuntimeError(result['error'])
        return {'ok': True, 'results': results}
    except Exception as e:
        caught = [await _run_step(cmd, call, action='try', block='catch', index=i)
                  for i, cmd in enumerate(catch)]
        return {'ok': False, 'error': str(e), 'catch_results': caught}


async def _run_sequence(params):
    """Substitute prior results into each step, stopping before any step after a held one."""
    commands = params.get('do', [])
    call = _audit_call()
    results = []
    for i, cmd in enumerate(commands):
        resolved = _substitute_vars(cmd, results)
        results.append(await _run_step(resolved, call, action='sequence', index=i))
        if _is_held(results[-1]):
            break
    return {'results': results}


_CONTROL_FLOW_HANDLERS = {
    'parallel': _run_parallel,
    'retry': _run_retry,
    'if': _run_if,
    'while': _run_while,
    'try': _run_try,
    'sequence': _run_sequence,
}


async def _execute_command(action, effective_action, params):
    """Dispatch a batch command that passed policy and ask-before-act checks."""
    try:
        # Simple forwarding actions (the majority)
        if action in BATCH_ACTION_MAP:
            if 'expect' in params:
                remember = dict(params)
                spec, problem = _parse_expect(effective_action, params.pop('expect'))
                if problem:
                    return {'error': problem}
                return await _send_with_expectation(
                    effective_action, params, spec,
                    timeout=30 + actionability_wait_seconds(effective_action, params), remember=remember)
            if effective_action in ('waitForUrl', 'waitForTitle') or (
                    effective_action == 'newTab' and params.get('wait')):
                return await send_to_extension(effective_action, params,
                                               timeout=_dispatch_timeout(effective_action, params))
            wait_s = actionability_wait_seconds(effective_action, params)
            if wait_s:
                return await send_to_extension(effective_action, params, timeout=30 + wait_s)
            return await send_to_extension(effective_action, params)

        # Actions with custom logic
        if action == 'screenshot':
            r = await send_to_extension('screenshot', params)
            if 'dataUrl' in r:
                os.makedirs(SCREENSHOT_DIR, exist_ok=True)
                img = base64.b64decode(r['dataUrl'].split(',')[1])
                ts = datetime.now().strftime('%Y%m%d_%H%M%S')
                fp = os.path.join(SCREENSHOT_DIR, f'kitsune_{ts}.png')
                with open(fp, 'wb') as f2: f2.write(img)
                return {'saved_to': fp}
            return r
        elif action == 'waitForElement':
            return await _poll_page_wait(action, params)
        elif action == 'waitForResult':
            return await send_to_extension(action, params, timeout=_dispatch_timeout(action, params))
        elif action == 'trustedClick':
            return await trusted_click(params)
        elif action == 'sleep':
            await asyncio.sleep(params.get('ms', 1000) / 1000)
            return {'ok': True}
        elif action == 'broadcast':
            return await _broadcast_async(params.get('tabIds', []), params.get('command', {}))
        elif action == 'syncBarrier':
            return await _sync_barrier_async(
                params.get('tabIds', []),
                params.get('predicate', '1'),
                timeout=params.get('timeout', 30000),
                poll_interval=params.get('pollInterval', 300),
            )
        handler = _CONTROL_FLOW_HANDLERS.get(action)
        if handler is not None:
            return await handler(params)
        return {'error': f'Unknown batch action: {action}'}
    except Exception as e:
        return {'error': str(e)}


class _ClientActivity:
    """HTTP requests in flight and when the bridge last had one, for idle shutdown."""

    def __init__(self):
        self._lock = Lock()
        self._in_flight = 0
        self._last = time.monotonic()

    def begin(self):
        with self._lock:
            self._in_flight += 1
            self._last = time.monotonic()

    def end(self):
        with self._lock:
            self._in_flight -= 1
            self._last = time.monotonic()

    def touch(self):
        with self._lock:
            self._last = time.monotonic()

    def in_flight(self):
        with self._lock:
            return self._in_flight

    def idle_seconds(self):
        with self._lock:
            return 0.0 if self._in_flight else time.monotonic() - self._last


_client_activity = _ClientActivity()


class BridgeHTTPServer(ThreadingHTTPServer):
    """Counts each request from accept until its handler thread ends.

    process_request runs in the serve_forever thread, so once shutdown() returns
    every accepted request is already counted and an idle shutdown can drain it.
    """

    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def process_request(self, request, client_address):
        _client_activity.begin()
        try:
            super().process_request(request, client_address)
        except BaseException:
            _client_activity.end()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            _client_activity.end()


class BridgeHandler(BaseHTTPRequestHandler):
    body_read = False
    body_limit = None

    def canonical_path(self):
        path = self.path.split("?", 1)[0]
        return _API_ALIASES.get(path, path)

    def authorized(self):
        """Check Host (DNS rebinding) and bearer token. Sends the error itself.

        A request that skips or fails the token check keeps body_limit (see drain_body).
        """
        self.body_limit = UNAUTHENTICATED_BODY_LIMIT
        if self.headers.get("Host", "") not in ALLOWED_HOSTS:
            self.refuse(403, {"error": "Host not allowed"})
            return False
        if self.command == "GET" and self.canonical_path() in UNAUTHENTICATED_GET_PATHS:
            return True
        auth = self.headers.get("Authorization", "")
        supplied = auth[len("Bearer "):] if auth.startswith("Bearer ") else ""
        if not hmac.compare_digest(supplied.encode(), AUTH_TOKEN.encode()):
            self.refuse(401, {"error": f"Missing or invalid token (see {TOKEN_FILE})"})
            return False
        self.body_limit = None
        return True

    def _dispatch(self, routes):
        path = self.canonical_path()
        try:
            permissions = [value for key, value in self.headers.items() if key.lower() == USER_TABS_HEADER.lower()]
            if len(permissions) > 1:
                raise ValueError(f"{USER_TABS_HEADER} must occur at most once")
            permission = user_tabs(permissions[0] if permissions else None)
        except ValueError as exc:
            self.refuse(400, {"error": str(exc), "code": "invalid_user_tabs", "retryable": False})
            return
        writable = _user_tabs_writable.set(permission == "writable")
        direct_hold = _direct_hold.set({"call": None})
        approver = self.headers.get(APPROVER_HEADER) or ""
        approval = _request_approval.set({
            "approver": hashlib.sha256(approver.encode()).hexdigest() if approver else None,
            "claim": self.headers.get(APPROVAL_HEADER) == "elicitation", "via": None})
        called = self.headers.get(GATEWAY_TOOL_HEADER) or ""
        gateway = _gateway_tool.set(called if _TOOL_NAME.fullmatch(called) else None)
        client = self.headers.get(CLIENT_HEADER) or ""
        client_token = _client_id.set(client if _CLIENT_ID.fullmatch(client) else None)
        owner = self.headers.get(OWNER_HEADER) or ""
        owner_token = _owner_id.set(owner if _CLIENT_ID.fullmatch(owner) else None)
        secret = self.headers.get(SESSION_HEADER) or ""
        session_id = hashlib.sha256(secret.encode()).hexdigest() if secret else None
        with _handoff_sessions_lock:
            identity = _handoff_sessions.get(session_id)
        if identity and (identity["client"] != _client_id.get() or identity["ownerId"] != _owner_id.get()):
            identity = None
        handoff_token = _handoff_identity.set(identity)
        checks = _checks_approvals.set(bool(self.headers.get(APPROVER_HEADER)))
        call = self.headers.get(CALL_HEADER) or ""
        call_token = _call_id.set(call if _CLIENT_ID.fullmatch(call) else None)
        script = _script_request.set(self.headers.get(TOOL_HEADER) == tool_approvals.SCRIPT_TOOL)
        try:
            header_tool = self.headers.get(TOOL_HEADER) or ""
            tool = tool_approvals.request_tool(path, header_tool if _TOOL_NAME.fullmatch(header_tool) else None)
            if path in routes and _tool_needs_approval(tool):
                self.refuse(403, _tool_approval_error(tool))
                return
            handler = routes.get(path)
            if handler:
                handler()
                self.drain_body()  # the body of a handler that answered without reading it
            else:
                self.refuse(404, {"error": "Not found"})
        finally:
            _script_request.reset(script)
            _call_id.reset(call_token)
            _checks_approvals.reset(checks)
            _handoff_identity.reset(handoff_token)
            _owner_id.reset(owner_token)
            _client_id.reset(client_token)
            _gateway_tool.reset(gateway)
            _request_approval.reset(approval)
            _direct_hold.reset(direct_hold)
            _user_tabs_writable.reset(writable)

    def do_GET(self):
        if not self.authorized():
            return
        routes = {
            "/": self.handle_status,
            "/api/status": self.handle_status,
            "/api/handoff-session": self.handle_handoff_session,
            "/api/screenshot": self.handle_screenshot,
            "/api/page-info": self.handle_page_info,
            "/api/page-text": self.handle_page_text,
            "/api/tabs": self.handle_tabs,
            "/api/dom": self.handle_dom,
            "/api/snapshot": self.handle_snapshot,
            "/api/forms": self.handle_forms,
            "/api/version": self.handle_version,
            "/api/workflows": self.handle_list_workflows,
            # Read-only routes also reachable via GET
            "/api/health": self.handle_health,
            "/api/logs": self.handle_logs,
            "/api/audit": self.handle_audit,
            "/api/scheduler": self.handle_scheduler,
            "/api/get-policy": self.handle_get_policy,
            "/api/list-sessions": self.handle_list_sessions,
            "/api/list-tags": self.handle_list_tags,
            "/view": self.handle_view,
        }
        
        self._dispatch(routes)
    
    def do_POST(self):
        if not self.authorized():
            return
        routes = {
            "/api/mcp-activity": lambda: self.send_json(200, self.run_async(_record_mcp_activity())),
            "/api/shutdown": self.handle_shutdown,
            "/api/click": self.handle_click,
            "/api/trusted-click": self.handle_trusted_click,
            "/api/trusted-type": self.handle_trusted_type,
            "/api/trusted-press-key": self.handle_trusted_press_key,
            "/api/trusted-drag": self.handle_trusted_drag,
            "/api/type": self.handle_type,
            "/api/set-editable-content": self.handle_set_editable_content,
            "/api/scroll": self.handle_scroll,
            "/api/hover": self.handle_hover,
            "/api/fill": self.handle_fill,
            "/api/upload-file": self.handle_upload_file,
            "/api/navigate": self.handle_navigate,
            "/api/find": self.handle_find,
            "/api/tab-write-check": self.handle_tab_write_check,
            "/api/js": self.handle_js,
            "/api/highlight": self.handle_highlight,
            "/api/clear-highlight": self.handle_clear_highlight,
            "/api/close-tab": self.handle_close_tab,
            "/api/request-tab": self.handle_request_tab,
            "/api/tool-approval": self.handle_tool_approval,
            "/api/switch-tab": self.handle_switch_tab,
            "/api/new-tab": self.handle_new_tab,
            "/api/wait-for-element": self.handle_wait_for_element,
            "/api/wait-for-text": self.handle_wait_for_text,
            "/api/handle-dialog": lambda: self._forward("handleDialog"),
            "/api/screenshot": self.handle_screenshot,
            "/api/wait-for-result": self.handle_wait_for_result,
            "/api/page-text-by-tab-id": self.handle_page_text_by_tab_id,
            "/api/batch": self.handle_batch,
            "/api/cache": self.handle_cache,
            "/api/workflow": self.handle_workflow,
            "/api/resume": self.handle_resume,
            "/api/ask-user": lambda: self.send_json(200, self.run_async(_agent_request(self.read_body()))),
            "/api/needs-user": lambda: self.send_json(200, self.run_async(_tab_needs_user(self.read_body()))),
            # A fill waits for the page its submit loads, and for the OS keyboard where the page needs it.
            "/api/credentials": lambda: self.send_json(
                200, self.run_async(_credentials(self.read_body()), timeout=150)),
            # GET endpoints also accepted as POST so callers can supply
            # a tabId in the body to target a non-active tab.
            "/api/page-info": self.handle_page_info,
            "/api/page-text": self.handle_page_text,
            "/api/tabs": self.handle_tabs,
            "/api/forms": self.handle_forms,
            "/api/dom": self.handle_dom,
            "/api/snapshot": self.handle_snapshot,
            # Parallel multi-tab work
            "/api/wake-tab": self.handle_wake_tab,
            "/api/keep-alive": self.handle_keep_alive,
            "/api/keep-alive-stop": self.handle_keep_alive_stop,
            "/api/reload-extension": self.handle_reload_extension,
            # Generic passthrough handlers (forward body to extension action)
            "/api/query": lambda: self._forward("query"),
            "/api/html": lambda: self._forward("getHTML"),
            "/api/links": lambda: self._forward("getLinks"),
            "/api/images": lambda: self._forward("getImages"),
            "/api/meta": lambda: self._forward("getMeta"),
            "/api/structured-data": lambda: self._forward("getStructuredData"),
            "/api/bounds": lambda: self._forward("getBounds"),
            "/api/computed-style": lambda: self._forward("getComputedStyle"),
            "/api/readability": lambda: self._forward("getReadability"),
            "/api/markdown": lambda: self._forward("getMarkdown"),
            "/api/select-option": lambda: self._forward("selectOption"),
            "/api/check": lambda: self._forward("checkBox"),
            "/api/focus": lambda: self._forward("focusElement"),
            "/api/blur": lambda: self._forward("blurElement"),
            "/api/keypress": lambda: self._forward("keypress"),
            "/api/double-click": lambda: self._forward("doubleClick"),
            "/api/submit-form": lambda: self._forward("submitForm"),
            "/api/form-fill": lambda: self._forward("formFill"),
            "/api/drag": lambda: self._forward("drag"),
            "/api/wait-for-url": lambda: self._forward_wait("waitForUrl", 20),
            "/api/wait-for-title": lambda: self._forward_wait("waitForTitle", 20),
            "/api/wait-for-network-idle": lambda: self._forward_wait("waitForNetworkIdle", 30),
            "/api/capture-network": lambda: self._forward("captureNetwork"),
            "/api/watch-console": lambda: self._forward("watchConsole"),
            "/api/console-logs": lambda: self._forward("consoleLogs"),
            "/api/storage": lambda: self._forward("storageOp"),
            "/api/iframes": lambda: self._forward("getIframes"),
            "/api/explain-selector": lambda: self._forward("explainSelector"),
            "/api/full-page-metrics": lambda: self._forward("fullPageMetrics"),
            "/api/pin-tab": lambda: self._forward("pinTab"),
            "/api/mute-tab": lambda: self._forward("muteTab"),
            "/api/duplicate-tab": lambda: self._forward("duplicateTab"),
            "/api/reload-tab": lambda: self._forward("reloadTabBrowser"),
            "/api/back": lambda: self._send_navigation("goBack", self.read_body(), timeout=15),
            "/api/forward": lambda: self._send_navigation("goForward", self.read_body(), timeout=15),
            "/api/get-zoom": lambda: self._forward("getZoom"),
            "/api/set-zoom": lambda: self._forward("setZoom"),
            "/api/windows": lambda: self._forward("getWindows"),
            "/api/create-window": lambda: self._forward("createWindow"),
            "/api/close-window": lambda: self._with_user_tab_approval("closeWindow", timeout=15),
            "/api/focus-window": lambda: self._forward("focusWindow"),
            "/api/resize-window": lambda: self._forward("resizeWindow"),
            "/api/move-tab": lambda: self._forward("moveTab"),
            "/api/detach-tab": lambda: self._forward("detachTab"),
            # Up to 60 stitched captures, 600 ms apart on Chrome; under the clients' 45 s, so they get the error.
            "/api/element-screenshot": lambda: self._forward("elementScreenshot", default_timeout=40),
            "/api/full-page-screenshot": lambda: self._forward("fullPageScreenshot", default_timeout=60),
            "/api/cookies": lambda: self._forward("cookies"),
            "/api/clipboard": lambda: self._forward("clipboard"),
            "/api/downloads": lambda: self._forward("downloads"),
            "/api/clear-browsing-data": lambda: self._forward("clearBrowsingData", default_timeout=60),
            "/api/intercept": lambda: self._forward("intercept"),
            "/api/click-and-wait-navigation": lambda: self._forward("clickAndWaitNavigation", default_timeout=20),
            # Bridge-only orchestration
            "/api/broadcast": self.handle_broadcast,
            "/api/sync-barrier": self.handle_sync_barrier,
            "/api/retry": self.handle_retry,
            "/api/tag-tab": self.handle_tag_tab,
            "/api/resolve-tag": self.handle_resolve_tag,
            "/api/list-tags": self.handle_list_tags,
            "/api/untag-tab": self.handle_untag_tab,
            "/api/tab-pool": self.handle_tab_pool,
            "/api/pool-acquire": self.handle_pool_acquire,
            "/api/pool-release": self.handle_pool_release,
            "/api/save-session": self.handle_save_session,
            "/api/load-session": self.handle_load_session,
            "/api/list-sessions": self.handle_list_sessions,
            "/api/delete-session": self.handle_delete_session,
            "/api/health": self.handle_health,
            "/api/logs": self.handle_logs,
            "/api/audit": self.handle_audit,
            "/api/scheduler": self.handle_scheduler,
            "/api/set-policy": self.handle_set_policy,
            "/api/get-policy": self.handle_get_policy,
            # History and bookmark lookup (#140)
            "/api/history-search": lambda: self.handle_history_lookup("historySearch"),
            "/api/history-visits": lambda: self.handle_history_lookup("historyVisits"),
            "/api/bookmarks-search": lambda: self.handle_history_lookup("bookmarksSearch"),
        }

        self._dispatch(routes)
    
    # ── GET Handlers ──
    
    def handle_status(self):
        result = {
            "status": "running",
            "extension_connected": extension_ws is not None,
            "extension_version": extension_info.get("version"),
            "extension_build": extension_info.get("build"),
            "port": HTTP_PORT,
            "ws_port": WS_PORT,
            "screenshot_dir": SCREENSHOT_DIR,
            "bridge_version": BRIDGE_VERSION,
            "build": BRIDGE_BUILD,
            "extension_generation": extension_ws_generation,
            "scheduler": _scheduler_snapshot(),
            "keep_alive_tabs": _active_keep_alive_tabs(),
            "diagnosis": _connection_diagnosis(),
            "zen": zen_spaces.summary(),
        }
        if parse_qs(urlsplit(self.path).query).get("diagnostics") == ["true"]:
            socket, generation, info = extension_ws, extension_ws_generation, extension_info
            runtime = info.get("runtime")
            if socket is None:
                diagnostic = browser_diagnostics.unknown("extension_disconnected")
            else:
                diagnostic = browser_diagnostics.diagnose(
                    runtime, getattr(socket, "local_address", None), getattr(socket, "remote_address", None))
                if (socket is not extension_ws or generation != extension_ws_generation
                        or info is not extension_info or runtime is not extension_info.get("runtime")):
                    diagnostic = browser_diagnostics.unknown("connection_changed")
            result["browser_diagnostics"] = diagnostic
        self.send_json(200, result)
    
    def handle_shutdown(self):
        assert loop is not None and shutdown_event is not None
        self.send_json(200, {"status": "stopping"})
        loop.call_soon_threadsafe(shutdown_event.set)

    def handle_screenshot(self):
        body = self.read_body() if self.command == "POST" else {}
        result = self.run_async(send_to_extension("screenshot", body))
        if "error" in result:
            self.send_json(500, result)
            return
        
        # Save screenshot to file
        if result.get("dataUrl") and self.command == "GET":
            os.makedirs(SCREENSHOT_DIR, exist_ok=True)
            filename = f"kitsune_{datetime.now().strftime('%Y%m%d_%H%M%S')}.png"
            filepath = os.path.join(SCREENSHOT_DIR, filename)
            
            # Strip data URL prefix
            b64 = result["dataUrl"].split(",", 1)[1] if "," in result["dataUrl"] else result["dataUrl"]
            with open(filepath, "wb") as f:
                f.write(base64.b64decode(b64))
            
            result["saved_to"] = filepath
            result["filename"] = filename
            # Don't send the full base64 back over HTTP (too large)
            del result["dataUrl"]
        
        self.send_json(200, result)
    
    def handle_page_info(self):
        params = self._tab_params()
        # Dialogs may occur independently of bridge commands; never cache this history.
        result = self.run_async(send_to_extension("getPageInfo", params))
        self.send_json(200, result)

    def handle_page_text(self):
        body = self.read_body() if self.command == 'POST' else {}
        params = {'tabId': body['tabId']} if body.get('tabId') is not None else {}
        # The Python API's reads are not model-visible, so it asks for the whole page (#630).
        if body.get('full') is True:
            params['full'] = True
        # #683: the Python API's first read after a page looked like it was still rendering checks it again.
        if body.get('renderingCheck') is True:
            params['renderingCheck'] = True
        key = _cache_key("getPageText", params)
        cached = _cache_get(key)
        if cached:
            self.send_json(200, {**cached, "_cached": True})
            return
        result = self.run_async(send_to_extension("getPageText", params))
        if "error" not in result:
            _cache_set(key, result)
        self.send_json(200, result)

    def handle_tabs(self):
        # A POST of {"mine": true} lists only the caller's own tabs (#325).
        body = self.read_body()
        own_only = isinstance(body, dict) and body.get("mine") is True
        # Zen's tabs.query lists the active space only, so an inventory that asks for no more would
        # hide the tabs the agent put in another space: the tab it just opened would read as gone.
        # Hidden tabs come back after the visible ones with no index, so positions stay valid.
        result = self.run_async(send_to_extension("getTabs", {"includeHidden": True}))
        self.send_json(200, _with_own_tabs(result, own_only))

    def _dom_scope(self, keys):
        """The POST body's non-null keys among keys; None after refusing an invalid maxDepth."""
        body = self.read_body() if self.command == 'POST' else {}
        max_depth = body.get('maxDepth')
        if max_depth is not None and (type(max_depth) is not int or max_depth < 0):
            self.send_json(200, {"error": "max_depth must be a non-negative integer"})
            return None
        return {key: body[key] for key in keys if body.get(key) is not None}

    def handle_dom(self):
        params = self._dom_scope(('tabId', 'selector', 'ref', 'maxDepth'))
        if params is None:
            return
        params["depth"] = params.pop("maxDepth", 6)
        result = self.run_async(send_to_extension("getAccessibilityTree", params))
        self.send_json(200, result)

    def handle_snapshot(self):
        params = self._dom_scope(('tabId', 'selector', 'ref', 'maxDepth', 'text', 'boxes', 'maxChars', 'collapse',
                                  'sinceObservation', 'skipUnchanged', 'renderingCheck'))
        if params is None:
            return
        max_chars = params.get('maxChars')
        if max_chars is not None and (isinstance(max_chars, bool) or not isinstance(max_chars, (int, float))
                                      or not math.isfinite(max_chars) or max_chars < 0):
            self.send_json(200, {"error": "maxChars must be a finite non-negative number"})
            return
        if type(params.get('collapse', True)) is not bool:
            self.send_json(200, {"error": "collapse must be a boolean"})
            return
        result = self.run_async(send_to_extension("getSnapshot", params))
        self.send_json(200, result)

    def handle_forms(self):
        body = self.read_body() if self.command == 'POST' else {}
        params = {'tabId': body['tabId']} if body.get('tabId') is not None else {}
        # The Python API's reads are not model-visible, so it asks for whole values (#650).
        if body.get('full') is True:
            params['full'] = True
        if body.get('renderingCheck') is True:  # #683, as for page text
            params['renderingCheck'] = True
        result = self.run_async(send_to_extension("getFormFields", params))
        self.send_json(200, result)

    def handle_version(self):
        info = {
            "bridge": BRIDGE_VERSION,
            "api": API_VERSION,
            "extension_connected": extension_ws is not None,
            "extension_version": extension_info.get("version"),
            "extension_build": extension_info.get("build"),
        }
        if extension_ws:
            try:
                result = self.run_async(send_to_extension("ping"), timeout=5)
                info["extension"] = result.get("version", "unknown")
            except Exception:
                info["extension"] = "unreachable"
        else:
            info["extension"] = "not connected"
        self.send_json(200, info)

    def handle_list_workflows(self):
        self.send_json(200, {"workflows": _workflow_names(), "directory": WORKFLOW_DIR})

    # ── POST Handlers ──

    def _held(self, action, body):
        """Apply ask-before-act to a direct call; send the held error and return True if held."""
        if not _ask_enabled() and action not in _PREPARED_TAB_WRITES:
            body.pop("confirmToken", None)
            return False
        held = self.run_async(_ask_before_act(action, body, direct=True))
        if held:
            self.send_json(403, held)
        return bool(held)

    def _admitted(self, action, body):
        """Apply policy and ask-before-act to a direct write; send the refusal and return False if refused."""
        policy_err = _check_policy(action, body)
        if policy_err:
            self.send_json(403, policy_err)
            return False
        if self._held(action, body):
            return False
        _invalidate_cache_for_action(action)
        return True

    def _run_admitted(self, action, body, coro, timeout=35):
        """Run an admitted direct call's coroutine, audit it, and send its result."""
        t0 = time.time()
        try:
            result = self.run_async(coro, timeout=timeout)
        except concurrent.futures.TimeoutError:
            result = _timeout_error(action, timeout)
        except Exception as e:
            result = {"error": str(e)}
        error = result.get("error") if isinstance(result, dict) else None
        _audit(action, body, isinstance(result, dict) and not error, error, (time.time() - t0) * 1000)
        self.send_json(200, result)

    def _send_extension_action(self, action, body, timeout=35, on_result=None):
        policy_err = _check_policy(action, body)
        if policy_err:
            self.send_json(403, policy_err)
            return
        spec = None
        if 'expect' in body:
            spec, problem = _parse_expect(action, body['expect'])
            if problem:
                self.send_json(200, {"error": problem})
                return
        if self._held(action, body):
            return
        _invalidate_cache_for_action(action)
        t0 = time.time()
        try:
            timeout = _dispatch_timeout(action, body, timeout)
            if spec is None:
                result = self.run_async(send_to_extension(action, body, timeout=timeout), timeout=timeout + 5)
            else:
                params = {k: v for k, v in body.items() if k != 'expect'}
                result = self.run_async(_send_with_expectation(action, params, spec, timeout=timeout,
                                                               remember=dict(body)),
                                        timeout=timeout + _outcome_budget_seconds(spec))
        except Exception as e:
            result = {"error": str(e)}
        if on_result is not None:
            result = on_result(result)
        _audit(
            action,
            body,
            isinstance(result, dict) and not result.get("error"),
            result.get("error") if isinstance(result, dict) else None,
            (time.time() - t0) * 1000,
        )
        self.send_json(200, result)
    
    def handle_upload_file(self):
        body = self.read_body()
        if not self._admitted("uploadFile", body):
            return
        t0 = time.time()
        try:
            result = self.run_async(_upload_files_async(body), timeout=float(body.get("timeout", 300)))
        except Exception as e:
            result = {"error": str(e)}
        ok = isinstance(result, dict) and not result.get("error")
        _audit("uploadFile", body, ok, None if ok else (result or {}).get("error"), (time.time() - t0) * 1000)
        self.send_json(200, result)

    def handle_click(self):
        self._send_extension_action("click", self.read_body())

    def handle_trusted_click(self):
        body = self.read_body()
        if self._admitted("trustedClick", body):
            self._run_admitted("trustedClick", body, trusted_click(body))

    def handle_trusted_type(self):
        body = self.read_body()
        if self._admitted("trustedType", body):
            self._run_admitted("trustedType", body, trusted_type(body), timeout=_trusted_keys_timeout(body))

    def handle_trusted_press_key(self):
        body = self.read_body()
        if self._admitted("trustedPressKey", body):
            self._run_admitted("trustedPressKey", body, trusted_press_key(body))

    def handle_trusted_drag(self):
        body = self.read_body()
        if self._admitted("trustedDrag", body):
            self._run_admitted("trustedDrag", body, trusted_drag(body))
    
    def handle_type(self):
        self._send_extension_action("type", self.read_body())

    def handle_set_editable_content(self):
        self._send_extension_action("setEditableContent", self.read_body())
    
    def handle_scroll(self):
        self._send_extension_action("scroll", self.read_body())
    
    def handle_hover(self):
        self._send_extension_action("hover", self.read_body())
    
    def handle_fill(self):
        self._send_extension_action("fill", self.read_body())
    
    def handle_navigate(self):
        body = self.read_body()
        if _is_relative_url(body.get("url")):
            self.run_async(_resolve_relative_url(body))
        self._send_navigation("navigate", _wrap_image_url(body))

    def _send_navigation(self, action, body, timeout=35):
        # Only the bridge sets userTabApproved (on a close the user approved); a caller's never reaches the extension.
        body.pop("userTabApproved", None)
        self._send_extension_action(action, body, timeout=timeout)

    def handle_view(self):
        """Local wrapper page for bare image URLs (see _wrap_image_url)."""
        import html as _html
        src = parse_qs(urlsplit(self.path).query).get("src", [""])[0]
        page = ("<!doctype html><html><head><meta charset='utf-8'><title>Kitsune view</title></head>"
                "<body style='margin:0;background:#111'><img id='zlimg' src=\"" + _html.escape(src, quote=True) +
                "\" style='display:block;max-width:100%'></body></html>")
        data = page.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    
    def handle_tab_write_check(self):
        body = self.read_body()
        result = self.run_async(_tab_write_refusal(body.get("writeAction"), body))
        self.send_json(200, result or {"ok": True})

    def handle_find(self):
        body = self.read_body()
        # Extension expects "query", users may send "selector"
        if 'query' not in body and 'selector' in body:
            body['query'] = body.pop('selector')
        result = self.run_async(send_to_extension("find", body))
        self.send_json(200, result)
    
    def handle_js(self):
        body = self.read_body()
        if body.get("full"):
            if self._admitted("executeJS", body):
                self._run_admitted("executeJS", body, _js_full_async(body), timeout=float(body.get("timeout", 180)))
            return
        self._send_extension_action("executeJS", body)
    
    def handle_highlight(self):
        self._send_extension_action("highlight", self.read_body())

    def handle_clear_highlight(self):
        self._send_extension_action("clearHighlight", {})

    def handle_request_tab(self):
        body = self.read_body()
        if _handoff_identity.get() is None:
            self.send_json(403, {"error": "A live handoff session is required", "code": "session_required"})
            return
        if problem := _check_policy("requestTab", body):
            self.send_json(403, problem)
            return
        # This action has its own approval. Generic ask-before-act must not preempt it.
        # wait: the MCP server waits for the popup's answer, until the request's token expires (#494).
        timeout = HANDOFF_WAIT_SECONDS if body.get("wait") is True else 40
        self.send_json(200, self.run_async(send_to_extension("requestTab", {
            key: body[key] for key in ("tabId", "reason", "confirmToken", "together", "wait", "decision") if key in body
        }, timeout=timeout), timeout=timeout + 5))

    def handle_tool_approval(self):
        """An MCP server asks the user to allow a tool (#525). Without confirmToken: {ok, required: false}
        when no approval is needed, else the extension's answer; together returns a confirm token at once
        for the server, which asks in the client's prompt too and then waits (wait) or answers (decision)."""
        body = self.read_body()
        tool = body.get("tool")
        if not isinstance(tool, str) or not _TOOL_NAME_PATTERN.fullmatch(tool):
            self.send_json(400, {"error": "tool must be a tool name", "code": "invalid_argument", "retryable": False})
            return
        if "confirmToken" not in body and not _tool_needs_approval(tool):
            self.send_json(200, {"ok": True, "required": False})
            return
        params = {key: body[key] for key in ("confirmToken", "wait", "decision", "together") if key in body}
        params.update(tool=tool, summary=str(body.get("summary") or "")[:500], clientName=_approval_client_name(),
                      clientId=_client_id.get())
        timeout = HANDOFF_WAIT_SECONDS if body.get("wait") is True or not body.get("together") else 40
        result = self.run_async(_send_to_extension_raw("toolApproval", params, timeout=timeout), timeout=timeout + 5)
        _record_tool_approval(tool, result)
        self.send_json(200, result)

    def handle_handoff_session(self):
        secret = self.headers.get(SESSION_HEADER) or ""
        if not _re.fullmatch(r"[a-f0-9]{64}", secret) or not _client_id.get() or not _owner_id.get():
            self.send_json(400, {"error": "Invalid handoff session identity"})
            return
        session_id = hashlib.sha256(secret.encode()).hexdigest()
        identity = {"connection": self.connection, "sessionId": session_id, "client": _client_id.get(), "ownerId": _owner_id.get(),
                    "clientName": unquote(self.headers.get(CLIENT_NAME_HEADER) or _owner_id.get())[:200]}
        with _handoff_sessions_lock:
            if session_id in _handoff_sessions or len(_handoff_sessions) >= 64:
                self.send_json(409, {"error": "Handoff session already open or limit reached"})
                return
            _handoff_sessions[session_id] = identity
        token = _handoff_identity.set(identity)
        lifecycle = _handoff_lifecycle.set(True)
        try:
            result = self.run_async(_send_to_extension_raw("openHandoffSession"), timeout=10)
            if not result.get("ok"):
                self.send_json(503, result)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.flush()
            # A dedicated authenticated connection: no requests or data follow the headers.
            # EOF (including abrupt process exit) revokes grants; no timer lease can renew one.
            self.connection.recv(1)
        finally:
            with _handoff_sessions_lock:
                _handoff_sessions.pop(session_id, None)
            try:
                self.run_async(_send_to_extension_raw("endHandoffSession"), timeout=10)
            except Exception:
                pass  # Extension transport loss also clears every ephemeral grant.
            _handoff_lifecycle.reset(lifecycle)
            _handoff_identity.reset(token)
            self.close_connection = True

    def handle_close_tab(self):
        # With force, the extension disarms beforeunload once it has agreed to close the tab.
        self._with_user_tab_approval("closeTab")

    def _with_user_tab_approval(self, action, timeout=35):
        body = self.read_body()
        body.pop("userTabApproved", None)
        rejected = _take_user_tab_approval(action, body)
        self._send_extension_action(action, body, timeout=timeout,
                                    on_result=lambda result: _offer_user_tab_approval(action, body, result, rejected))

    def handle_switch_tab(self):
        self._send_extension_action("switchTab", self.read_body())

    def handle_new_tab(self):
        body = self.read_body()
        space = body.pop("space", None)
        if space:
            refusal = place_in_space(body, space)
            if refusal:
                self.send_json(*refusal)
                return
        self._send_extension_action("newTab", _wrap_image_url(body))


    def handle_wait_for_element(self):
        body = self.read_body()
        result = self.run_async(_poll_page_wait("waitForElement", body))
        self.send_json(200, _coded_wait_timeout(result))

    def handle_wait_for_text(self):
        body = self.read_body()
        timeout_ms = body.get("timeout", 10000)
        if not isinstance(timeout_ms, (int, float)) or timeout_ms < 0:
            self.send_json(400, {"error": "timeout must be non-negative milliseconds"})
            return
        timeout_s = timeout_ms / 1000 + 5
        result = self.run_async(_poll_page_wait("waitForText", body), timeout=timeout_s + 1)
        self.send_json(200, _coded_wait_timeout(result))

    def handle_wait_for_result(self):
        self._forward_wait("waitForResult", 35)

    def handle_page_text_by_tab_id(self):
        body = self.read_body()
        result = self.run_async(send_to_extension("getPageTextFromTab", body))
        self.send_json(200, result)

    def handle_wake_tab(self):
        self._send_extension_action("wakeTab", self.read_body(), timeout=20)

    def handle_keep_alive(self):
        body = self.read_body()
        tab_ids = body.get("tabIds", []) or []
        try:
            interval = max(10, int(body.get("intervalSeconds", 60)))
        except (TypeError, ValueError):
            interval = 60
        started = self.run_async(_start_keep_alive_async(tab_ids, interval))
        self.send_json(200, {
            "ok": True,
            "keeping_alive": started,
            "interval_seconds": interval,
            "active_total": len(_active_keep_alive_tabs()),
        })

    def handle_keep_alive_stop(self):
        body = self.read_body()
        tab_ids = body.get("tabIds")  # None means stop all
        stopped = self.run_async(_stop_keep_alive_async(tab_ids))
        self.send_json(200, {
            "ok": True,
            "stopped": stopped,
            "active_total": len(_active_keep_alive_tabs()),
        })

    def handle_reload_extension(self):
        # Extension acks then reloads itself ~100ms later. Use a short timeout
        # — if no ack arrives, the extension is unreachable and reloading is
        # moot anyway.
        self._send_extension_action("reloadExtension", {}, timeout=5)

    # ── Generic forwarder ──

    def _forward(self, action, default_timeout=15):
        """Forward body + policy check + audit to a named extension action."""
        self._send_extension_action(action, self.read_body(), timeout=default_timeout)

    def _forward_wait(self, action, default_timeout):
        """_forward for a wait the extension runs, with its timeout coded."""
        self._send_extension_action(action, self.read_body(), timeout=default_timeout, on_result=_coded_wait_timeout)

    # ── Orchestration ──

    def handle_broadcast(self):
        body = self.read_body()
        result = self.run_async(_broadcast_async(body.get("tabIds", []), body.get("command", {}), timeout=body.get("timeout", 30)))
        self.send_json(200, result)

    def handle_sync_barrier(self):
        body = self.read_body()
        if self._admitted("syncBarrier", body):
            self._run_admitted("syncBarrier", body, _sync_barrier_async(
                body.get("tabIds", []),
                body.get("predicate", "1"),
                timeout=body.get("timeout", 30000),
                poll_interval=body.get("pollInterval", 300),
            ))

    def handle_retry(self):
        body = self.read_body()
        default_tab, refused = _container_default_tab(body)
        if refused:
            self.send_json(*refused)
            return
        cmd = {
            "action": "retry",
            **body,
        }

        async def run_retry():
            _default_tab.set(default_tab)
            return await run_command(cmd)

        # Every attempt may wait for its target, and the backoff sleeps add up.
        result = self.run_async(run_retry(), timeout=max(35, command_wait_seconds(cmd) + 15))
        self.send_json(200, result)

    # ── Tag tabs ──

    def handle_tag_tab(self):
        body = self.read_body()
        name = body.get("name")
        tab_id = body.get("tabId")
        if not name or not tab_id:
            self.send_json(400, {"error": "name and tabId required"})
            return
        _tags[name] = tab_id
        self.send_json(200, {"ok": True, "name": name, "tabId": tab_id, "totalTags": len(_tags)})

    def handle_resolve_tag(self):
        body = self.read_body()
        name = body.get("name")
        tab_id = _tags.get(name)
        if tab_id is None:
            self.send_json(404, {"error": f"Tag not found: {name}"})
            return
        self.send_json(200, {"name": name, "tabId": tab_id})

    def handle_list_tags(self):
        self.send_json(200, {"tags": dict(_tags), "count": len(_tags)})

    def handle_untag_tab(self):
        body = self.read_body()
        name = body.get("name")
        existed = name in _tags
        _tags.pop(name, None)
        self.send_json(200, {"ok": True, "removed": existed})

    # ── Tab pool ──

    def handle_tab_pool(self):
        self.send_json(200, self.run_async(_pool_operation("resize", self.read_body())))

    def handle_pool_acquire(self):
        self.send_json(200, self.run_async(_pool_operation("acquire", {})))

    def handle_pool_release(self):
        self.send_json(200, self.run_async(_pool_operation("release", self.read_body())))

    # ── Sessions ──

    def handle_save_session(self):
        body = self.read_body()
        if self._admitted("saveSession", body):
            self._run_admitted("saveSession", body,
                               _save_session_async(body.get("name") or "default", body.get("urls") or []))

    def handle_load_session(self):
        body = self.read_body()
        if self._admitted("loadSession", body):
            self._run_admitted("loadSession", body, _load_session_async(body.get("name") or "default"))

    def handle_list_sessions(self):
        self.send_json(200, {"sessions": _list_sessions(), "dir": _sessions_dir})

    def handle_delete_session(self):
        body = self.read_body()
        name = body.get("name")
        path = _session_path(name)
        if os.path.isfile(path):
            os.remove(path)
            self.send_json(200, {"ok": True, "removed": name})
        else:
            self.send_json(404, {"error": f"Session not found: {name}"})

    # ── Observability ──

    def handle_health(self):
        self.send_json(200, {
            "bridge_version": BRIDGE_VERSION,
            "api_version": API_VERSION,
            "extension_connected": extension_ws is not None,
            "extension_version": extension_info.get("version"),
            "extension_build": extension_info.get("build"),
            "extension_generation": extension_ws_generation,
            "ports": {"http": HTTP_PORT, "ws": WS_PORT},
            "keep_alive_tabs": _active_keep_alive_tabs(),
            "scheduler": _scheduler_snapshot(),
            "tab_pool": _pool_status(),
            "tags": dict(_tags),
            "policy": dict(_policy),
            "sessions_dir": _sessions_dir,
            "screenshot_dir": SCREENSHOT_DIR,
            "audit_entries": len(_audit_log),
            "log_entries": len(_log_buffer),
        })

    def handle_logs(self):
        body = self.read_body() if self.command == "POST" else {}
        limit = int(body.get("limit", 200))
        since_ts = body.get("since")
        lines = _log_buffer[-limit:]
        if since_ts:
            lines = [l for l in lines if l >= since_ts]  # works on timestamp prefix
        self.send_json(200, {"count": len(lines), "lines": lines})

    def handle_audit(self):
        body = self.read_body() if self.command == "POST" else {}
        limit = int(body.get("limit", 100))
        since = int(body.get("since", 0))
        items = [a for a in _audit_log if a["ts"] >= since][-limit:]
        self.send_json(200, {"count": len(items), "entries": items, "total": len(_audit_log)})

    def handle_scheduler(self):
        self.send_json(200, _scheduler_snapshot())

    def handle_set_policy(self):
        body = self.read_body()
        invalid = _invalid_ask_policy(body)
        if invalid:
            self.send_json(400, {"error": f"Invalid policy: {invalid}", "code": "invalid_policy",
                                 "policy": dict(_policy)})
            return
        if _policy["askLocked"]:
            # Started with --ask-before-act: the policy can only be tightened.
            loosened = []
            if "ask" in body and not body["ask"]:
                loosened.append("ask cannot be turned off")
            if "askUrls" in body and not set(_policy["askUrls"]) <= set(body["askUrls"] or []):
                loosened.append("askUrls cannot drop patterns")
            if body.get("askNavigation") is False and _policy["askNavigation"]:
                loosened.append("askNavigation cannot be turned off")
            if loosened:
                self.send_json(403, {"error": "Ask-before-act is locked for this bridge (started with "
                                              f"{ASK_BEFORE_ACT_ENV}=1, --ask-before-act, or {ASK_LOCK_FILE}): "
                                              + "; ".join(loosened),
                                     "code": "policy_locked", "policy": dict(_policy)})
                return
        try:
            history, loosened = _history_policy_update(body)
        except ValueError as exc:
            self.send_json(400, {"error": f"Invalid policy: {exc}", "code": "invalid_policy",
                                 "policy": dict(_policy)})
            return
        if loosened:
            self.send_json(403, {"error": "The history scope can only be tightened through the policy API; "
                                          f"loosen it with {HISTORY_ALLOW_ENV}, {HISTORY_DENY_ENV} or "
                                          f"{HISTORY_MAX_DAYS_ENV} and restart the bridge: " + "; ".join(loosened),
                                 "code": "policy_locked", "policy": dict(_policy)})
            return
        _policy.update(history)
        _raise_history_url_floor(body)
        if "ask" in body: _policy["ask"] = body["ask"]
        if "askUrls" in body: _policy["askUrls"] = list(body["askUrls"])
        if "askNavigation" in body: _policy["askNavigation"] = bool(body["askNavigation"])
        if "allow" in body: _policy["allow"] = list(body["allow"])
        if "deny" in body: _policy["deny"] = list(body["deny"])
        if "readonly" in body: _policy["readonly"] = bool(body["readonly"])
        self.send_json(200, {"ok": True, "policy": dict(_policy)})

    def handle_get_policy(self):
        self.send_json(200, dict(_policy))

    def handle_history_lookup(self, action):
        self.send_json(200, self.run_async(_history_lookup(action, self.read_body()), timeout=40))

    def handle_batch(self):
        body = self.read_body()
        default_tab, refused = _container_default_tab(body)
        if refused:
            self.send_json(*refused)
            return
        commands = body.get('commands', [])
        stop_on_warning = body.get('stopOnWarning', False)
        results, steps, new_tabs = [], [], []
        call = _audit_call()

        async def run_all():
            _container_steps.set(steps)
            _container_new_tabs.set(new_tabs)
            _default_tab.set(default_tab)
            await _run_batch(commands, stop_on_warning, call, results)

        # Commands run in sequence, so the deadline must cover every wait in the batch.
        deadline = batch_deadline_seconds(commands)
        timed_out = self.run_async(_within_deadline(run_all(), deadline), timeout=container_settle_seconds(deadline))
        response = {'results': results, **_container_progress(commands, steps)}
        if new_tabs:
            response['newTabs'] = list(new_tabs)
        if timed_out:
            response.update(_container_timeout_error('Batch', deadline))
        response['summary'] = _container_summary(response['progress'], deadline if timed_out else None)
        if response['status'] != 'ok':
            response.update(_save_checkpoint(call['call'], kind='batch', commands=commands,
                                             progress=response['progress'], stopOnWarning=stop_on_warning,
                                             tabId=default_tab))
        self.send_json(200, response)

    def handle_cache(self):
        global CACHE_TTL
        body = self.read_body()
        action = body.get("action", "clear")
        if action == "clear":
            _cache.clear()
            self.send_json(200, {"ok": True, "cleared": True})
        elif action == "status":
            self.send_json(200, {"entries": len(_cache), "ttl": CACHE_TTL})
        elif action == "ttl":
            seconds = body.get("seconds", 5)
            # A non-number would make every later _cache_get raise TypeError.
            if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not seconds >= 0:
                self.send_json(400, {"error": "seconds must be a non-negative number"})
                return
            CACHE_TTL = seconds
            self.send_json(200, {"ok": True, "ttl": CACHE_TTL})
        else:
            self.send_json(400, {"error": f"Unknown cache action: {action}"})

    def handle_workflow(self):
        body = self.read_body()
        default_tab, refused = _container_default_tab(body)
        if refused:
            self.send_json(*refused)
            return
        name = body.get("name", "")
        variables = body.get("variables", {})

        if not name:
            self.send_json(400, {"error": "Missing 'name' parameter"})
            return

        # Sanitize filename
        safe_name = _re.sub(r'[^\w\-]', '', name)
        filepath = os.path.join(WORKFLOW_DIR, f"{safe_name}.md")

        if not os.path.isfile(filepath):
            self.send_json(404, {"error": f"Workflow '{name}' not found", "available": _workflow_names()})
            return

        # The checkpoint keeps the hash of the file the commands came from.
        with open(filepath, "rb") as f:
            content = f.read()
        # Universal newlines, as a text-mode read gives.
        text = content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        commands, err = _parse_workflow_text(text, variables)
        if err:
            self.send_json(400, {"error": err})
            return

        results, steps, new_tabs = [], [], []
        call = _audit_call()

        async def run_workflow():
            _container_steps.set(steps)
            _container_new_tabs.set(new_tabs)
            _default_tab.set(default_tab)
            await _run_workflow(name, commands, call, results)

        deadline = WORKFLOW_DEADLINE_SECONDS
        timed_out = self.run_async(_within_deadline(run_workflow(), deadline), timeout=container_settle_seconds(deadline))
        response = {"workflow": name, "steps": len(commands), "results": results,
                    **_container_progress(commands, steps)}
        if new_tabs:
            response["newTabs"] = list(new_tabs)
        if timed_out:
            response.update(_container_timeout_error('Workflow', deadline))
        response["summary"] = _container_summary(response["progress"], deadline if timed_out else None)
        if response["status"] != "ok":
            response.update(_save_checkpoint(call["call"], kind="workflow", commands=commands,
                                             progress=response["progress"], workflow=name, path=filepath,
                                             digest=hashlib.sha256(content).hexdigest(), tabId=default_tab))
        self.send_json(200, response)

    def handle_resume(self):
        body = self.read_body()
        checkpoint, plan, refused = _claim_checkpoint(body)
        if refused:
            self.send_json(*refused)
            return
        call = {"call": checkpoint["call"], "path": [], "resumed": True}
        commands, workflow = checkpoint["commands"], checkpoint.get("workflow")
        results, steps = [], []

        async def resume():
            _container_steps.set(steps)
            _resume_plan.set(plan)
            # Steps that name no tab resume on the original call's default tab, not a later one.
            _default_tab.set(checkpoint.get("tabId"))
            steps.extend(_resumed_records(plan, call))
            if checkpoint["kind"] == "workflow":
                await _run_workflow(workflow, commands, call, results)
            else:
                await _run_batch(commands, checkpoint["stopOnWarning"], call, results)

        # The MCP server cannot see the stored commands, so a resume has a fixed deadline.
        deadline = RESUME_DEADLINE_SECONDS
        failure = None
        try:
            timed_out = self.run_async(_within_deadline(resume(), deadline),
                                       timeout=container_settle_seconds(deadline))
        except Exception as exc:
            timed_out, failure = False, type(exc).__name__
        response = {"workflow": workflow, "steps": len(commands)} if checkpoint["kind"] == "workflow" else {}
        response.update(results=results, **_container_progress(commands, steps))
        if timed_out:
            response.update(_container_timeout_error(f"Resumed {checkpoint['kind']}", deadline))
        if failure:
            # Fail closed: steps may have been sent, so the checkpoint is not restored.
            _log(f"Resume of call {call['call']} stopped by an internal error ({failure}); checkpoint dropped")
            response.update(_action_error(
                f"Resume stopped by an internal error ({failure}); its checkpoint was dropped", "resume_failed",
                retryable=False,
                hint=("Steps in progress may have taken effect, and this call cannot be resumed again. "
                      "Check the page, then continue by hand from progress."),
                call=call["call"]))
        response["summary"] = _container_summary(response["progress"], deadline if timed_out else None)
        if failure is None and response["status"] != "ok":
            response.update(_save_checkpoint(call["call"], **{k: v for k, v in checkpoint.items()
                                                              if k not in ("call", "token", "expires", "progress")},
                                             progress=response["progress"]))
        checkpoint.clear()
        self.send_json(200, response)

    # ── Helpers ──
    
    def read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        if length == 0:
            return {}
        raw = self.rfile.read(length)
        self.body_read = True
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            print(f"[{now()}] Bad request body: {e}")
            return {}

    def _tab_params(self):
        """Read tabId from POST body if present. Returns {} for GET or absent tabId.

        Lets the same handler serve both GET (active tab) and POST (with
        {"tabId": N} to target a specific tab) without duplicating logic.
        """
        if self.command != 'POST':
            return {}
        body = self.read_body()
        tab_id = body.get('tabId')
        return {'tabId': tab_id} if tab_id is not None else {}
    
    def drain_body(self):
        """Read the request body no handler read (#235).

        Closing the connection with unread request data resets it, and the client loses the
        response. A body over body_limit bytes (set for unauthenticated requests) is left
        unread: the response is sent and the connection closed instead of reading it. So is
        the rest of a body not sent within BODY_DRAIN_SECONDS, so a stalled client does not
        hold the handler thread and keep the bridge from an idle shutdown. A chunked body
        without Content-Length is deliberately left unread, as read_body never reads one.

        Returns False when the client reset the connection, so there is no one to answer.
        """
        try:
            length = 0 if self.body_read else int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        self.body_read = True
        if self.body_limit is not None and length > self.body_limit:
            self.close_connection = True
            return True
        if length <= 0:
            return True
        deadline = time.monotonic() + BODY_DRAIN_SECONDS
        previous_timeout = self.connection.gettimeout()
        try:
            while length > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError
                self.connection.settimeout(remaining)
                chunk = self.rfile.read1(min(length, 64 * 1024))
                if not chunk:
                    break
                length -= len(chunk)
        except TimeoutError:
            self.close_connection = True
        except OSError:
            self.close_connection = True
            return False
        finally:
            self.connection.settimeout(previous_timeout)
        return True

    def refuse(self, code, data):
        """Answer without running a handler, after reading the request body (see drain_body)."""
        if self.drain_body():
            self.send_json(code, data)

    def send_json(self, code, data):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data, indent=2).encode())

    def do_OPTIONS(self):
        # No CORS: only local non-browser clients (the MCP server) may call the API.
        self.send_response(405)
        self.end_headers()
    
    def run_async(self, coro, timeout=35):
        """Run async coroutine from sync HTTP handler."""
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=timeout)
    
    def log_message(self, format, *args):
        print(f"[{now()}] HTTP {args[0]}" if args else "")


def now():
    return datetime.now().strftime("%H:%M:%S")


# ══════════════════════════════════════════════
#  Main
# ══════════════════════════════════════════════

loop = None
shutdown_event = None
_idle_shutdown_lock = None  # lifecycle lock an idle shutdown holds until the pid lock is released


def _idle_timeout_seconds(value):
    try:
        seconds = float(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid seconds: {value!r}") from None
    if not 0 <= seconds < float("inf"):
        raise argparse.ArgumentTypeError(f"must be a finite number >= 0, got {value!r}")
    return seconds


def _bridge_busy():
    """Client-started work that has no HTTP request in flight but must not be cut off."""
    return bool(pending_commands) or any(not t.done() for t in _keep_alive_tasks.values())


async def _idle_shutdown_watch(idle_timeout):
    global _idle_shutdown_lock
    while True:
        await asyncio.sleep(min(IDLE_POLL_SECONDS, idle_timeout))
        if _bridge_busy():
            _client_activity.touch()
            continue
        if _client_activity.idle_seconds() < idle_timeout:
            continue
        # Holding lifecycle_lock until exit makes a client that restarts the
        # bridge on demand wait for this daemon instead of racing its pid lock.
        _idle_shutdown_lock = bridge_control.try_lifecycle_lock()
        if _idle_shutdown_lock is None:
            continue  # A client is starting or stopping the bridge right now.
        print(f"[{now()}] No client activity for {idle_timeout:g}s; shutting down")
        shutdown_event.set()
        return


async def main(idle_timeout=0):
    global loop, shutdown_event
    loop = asyncio.get_running_loop()
    shutdown_event = asyncio.Event()
    with bridge_control.shutdown_signals(loop, shutdown_event.set):
        await _serve(idle_timeout)


async def _serve(idle_timeout):
    ws_server = await serve_extension_ws(WS_PORT)
    print(f"[{now()}] WebSocket server on ws://localhost:{WS_PORT}")
    
    http_server = None
    idle_watch = None
    try:
        # Start HTTP server in thread
        http_server = BridgeHTTPServer(("127.0.0.1", HTTP_PORT), BridgeHandler)
        http_thread = Thread(target=http_server.serve_forever, daemon=True)
        http_thread.start()
        print(f"[{now()}] HTTP API server on http://localhost:{HTTP_PORT}")
        print(f"[{now()}] Kitsune bridge is ready; waiting for the extension to connect")

        if idle_timeout:
            _client_activity.touch()
            idle_watch = asyncio.create_task(_idle_shutdown_watch(idle_timeout))
            print(f"[{now()}] Idle shutdown after {idle_timeout:g}s without client activity")
    
        await shutdown_event.wait()

    finally:
        _drop_all_checkpoints()
        if idle_watch is not None:
            idle_watch.cancel()
        if http_server is not None:
            await asyncio.to_thread(http_server.shutdown)
            http_server.server_close()
            if _idle_shutdown_lock is not None:
                # Requests accepted before the listener closed still run on this loop.
                while _client_activity.in_flight():
                    await asyncio.sleep(0.05)
        ws_server.close()
        await ws_server.wait_closed()


def run(argv=None):
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Kitsune shared browser bridge")
    parser.add_argument("command", nargs="?", choices=("start", "stop", "status"), default="start")
    parser.add_argument(
        "--idle-timeout", type=_idle_timeout_seconds, metavar="SECONDS",
        help=f"start: exit after SECONDS without client HTTP calls (default: ${IDLE_TIMEOUT_ENV}, else 0 = never)",
    )
    parser.add_argument(
        "--ask-before-act", action="store_true",
        help=f"start: hold sensitive actions for confirmation, locked on until {ASK_LOCK_FILE} is deleted "
             f"(also ${ASK_BEFORE_ACT_ENV}=1)",
    )
    args = parser.parse_args(argv)
    if args.command != "start" and args.idle_timeout is not None:
        parser.error("--idle-timeout only applies to start")
    if args.command != "start" and args.ask_before_act:
        parser.error("--ask-before-act only applies to start")
    if args.command == "status":
        try:
            status = bridge_control.status()
        except (bridge_control.httpx.HTTPError, ValueError) as exc:
            parser.exit(1, f"Cannot read Kitsune bridge status: {exc}\n")
        print(json.dumps(status if status is not None else {"status": "stopped"}, indent=2))
        return
    if args.command == "stop":
        with bridge_control.lifecycle_lock():
            error = bridge_control.stop()
        if error:
            parser.exit(1, error + "\n")
        print("Kitsune bridge stopped.")
        return
    idle_timeout = args.idle_timeout
    if idle_timeout is None:
        try:
            idle_timeout = _idle_timeout_seconds(os.environ.get(IDLE_TIMEOUT_ENV) or "0")
        except argparse.ArgumentTypeError as exc:
            parser.error(f"{IDLE_TIMEOUT_ENV}: {exc}")
    if _ask_locked_on_start(args.ask_before_act):
        _policy.update(ask=True, askLocked=True)

    # Separate from the short-lived lifecycle lock held by the spawning MCP
    # server. Keep this inode locked until all network servers have closed.
    fd = os.open(bridge_control.PID_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+") as pid_file:
        try:
            file_lock.lock_exclusive(pid_file, blocking=False)
        except BlockingIOError:
            parser.exit(1, "Kitsune bridge is already running.\n")
        pid_file.seek(0)
        pid_file.truncate()
        pid_file.write(str(os.getpid()))
        pid_file.flush()
        try:
            asyncio.run(main(idle_timeout))
        except KeyboardInterrupt:
            print(f"\n[{now()}] Shutting down...")
    if _idle_shutdown_lock is not None:
        _idle_shutdown_lock.close()


if __name__ == "__main__":
    run()
