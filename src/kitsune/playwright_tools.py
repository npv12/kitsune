"""The core tools: Playwright MCP's core tool set on Kitsune.

The core group publishes the tools of @playwright/mcp with its default capabilities, and
Kitsune's browser_resume, which continues a call stopped on needs_user (#376).
Names, descriptions, input schemas and annotations come verbatim from playwright_tools.json,
captured from its tools/list (refresh it with scripts/update_playwright_tools.mjs); each tool
here maps its arguments onto the Kitsune bridge and returns Kitsune's JSON results.
Kitsune drives the user's own browser through an extension, not a Playwright page, so
browser_emulate_media and browser_run_code_unsafe answer not_supported.

Tools act on the current tab, which browser_tabs new or select sets; select does not switch the
user's view, and tabs the agent opens otherwise can become current (kitsune.tools._adopted_tab).
Every tab is readable, so select makes any tab current; on one this client cannot write, its result
says read_only and the extension refuses writes (user_tab_read_only, #449).
Kitsune's own tools that are called without tab_id act on it too. Until there is
one, reads act on the user's active tab and the MCP server refuses writes and navigations
(no_current_tab, kitsune.tools._on_current_tab). browser_navigate and browser_navigate_back
also take a tab_id that playwright_tools.json does not publish, like confirm_token, and
browser_press_key a repeat count (1-100) that the extension presses within one request.
browser_take_screenshot's tab_id is published: it captures that tab, which does not become current
(#700). The core tools take no other tab_id, so a stale_ref other_document hint in their results names
browser_tabs only (#474).

browser_click and browser_hover add opened_popup to their result when they open a menu, listbox
or dialog, also one a background tab did not paint, with its items' refs (#329). Like repeat,
browser_click's hold_ms (0-10000 ms, a long press) and browser_hover's duration_ms and steps
(moves across the target, for hover intent) are accepted but not published (#351), as are
browser_drag's from_offset and to_offset ([dx, dy] px from each element's top-left corner, for a
drag between two points, also on one canvas; #721), browser_wait_for's newOnly, which waits for
text not on the page when the wait began (#402), and its content, which waits until the page is
no longer empty, placeholder-only or busy and needs no text of it; the rendering hint of navigate
and a new tab names it (#652). So is
browser_find's load_more, which scrolls an infinite-scroll list until the query matches; a result
without a match names it in its hint (#404).

browser_fill_form type slider and browser_type fill set an ARIA slider or spinbutton (no native
input) by pressing arrow keys in the extension until aria-valuenow is the value (#311).

Relative file names resolve against KITSUNE_OUTPUT_DIR, else the MCP client's first file root,
else the MCP server's working directory.
"""

import functools
import json
import os
import re
import sys
from contextvars import ContextVar
from pathlib import Path

SCHEMAS = {tool["name"]: tool for tool in
           json.loads(Path(__file__).with_name("playwright_tools.json").read_text(encoding="utf-8"))["tools"]}

k = None  # kitsune.tools, set by register()
_TOOLS = []
_current_tab: int | None = None
# The target last clicked per tab: browser_file_upload fills the file input it opened.
_clicked: dict[int | None, str] = {}
# The list browser_network_requests last returned per tab, which browser_network_request indexes.
_requests: dict[int | None, list[dict]] = {}
# The MCP client's first file root for this tool call; kitsune.server sets it around core calls
# with a filename.
client_root: ContextVar[Path | None] = ContextVar("client_root", default=None)
# The held result a repeat of the call starts at: kitsune.server sets it around the repeat of a call the
# user approved in the client's prompt, or that browser_resume continues, which skips the requests that
# ran before the held one (#376).
repeat_hold: ContextVar[dict | None] = ContextVar("repeat_hold", default=None)

_REF = re.compile(r"e\d+")
_FIELD_TYPES = {"textbox", "slider", "checkbox", "radio", "combobox"}
# Resource timing initiators of static resources (browser_network_requests static=false).
_STATIC = {"img", "image", "css", "link", "script", "font", "video", "audio", "track", "embed",
           "object", "icon", "input"}
# Kitsune console levels each Playwright level includes (each includes the more severe ones).
_LEVELS = {"error": {"error"}, "warning": {"error", "warn"}, "info": {"error", "warn", "info", "log"},
           "debug": {"error", "warn", "info", "log", "debug"}}
_MODIFIERS = {"Alt": "alt", "Control": "ctrl", "Meta": "meta", "Shift": "shift",
              "ControlOrMeta": "meta" if sys.platform == "darwin" else "ctrl"}


# The extension's other_document hints offer tab_id, which Kitsune's own tools take and, of the core tools
# that take a target, only browser_take_screenshot (#700): core results name browser_tabs only (#474), which
# works for all of them. The first is background.js shortRefError's, the second content.js STALE_REF_HINTS'.
_OTHER_DOCUMENT_HINTS = (
    ("(select it with browser_tabs, or pass tab_id)", "(select it with browser_tabs)"),
    ("Pass tab_id and take a new browser_snapshot.",
     "Take a new browser_snapshot of the intended tab (select it with browser_tabs)."),
)


def _core_hint(result):
    """result with an other_document stale_ref hint that names browser_tabs and not tab_id (#474)."""
    if not (isinstance(result, dict) and result.get("code") == "stale_ref" and isinstance(result.get("hint"), str)
            and isinstance(result.get("state"), dict) and result["state"].get("reason") == "other_document"):
        return result
    hint = result["hint"]
    for offered, core in _OTHER_DOCUMENT_HINTS:
        hint = hint.replace(offered, core)
    return {**result, "hint": hint}


def _core(function):
    @functools.wraps(function)
    def call(*args, **kwargs):
        return _core_hint(function(*args, **kwargs))

    _TOOLS.append(call)
    return call


def register(tools):
    """Add the core tools to kitsune.tools, which they are built on (called once, at its import)."""
    global k
    k = tools
    missing = set(SCHEMAS) ^ {function.__name__ for function in _TOOLS}
    if missing:
        raise RuntimeError(f"core tools and playwright_tools.json differ: {', '.join(sorted(missing))}")
    for function in _TOOLS:
        tools.tool("core")(function)


def _not_supported(name: str, hint: str) -> dict:
    return {"error": f"{name} is not supported by Kitsune", "code": "not_supported", "retryable": False,
            "hint": hint}


def _target(target: str | None) -> dict:
    """A snapshot ref (e12) as ref=, anything else as a CSS selector."""
    if target is None:
        return {}
    return {"ref": target} if _REF.fullmatch(target) else {"selector": target}


def _selector(target: str) -> tuple[str, str | None]:
    """(selector, ref) for request bodies; the extension reads a ref given as selector too."""
    return ("", target) if _REF.fullmatch(target) else (target, None)


def _path(filename: str) -> Path:
    """A file name resolved against the workspace root; absolute names are kept.

    The workspace root is KITSUNE_OUTPUT_DIR, else the MCP client's first file root, else
    the MCP server's working directory.
    """
    output_dir = os.environ.get("KITSUNE_OUTPUT_DIR")
    workspace = Path(output_dir).expanduser() if output_dir else client_root.get() or Path.cwd()
    return Path.cwd() / workspace / Path(filename).expanduser()


def _saved(filename: str, content: str) -> dict:
    path = _path(filename)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return {"ok": True, "saved_to": str(path)}


def _tabs() -> dict:
    """The open tabs; forgets a current tab that is gone."""
    global _current_tab
    result = k._get("/api/tabs")
    tabs = result.get("tabs")
    if isinstance(tabs, list) and _current_tab is not None and all(tab.get("id") != _current_tab for tab in tabs):
        _current_tab = None
    return result


def _writable(tab: dict) -> bool:
    """Whether this client may write a listed tab: it owns it (opened or handed off) or writes user tabs.

    The extension admits each write itself; this only explains its decision ahead of time.
    """
    return bool(tab.get("owned")) or getattr(k.client, "user_tabs", "read-only") == "writable"


def _tab_list(permission_hint: bool = False) -> dict:
    """The open tabs by index; current is selection, never an ownership grant.

    Only an explicit list adds guidance before a write; action results keep their own hints.
    """
    result = _tabs()
    if k._failed(result):
        return result
    listed = {"tabs": [{"index": i, "title": tab.get("title"), "url": tab.get("url"),
                        **({"current": True} if tab.get("id") == _current_tab else {}),
                        **({"active": True} if tab.get("active") else {}),
                        **({"owned": True} if tab.get("owned") else {})}
                       for i, tab in enumerate(result.get("tabs") or [])]}
    if permission_hint and _current_tab is not None:
        current = next((tab for tab in listed["tabs"] if tab.get("current")), None)
        if current is not None and not _writable(current):
            listed["hint"] = (f"Tab {current['index']} is read-only for this client. Before writing, open your own tab "
                              f"with browser_tabs action=new url={current['url']} and work there.")
    return listed


def _with_tab_list(result: dict) -> dict:
    """An action's result with the tabs after it, as list returns them.

    A failed listing leaves the result as it is: the action itself already happened.
    """
    listed = _tab_list()
    return result if k._failed(listed) else {**result, **listed}


def _with_current_tab(result: dict) -> dict:
    """An action's result with the current tab, as list returns it, and the tab count, not the whole list (#488).

    A failed listing leaves the result as it is: the action itself already happened.
    """
    listed = _tab_list()
    if k._failed(listed):
        return result
    current = next((tab for tab in listed["tabs"] if tab.get("current")), None)
    return {**result, **({"tab": current} if current else {}), "tab_count": len(listed["tabs"])}


def _listed_tab(index) -> tuple[dict | None, dict | None]:
    """(the listed tab, None) for a browser_tabs index, else (None, error)."""
    result = _tabs()
    if k._failed(result):
        return None, result
    tabs = result.get("tabs") or []
    if isinstance(index, bool) or index != int(index) or not 0 <= int(index) < len(tabs):
        return None, {"error": f"Tab {index} not found", "code": "not_found", "retryable": False,
                      "hint": "Use an index from browser_tabs action=list."}
    return tabs[int(index)], None


def _tab_at(index) -> tuple[int | None, dict | None]:
    """(tab id, None) for a browser_tabs index, else (None, error)."""
    tab, error = _listed_tab(index)
    return (None, error) if error else (tab["id"], None)


@_core
def browser_close(confirm_token: str | None = None) -> dict:
    return browser_tabs("close", confirm_token=confirm_token)


@_core
def browser_resize(width: float, height: float) -> dict:
    return k._post("/api/resize-window", k._request_body({"width": width, "height": height}, _current_tab))


@_core
def browser_console_messages(level: str = "info", all: bool | None = None, filename: str | None = None) -> dict:
    # Kitsune buffers per document, so all (messages before the last navigation) has nothing more.
    if level not in _LEVELS:
        return {"error": "level must be error, warning, info or debug"}
    k._post("/api/watch-console", k._request_body({"enabled": True}, _current_tab))
    result = k._post("/api/console-logs", k._request_body({}, _current_tab))
    if k._failed(result):
        return result
    logs = [log for log in result.get("logs") or [] if log.get("level") in _LEVELS[level]]
    if filename:
        return {**_saved(filename, "".join(f"[{log.get('level')}] {log.get('message')}\n" for log in logs)),
                "count": len(logs)}
    return {"count": len(logs), "logs": logs}


@_core
def browser_handle_dialog(accept: bool, promptText: str | None = None, confirm_token: str | None = None) -> dict:
    return k.browser_handle_dialog(accept=accept, prompt_text=promptText, tab_id=_current_tab,
                                   confirm_token=confirm_token)


@_core
def browser_emulate_media(colorScheme: str | None = None, reducedMotion: str | None = None,
                          forcedColors: str | None = None, contrast: str | None = None,
                          media: str | None = None) -> dict:
    return _not_supported("browser_emulate_media",
                          "A browser extension cannot override CSS media features for one page.")


@_core
def browser_evaluate(function: str, element: str | None = None, target: str | None = None,
                     filename: str | None = None, confirm_token: str | None = None) -> dict:
    # The extension binds the target element as __kitsuneElement and awaits a promise result.
    argument = "__kitsuneElement" if target is not None else ""
    code = f"Promise.resolve(({function})({argument})).then(value => JSON.stringify(value) ?? 'undefined')"
    body = {"code": code}
    if target is not None:
        body["selector"] = target
    result = k._post("/api/js", k._request_body(body, _current_tab, element=element, confirm_token=confirm_token))
    if k._failed(result) or not isinstance(result.get("result"), str):
        return result
    if filename:
        return _saved(filename, result["result"])
    try:
        value = json.loads(result["result"])
    except ValueError:
        value = result["result"]  # undefined, or a result cut at the size limit
    return {**result, "result": value}


@_core
def browser_file_upload(paths: list[str] | None = None, confirm_token: str | None = None) -> dict:
    # No file chooser opens for a synthetic click, so the files go to the input last clicked
    # (or the one inside it), else the page's only file input.
    target = _clicked.pop(_current_tab, None)
    if not paths:
        return {"ok": True, "cancelled": True}
    return k.browser_upload_file(path=paths, selector=target, mode="input", tab_id=_current_tab,
                                 confirm_token=confirm_token)


@_core
def browser_drop(target: str, element: str | None = None, paths: list[str] | None = None,
                 data: dict[str, str] | None = None, confirm_token: str | None = None) -> dict:
    if not paths and not data:
        return {"error": 'At least one of "paths" or "data" must be provided'}
    body = {"paths": paths or [], "mode": "drop", "selector": target}
    if data:
        body["data"] = data
    return k._post("/api/upload-file", k._request_body(body, _current_tab, confirm_token=confirm_token), timeout=320)


def _search(text: str | None, regex: str | None):
    """A line matcher for browser_find, or an error dict."""
    if (text is None) == (regex is None):
        return {"error": "Provide either text or regex, not both."}
    if text is not None:
        needle = text.lower()
        return lambda line: needle in line.lower()
    match = re.fullmatch(r"/(.*)/([a-z]*)", regex, re.S)
    pattern, flags = (match[1], match[2]) if match else (regex, "")
    try:
        compiled = re.compile(pattern, (re.I if "i" in flags else 0) | (re.M if "m" in flags else 0)
                              | (re.S if "s" in flags else 0))
    except re.error as e:
        return {"error": f"Invalid regex: {e}"}
    return lambda line: compiled.search(line) is not None


# Inline browser_find results are compact (#323): matches under one path share a block, the matched lines
# are marked with ">", /url lines are searched only for URL-like queries and shown only under a matched
# link, and the result is cut at FIND_LIMIT characters line by line. filename saves every match, as before.
FIND_LIMIT = 8000
# load_more (#404), for infinite-scroll lists that load the next batch near their end: between reads,
# browser_find scrolls the page to the bottom (at most FIND_LOAD_MORE_SCROLLS times) and waits up to
# FIND_LOAD_MORE_POLLS polls for the snapshot to change. A scroll that changed nothing ends the search.
FIND_LOAD_MORE_SCROLLS = 10
FIND_LOAD_MORE_POLLS = 12
FIND_LOAD_MORE_POLL_SECONDS = 0.25
FIND_NO_MATCH_HINT = ("No match. If it may be further down a list that loads more as it scrolls, "
                      "load_more=true scrolls until it appears.")
_URL_LINE = re.compile(r"^\s*- /url: ")
_URL_LIKE = re.compile(r"/|https?\??:|www\.|[\w-]+(\.[\w-]+)*\.[a-z]{2,}(/|$)", re.IGNORECASE)


def _url_query(text: str | None, regex: str | None) -> bool:
    """A query that looks for a URL (a path, http(s), www. or a domain) also searches /url lines."""
    if text is not None:
        query = text.strip()
    else:
        wrapped = re.fullmatch(r"/(.*)/([a-z]*)", regex, re.DOTALL)
        query = re.sub(r"^(\^|\(\?[a-zA-Z]+\))+", "", wrapped[1] if wrapped else regex)
        query = re.sub(r"\\([/.:])", r"\1", query)
    return "://" in query or _URL_LIKE.match(query) is not None


def _loaded_more(load_more: bool, scrolls: int, ended: bool, hits: list) -> dict:
    """What browser_find's load_more did: its scrolls and, without a match, why it stopped."""
    if not load_more:
        return {}
    if hits:
        return {"scrolls": scrolls}
    hint = (f"No match after {scrolls} scrolls to the bottom: the page stopped changing." if ended else
            f"No match after {scrolls} scrolls to the bottom, and the page still changes: call again to load more.")
    return {"scrolls": scrolls, "hint": hint}


def _find_snapshot() -> dict:
    # Every item of a repeated sibling run, including those a snapshot collapses.
    return k._post("/api/snapshot", k._request_body({"collapse": False}, _current_tab))


def _scroll_back(scrolled: dict | None) -> None:
    """Scroll each target browser_find's load_more scrolled (target -> pixels) back where it was (#449)."""
    for target, by in (scrolled or {}).items():
        if by:
            k._post("/api/scroll", k._request_body(
                {"direction": "up" if by > 0 else "down", "amount": abs(by), "loadMore": True,
                 **({} if target == "window" else {"selector": target})}, _current_tab))


@_core
def browser_find(text: str | None = None, regex: str | None = None, filename: str | None = None,
                 load_more: bool = False, confirm_token: str | None = None) -> dict:
    matches = _search(text, regex)
    if isinstance(matches, dict):
        return matches
    if load_more and _current_tab is None:
        return k._offering_own_tabs(k._no_current_tab("browser_find", {"load_more": True}))
    # load_more's scrolls carry loadMore: true (#447), which the extension, on a tab this client cannot write, only while the tab is not shown; there find scrolls
    # the page back afterwards: how far it scrolled each target (#449).
    scrolled_back = None
    if load_more:
        permission = k._post("/api/tab-write-check", {"tabId": _current_tab, "writeAction": "find", "loadMore": True})
        if k._failed(permission):
            return permission
        listed = k._get("/api/tabs")
        tab = None if k._failed(listed) else next(
            (tab for tab in listed.get("tabs") or [] if tab.get("id") == _current_tab), None)
        if tab is not None and not _writable(tab):
            scrolled_back = {}
    urls = _url_query(text, regex)
    result = _find_snapshot()
    if k._failed(result):
        return result
    lines = (result.get("snapshot") or "").split("\n")
    # load_more (#404): scroll to the bottom until the query matches, the page stops changing or the budget is spent.
    scrolls, ended = 0, False
    try:
        while load_more and scrolls < FIND_LOAD_MORE_SCROLLS and not any(
                line and (urls or filename or not _URL_LINE.match(line)) and matches(line) for line in lines):
            scrolled = k._post("/api/scroll", k._request_body({"direction": "bottom", "loadMore": True},
                                                              _current_tab, confirm_token=confirm_token))
            if k._failed(scrolled):
                return scrolled
            if scrolled_back is not None:
                target = scrolled.get("target") or "window"
                scrolled_back[target] = scrolled_back.get(target, 0) + (scrolled.get("scrolled_by") or 0)
            scrolls += 1
            for _ in range(FIND_LOAD_MORE_POLLS):
                k._sleep(FIND_LOAD_MORE_POLL_SECONDS)
                result = _find_snapshot()
                if k._failed(result):
                    return result
                after = (result.get("snapshot") or "").split("\n")
                if after != lines:
                    lines = after
                    break
            else:
                ended = True
                break
    finally:
        _scroll_back(scrolled_back)
    indent = [len(line) - len(line.lstrip(" ")) for line in lines]

    def ancestors(i):
        path, depth = [], indent[i]
        for j in range(i - 1, -1, -1):
            if indent[j] < depth:
                path.insert(0, j)
                depth = indent[j]
        return path

    if filename:
        found = [{"path": [lines[j].strip() for j in ancestors(i)], "lines": lines[max(0, i - 2):i + 3]}
                 for i, line in enumerate(lines) if line and matches(line)]
        text_out = "\n\n".join("\n".join([" > ".join(m["path"]) or "(root)", *m["lines"]]) for m in found)
        return {**_saved(filename, text_out), "count": len(found), **_loaded_more(load_more, scrolls, ended, found)}
    hits = [i for i, line in enumerate(lines) if line and (urls or not _URL_LINE.match(line)) and matches(line)]
    hit = set(hits)
    blocks: dict[tuple, dict] = {}
    for i in hits:
        path = ancestors(i)
        block = blocks.setdefault(tuple(lines[j].strip() for j in path), {"first": i, "shown": {}})
        # The window stays inside the match's container, so it does not repeat a neighbor block's lines.
        top = indent[path[-1]] if path else -1
        start = end = i
        while start > max(0, i - 2) and indent[start - 1] > top:
            start -= 1
        while end < min(len(lines) - 1, i + 2) and indent[end + 1] > top:
            end += 1
        for j in range(start, end + 1):
            # A /url line is shown only as the URL of a matched link (or itself matched).
            if lines[j] and (not _URL_LINE.match(lines[j]) or j in hit or (j - 1) in hit):
                block["shown"].setdefault(j, set()).add(i)
    # Blocks by first match, line by line, until the next line would pass FIND_LIMIT once a match is listed.
    # A line already shown in an earlier block is not repeated, nor is context only for matches shown there.
    out, used, listed, emitted, full = [], 0, set(), set(), False
    for path, block in sorted(blocks.items(), key=lambda item: item[1]["first"]):
        shown = sorted(j for j, by in block["shown"].items() if j not in emitted and not by <= emitted)
        entry = {"path": list(path), "lines": []}
        cost = len(json.dumps(entry, ensure_ascii=False))
        last_hit, keep = None, 0
        for n, j in enumerate(shown):
            rows = (["  …"] if n and j != shown[n - 1] + 1 else []) + [("> " if j in hit else "  ") + lines[j]]
            row_cost = sum(len(json.dumps(row, ensure_ascii=False)) + 2 for row in rows)
            if used + cost + row_cost > FIND_LIMIT and listed:
                # Cut after the last listed match's own context, not before an unlisted one.
                entry["lines"] = entry["lines"][:keep]
                full = True
                break
            entry["lines"] += rows
            cost += row_cost
            emitted.add(j)
            if j in hit:
                listed.add(j)
                last_hit = j
            if last_hit is not None and j <= last_hit + 2:
                keep = len(entry["lines"])
        if entry["lines"]:
            out.append(entry)
            used += cost
        if full:
            break
    response = {"count": len(hits), "blocks": out, **_loaded_more(load_more, scrolls, ended, hits)}
    if not hits and not load_more:
        response["hint"] = FIND_NO_MATCH_HINT
    if len(listed) < len(hits):
        response.update(truncated=True, shown=len(listed),
                        hint=f"Showing {len(listed)} of {len(hits)} matches. Narrow text or regex, snapshot a block's "
                             "path ref as target, or set filename to save every match.")
    return response


@_core
def browser_fill_form(fields: list[dict], confirm_token: str | None = None) -> dict:
    # Fields that cannot be filled fail before any is, so the form is not left half filled.
    for field in fields:
        if not isinstance(field.get("target"), str):
            return {"error": "Each field needs a target", "field": field.get("name"), "filled": []}
        if field.get("type") not in _FIELD_TYPES:
            return {"error": f"Unknown field type: {field.get('type')}", "field": field.get("name"), "filled": []}
    # A repeat starts at the held field: the fields before it were filled (#376).
    hold = repeat_hold.get()
    filled, last = list(hold.get("filled") or []) if hold else [], {}
    for i, field in enumerate(fields):
        if i < len(filled):
            continue
        target, kind, value = field["target"], field["type"], field.get("value")
        element = field.get("element") or field.get("name")
        selector, ref = _selector(target)
        # One delta for all fields (#348): the first field records the baseline, and only the
        # last one waits for the page and snapshots it. A repeat keeps each field's own, so the
        # held field's request is the one the user approved, and the first run's baseline stays.
        snapshot = {} if len(fields) == 1 else (
            {"includeSnapshot": False, "deltaBaseline": True} if i == 0
            else {"includeSnapshot": False} if i < len(fields) - 1 else {"keepBaseline": True})
        if kind in ("textbox", "slider"):
            last = k._post_action("/api/fill", k._request_body(
                {"selector": selector, "value": str(value), **snapshot}, _current_tab, ref, element, confirm_token))
        elif kind in ("checkbox", "radio"):
            last = k._post_action("/api/check", k._request_body(
                {"selector": selector, "checked": str(value).lower() == "true", **snapshot},
                _current_tab, ref, element, confirm_token))
        else:
            last = _select(target, [str(value)], element, confirm_token, snapshot)
        if k._failed(last):
            return {**last, "field": field.get("name"), "filled": filled}
        filled.append(field.get("name"))
    return {**last, "ok": True, "filled": filled}


def _key(key: str) -> tuple[str, dict | None]:
    """A Playwright key ("Control+Shift+A") as Kitsune's key and modifiers."""
    *mods, name = key.split("+") if len(key) > 1 and not key.endswith("+") else [key]
    if not name or any(mod not in _MODIFIERS for mod in mods):
        return key, None
    return name, {_MODIFIERS[mod]: True for mod in mods} or None


@_core
def browser_press_key(key: str, confirm_token: str | None = None, repeat: int = 1) -> dict:
    name, modifiers = _key(key)
    return k.browser_keypress(key=name, modifiers=modifiers, tab_id=_current_tab, confirm_token=confirm_token,
                              repeat=repeat)


@_core
def browser_type(target: str, text: str, element: str | None = None, submit: bool | None = None,
                 slowly: bool | None = None, confirm_token: str | None = None) -> dict:
    # The token reaches both requests: an ask-before-act token for the Enter passes the text request unless
    # ask-before-act holds the text too (a payment-like page), which then rejects it as a mismatch.
    # A repeat for the Enter skips the text, which was typed before it was held (#376).
    hold = repeat_hold.get()
    if not (submit and hold and hold["state"].get("action") == "keypress"):
        result = k.browser_type(text=text, mode="type" if slowly else "fill", tab_id=_current_tab, element=element,
                                confirm_token=confirm_token, **_target(target))
        if not submit or k._failed(result):
            return result
    result = k.browser_keypress(key="Enter", tab_id=_current_tab, element=element, confirm_token=confirm_token,
                                **_target(target))
    # The text is in the field when the Enter fails (a page that replaced the input as it was typed leaves
    # the ref stale), so repeating the call would type it twice (#387). A hold keeps its shape: approving
    # it repeats the call from the Enter.
    if k._failed(result) and result.get("code") != "needs_user":
        return {**result, "retryable": False, "state": {**(result.get("state") or {}), "typed": True},
                "hint": "The text was typed; only the Enter after it failed. Do not call browser_type again. "
                        "Take a browser_snapshot to check the field and page, then, if it was not submitted, "
                        "press Enter with browser_press_key, which acts on the focused field (click the "
                        "field's new ref first if it lost focus)."}
    return result


@_core
def browser_navigate(url: str, confirm_token: str | None = None, tab_id: int | None = None) -> dict:
    return k.browser_navigate(url=url, tab_id=_current_tab if tab_id is None else tab_id,
                              confirm_token=confirm_token)


@_core
def browser_navigate_back(tab_id: int | None = None, confirm_token: str | None = None) -> dict:
    # pageText: the result carries a small page's text, as browser_navigate's does (#448).
    return k._post_action("/api/back", k._request_body({"pageText": True}, _current_tab if tab_id is None else tab_id,
                                                        confirm_token=confirm_token))


def _successful_static(entry: dict) -> bool:
    status = entry.get("responseStatus") or 0  # 0: unknown (cross-origin without Timing-Allow-Origin)
    return entry.get("initiator") in _STATIC and status < 400


@_core
def browser_network_requests(static: bool = False, filter: str | None = None, filename: str | None = None) -> dict:
    result = k._post("/api/capture-network", k._request_body({"op": "all"}, _current_tab))
    if k._failed(result):
        return result
    entries = [entry for entry in result.get("entries") or [] if static or not _successful_static(entry)]
    if filter:
        try:
            pattern = re.compile(filter)
        except re.error as e:
            return {"error": f"Invalid filter regex: {e}"}
        entries = [entry for entry in entries if pattern.search(entry.get("url") or "")]
    listed = [{"index": i, **entry} for i, entry in enumerate(entries, 1)]
    _requests[_current_tab] = listed
    if filename:
        lines = (f"{e['index']}. [{e.get('responseStatus') or '-'}] {e.get('initiator')} {e.get('url')}\n"
                 for e in listed)
        return {**_saved(filename, "".join(lines)), "count": len(listed)}
    return {"count": len(listed), "requests": listed}


@_core
def browser_network_request(index: int, part: str | None = None, filename: str | None = None) -> dict:
    listed = _requests.get(_current_tab)
    if not listed:
        return {"error": "No request list; call browser_network_requests first"}
    if not 1 <= index <= len(listed):
        return {"error": f"No request {index}; browser_network_requests listed {len(listed)}"}
    if part is not None:
        return _not_supported(f"browser_network_request part={part}",
                              "Kitsune reads requests from the page's resource timing, which has no "
                              "headers or bodies.")
    entry = listed[index - 1]
    if filename:
        return _saved(filename, json.dumps(entry, indent=2, ensure_ascii=False))
    return entry


@_core
def browser_run_code_unsafe(code: str | None = None, filename: str | None = None) -> dict:
    return _not_supported("browser_run_code_unsafe",
                          "Kitsune has no Playwright page; use browser_evaluate for page JavaScript.")


_IMAGE_SUFFIXES = {".png": "png", ".jpg": "jpeg", ".jpeg": "jpeg", ".webp": "webp"}


@_core
def browser_take_screenshot(scale: str = "css", element: str | None = None, target: str | None = None,
                            type: str | None = None, filename: str | None = None, fullPage: bool | None = None,
                            tab_id: int | None = None):
    # scale: the browser captures at its own pixel ratio. tab_id: a tab other than the current one, which
    # stays current; no capture shows a tab (#700).
    if target is not None and fullPage:
        return {"error": "fullPage cannot be used with element screenshots"}
    image_type = type or (_IMAGE_SUFFIXES.get(Path(filename).suffix.lower()) if filename else None) or "png"
    if image_type not in {"png", "jpeg"}:
        return _not_supported(f"browser_take_screenshot type={image_type}",
                              "Use type png or jpeg, or a .png, .jpg or .jpeg filename.")
    return k.browser_screenshot(full_page=bool(fullPage), tab_id=_current_tab if tab_id is None else tab_id,
                                element=element, save_to=str(_path(filename)) if filename else None,
                                format=image_type, **_target(target))


# Inline snapshots are capped (#262); one saved to a file is whole. The cut falls between
# blocks such as product cards (extension getSnapshot), and its guidance names core tools only.
SNAPSHOT_LIMIT = 12000
_TRUNCATED_LINE = "- … truncated; browser_find searches the rest"
_TRUNCATED_HINT = (f"Snapshot truncated at {SNAPSHOT_LIMIT:,} characters, between blocks. browser_find searches "
                   "the whole page; pass a ref from it or from this snapshot as target to read that part "
                   "(\"e12 >> ..\" reads its container), or set filename to save the whole snapshot.")


@_core
def browser_snapshot(target: str | None = None, filename: str | None = None, depth: float | None = None,
                     boxes: bool | None = None) -> dict:
    body = k._request_body({} if filename else {"maxChars": SNAPSHOT_LIMIT}, _current_tab)
    if target is not None:
        body.update(_target(target))
    if depth is not None:
        if depth < 0 or depth != int(depth):
            return {"error": "depth must be a non-negative integer"}
        body["maxDepth"] = int(depth)
    if boxes:
        body["boxes"] = True
    if not filename and target is None and depth is None and not boxes:
        # The whole page: one-line unchanged_since when the last action result carried it (#384).
        body["skipUnchanged"] = True
    result = k._post("/api/snapshot", body)
    if filename and not k._failed(result):
        return {**_saved(filename, result.get("snapshot") or ""),
                **{key: value for key, value in result.items() if key not in ("snapshot", "ok")}}
    if result.get("truncated") and "hint" in result and isinstance(result.get("snapshot"), str):
        # The extension's marker and hint name the full toolset's scope parameters.
        lines = result["snapshot"].split("\n")
        if lines[-1].startswith("- … truncated"):
            lines[-1] = _TRUNCATED_LINE
        result = {**result, "snapshot": "\n".join(lines), "hint": _TRUNCATED_HINT}
    return result


@_core
def browser_click(target: str, element: str | None = None, doubleClick: bool | None = None,
                  button: str | None = None, modifiers: list[str] | None = None,
                  confirm_token: str | None = None, hold_ms: int = 0) -> dict:
    if problem := k._pointer_ms_error("hold_ms", hold_ms):
        return problem
    _clicked[_current_tab] = target
    selector, ref = _selector(target)
    body = {"selector": selector}
    if modifiers:
        body["modifiers"] = modifiers
    if doubleClick:
        if button not in (None, "left"):
            return {"error": "doubleClick supports only the left button"}
        if hold_ms:
            return {"error": "hold_ms cannot be used with doubleClick"}
        return k._post_action("/api/double-click", k._request_body(body, _current_tab, ref, element, confirm_token))
    if button is not None:
        body["button"] = button
    if hold_ms:
        body["holdMs"] = hold_ms
    return k._held_click(k._post_action("/api/click", k._request_body(body, _current_tab, ref, element, confirm_token),
                                        pointer_ms=hold_ms), hold_ms)


@_core
def browser_drag(startTarget: str, endTarget: str, startElement: str | None = None,
                 endElement: str | None = None, confirm_token: str | None = None,
                 from_offset: list[float] | None = None, to_offset: list[float] | None = None) -> dict:
    # The extension reads refs given as the from/to selectors.
    return k.browser_drag(from_selector=startTarget, to_selector=endTarget, tab_id=_current_tab,
                          element=startElement, confirm_token=confirm_token, from_offset=from_offset,
                          to_offset=to_offset)


@_core
def browser_hover(target: str, element: str | None = None, duration_ms: int = 0, steps: int | None = None,
                  confirm_token: str | None = None) -> dict:
    return k.browser_hover(tab_id=_current_tab, element=element, duration_ms=duration_ms, steps=steps,
                           confirm_token=confirm_token, **_target(target))


def _select(target: str, values: list[str], element: str | None, confirm_token: str | None,
            snapshot: dict | None = None) -> dict:
    selector, ref = _selector(target)
    return k._post_action("/api/select-option", k._request_body(
        {"selector": selector, "values": values, **(snapshot or {})}, _current_tab, ref, element, confirm_token))


@_core
def browser_select_option(target: str, values: list[str], element: str | None = None,
                          confirm_token: str | None = None) -> dict:
    return _select(target, values, element, confirm_token)


# How long action=new url= waits for the page to load: kitsune.tools.browser_tabs' default.
NEW_TAB_TIMEOUT_MS = 15000


@_core
def browser_tabs(action: str, index: float | None = None, url: str | None = None,
                 confirm_token: str | None = None, tab_id: int | None = None, reason: str | None = None,
                 space: str | None = None) -> dict:
    global _current_tab
    if action == "request":
        if (index is None) == (tab_id is None):
            return {"error": "request requires exactly one of index or tab_id"}
        if index is not None:
            tab_id, error = _tab_at(index)
            if error:
                return error
        return k.browser_tabs("request", tab_id=tab_id, reason=reason, confirm_token=confirm_token)
    if tab_id is not None and action != "close":
        # Ignoring it would act on another tab than the one named (#481).
        return {"error": f"tab_id is not supported for action={action}; only close and request take it",
                "code": "invalid_argument", "retryable": False,
                "hint": "For select, pass index from browser_tabs action=list, not a tab ID. "
                        "Python browser.tab(id) instead uses an actual ID from browser.tabs()."}
    if action == "list":
        return _tab_list(permission_hint=True)
    if action == "new":
        # The new tab's index replaces the bridge's tabId, which no core tool needs for the current tab. With a
        # url, it waits for the load, and pageText makes the result carry a small page's text as
        # browser_navigate's (#448).
        if url is None and not space:
            result = k.browser_tabs("new", confirm_token=confirm_token)
        else:
            body = {"url": url if url is not None else "about:blank",
                    "wait": True, "timeout": NEW_TAB_TIMEOUT_MS, "pageText": True}
            if space:
                body["space"] = space
            result = k._post("/api/new-tab", k._request_body(body, confirm_token=confirm_token),
                             timeout=NEW_TAB_TIMEOUT_MS / 1000 + 10)
            k._noted_rendering(result.get("tabId"), result)
        if not isinstance(result.get("tabId"), int):
            return result
        _current_tab = result["tabId"]
        result = _with_current_tab({key: value for key, value in result.items() if key != "tabId"})
        return {**result, "index": result["tab"]["index"]} if "tab" in result else result
    if action == "select":
        if index is None:
            return {"error": "index is required for action=select", "code": "invalid_argument", "retryable": False,
                    "hint": "Use index from browser_tabs action=list. A Python tab ID is not this list index."}
        tab, error = _listed_tab(index)
        if error:
            return error
        # Every tab is readable, whoever owns it (#449): any tab becomes current, never shown.
        _current_tab = tab["id"]
        result = {"ok": True, "index": int(index)}
        if not _writable(tab):
            result.update(read_only=True, hint=(
                f"Reads work on tab {int(index)}, but this client cannot write it. To write, open your own tab "
                f"with browser_tabs action=new url={tab.get('url')}, or request this one with browser_tabs "
                "action=request."))
        return _with_current_tab(result)
    if action == "close":
        if index is not None and tab_id is not None:
            return {"error": "close takes index or tab_id, not both", "code": "invalid_argument",
                    "retryable": False}
        if index is not None:
            tab_id, error = _tab_at(index)
            if error:
                return error
        elif tab_id is not None:
            result = _tabs()
            if k._failed(result):
                return result
            if all(tab.get("id") != tab_id for tab in result.get("tabs") or []):
                return {"error": f"Tab id {tab_id} not found", "code": "not_found", "retryable": False,
                        "hint": "Use an index from browser_tabs action=list."}
        elif _current_tab is not None:
            tab_id = _current_tab
        else:
            # Never the window's active tab, usually the user's (#481, #303).
            return {"error": "close names no tab and there is no current tab, so nothing was closed",
                    "code": "no_current_tab", "retryable": False,
                    "hint": "Pass index from browser_tabs action=list to close a tab.",
                    "state": {"tool": "browser_tabs", "action": "close"}}
        result = k.browser_tabs("close", tab_id=tab_id, confirm_token=confirm_token)
        if not k._failed(result):
            _clicked.pop(tab_id, None)
            _requests.pop(tab_id, None)
            if tab_id == _current_tab:
                _current_tab = None
            return _with_tab_list(result)
        return result
    return {"error": "action must be list, new, close, select, or request"}


@_core
def browser_wait_for(time: float | None = None, text: str | None = None, textGone: str | None = None,
                     newOnly: bool = False, content: bool = False) -> dict:
    if time is None and text is None and textGone is None and not content:
        return {"error": "Either time, text or textGone must be provided"}
    result = {"ok": True}
    if content:
        result = k.browser_wait_for(content=True, tab_id=_current_tab)
        if k._failed(result):
            return result
    if time is not None:
        result = k.browser_wait_for(time=min(time, 30), tab_id=_current_tab)
        if k._failed(result):
            return result
    if textGone is not None:
        result = k.browser_wait_for(text_gone=textGone, tab_id=_current_tab)
        if k._failed(result):
            return result
    if text is not None:
        result = k.browser_wait_for(text=text, tab_id=_current_tab, new_only=newOnly)
        if result.get("already_present"):
            result["hint"] = "Already on the page; newOnly waits for a new occurrence."
    return result
