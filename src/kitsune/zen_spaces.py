"""Zen's spaces, read from the profile, and the routing rules a WebExtension needs to target one.

Zen exposes no space API to extensions, and `browser.tabs.query` lists the active space only.
Two facts are readable from the profile instead: the spaces themselves (name, id and the
container each is bound to) live in `zen-sessions.jsonlz4`, and a tab's space lives in the same
file's `tabs[].zenWorkspace`, which is a snapshot from the last save rather than live state.

Placement uses Zen's own Space Routing. Rules match URLs, never containers, so a tab that must
land in a named space opens at a marker URL first (`about:blank#kitsune-space=<cookie id>;`) and
one rule per container-bound space sends that marker to the space. Rules are read by Zen at
startup, which is why writing them reports that a restart is required instead of pretending the
next open will work.
"""

from __future__ import annotations

import json
import os
import shutil
import threading
import time
import uuid
from pathlib import Path

MARKER_NAMESPACE = "kitsune-space"
ROUTING_FILE = "zen-space-routing.jsonlz4"
SESSIONS_FILE = "zen-sessions.jsonlz4"
FORCE_PREF = "zen.workspaces.force-container-workspace"

_MAGIC = b"mozLz40\0"
_write_lock = threading.Lock()


class SpaceError(Exception):
    """A space cannot be resolved or targeted. code is machine-readable for the bridge."""

    def __init__(self, message: str, code: str, hint: str | None = None, state: dict | None = None):
        super().__init__(message)
        self.code = code
        self.hint = hint
        self.state = state or {}


def zen_root() -> Path:
    override = os.environ.get("ZEN_ROOT")
    if override:
        return Path(override).expanduser()
    home = Path.home()
    if os.uname().sysname == "Darwin":
        return home / "Library" / "Application Support" / "zen"
    return home / ".zen"


def resolve_profile(override: str | None = None) -> Path:
    """The profile Zen actually runs: the Install section's Default, else the freshest prefs.js."""
    if override:
        path = Path(override).expanduser()
        if not (path / "prefs.js").is_file():
            raise SpaceError(f"No Zen profile at {path}", "zen_profile_missing")
        return path
    root = zen_root()
    ini = root / "profiles.ini"
    candidates: list[Path] = []
    if ini.is_file():
        text = ini.read_text(encoding="utf-8", errors="replace")
        for block in text.split("[")[1:]:
            if not block.startswith("Install"):
                continue
            for line in block.splitlines():
                if line.startswith("Default="):
                    candidates.append(root / line.split("=", 1)[1].strip())
        if not candidates:
            for line in text.splitlines():
                if line.startswith("Path="):
                    candidates.append(root / line.split("=", 1)[1].strip())
    live = [path for path in candidates if (path / "prefs.js").is_file()]
    if not live:
        raise SpaceError(f"No Zen profile with a prefs.js under {root}", "zen_profile_missing")
    return max(live, key=lambda path: (path / "prefs.js").stat().st_mtime)


# mozlz4 is "mozLz40\0", a uint32 little-endian decompressed size, then one LZ4 block. Zen writes
# files this way; reading and writing both go through here so a round trip can be verified before
# a write replaces anything.

def mozlz4_decode(data: bytes) -> bytes:
    if not data.startswith(_MAGIC):
        raise ValueError("not a mozlz4 file")
    size = int.from_bytes(data[8:12], "little")
    src = data[12:]
    out = bytearray(size)
    i = o = 0
    while i < len(src):
        token = src[i]
        i += 1
        literals = token >> 4
        if literals == 15:
            while True:
                extra = src[i]
                i += 1
                literals += extra
                if extra != 255:
                    break
        out[o:o + literals] = src[i:i + literals]
        i += literals
        o += literals
        if i >= len(src):
            break
        offset = src[i] | (src[i + 1] << 8)
        i += 2
        length = token & 0xF
        if length == 15:
            while True:
                extra = src[i]
                i += 1
                length += extra
                if extra != 255:
                    break
        length += 4
        start = o - offset
        for k in range(length):
            out[o + k] = out[start + k]
        o += length
    return bytes(out[:o])


def mozlz4_encode(payload: bytes) -> bytes:
    """Literal-only LZ4 block: valid, and enough for a rules file of a few kilobytes."""
    n = len(payload)
    if n < 15:
        block = bytes([n << 4]) + payload
    else:
        ext = bytearray()
        remaining = n - 15
        while remaining >= 255:
            ext.append(255)
            remaining -= 255
        ext.append(remaining)
        block = bytes([0xF0]) + bytes(ext) + payload
    return _MAGIC + n.to_bytes(4, "little") + block


def _decode_json(path: Path) -> dict:
    return json.loads(mozlz4_decode(path.read_bytes()).decode("utf-8"))


def _encode_json(doc: dict) -> bytes:
    raw = json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    data = mozlz4_encode(raw)
    if mozlz4_decode(data) != raw:
        raise SpaceError("Refusing to write: the mozlz4 round trip did not match", "zen_rules_encode_failed")
    return data


def read_spaces(profile: Path) -> list[dict]:
    """Spaces as Zen stores them. container is a userContextId; 0 means the default jar."""
    path = profile / SESSIONS_FILE
    if not path.is_file():
        raise SpaceError(f"{path.name} is missing; Zen has not written its session yet", "zen_sessions_missing")
    spaces = _decode_json(path).get("spaces") or []
    return [
        {
            "name": space.get("name") or "(unnamed)",
            "uuid": space.get("uuid"),
            "container": int(space.get("containerTabId") or 0),
            "cookieStoreId": f"firefox-container-{int(space.get('containerTabId') or 0)}"
            if int(space.get("containerTabId") or 0) else None,
        }
        for space in spaces
        if space.get("uuid")
    ]


def read_containers(profile: Path) -> list[dict]:
    path = profile / "containers.json"
    if not path.is_file():
        return []
    identities = json.loads(path.read_text(encoding="utf-8")).get("identities") or []
    return [
        {
            "name": identity.get("name") or identity.get("l10nId") or "(unnamed)",
            "userContextId": int(identity.get("userContextId") or 0),
            "cookieStoreId": f"firefox-container-{int(identity.get('userContextId') or 0)}",
        }
        for identity in identities
        if identity.get("public", True) and identity.get("userContextId")
    ]


def marker_reference(cookie_store_id: str) -> str:
    # Zen's "contains" rules are substring matches; the trailing ";" keeps container-1 from
    # claiming containers 10-19.
    return f"{MARKER_NAMESPACE}={cookie_store_id};"


def marker_url(cookie_store_id: str) -> str:
    return f"about:blank#{marker_reference(cookie_store_id)}"


def read_rules(profile: Path) -> tuple[list[dict], str | None]:
    """The routes Zen has, and the default external route. ([], None) when there is no file."""
    path = profile / ROUTING_FILE
    if not path.is_file():
        return [], None
    doc = _decode_json(path)
    return list(doc.get("routes") or []), doc.get("defaultRouteExternal")


def _wanted_rules(profile: Path) -> list[dict]:
    """One rule per container bound to exactly one space. Two spaces on one jar cannot be told apart."""
    spaces = read_spaces(profile)
    rules = []
    for space in spaces:
        if not space["container"]:
            continue
        bound = [s for s in spaces if s["container"] == space["container"]]
        if len(bound) != 1:
            continue
        rules.append({
            "reference": marker_reference(space["cookieStoreId"]),
            "openIn": space["uuid"],
            "matchType": "contains",
            "space": space["name"],
        })
    return rules


def _ours(rule: dict) -> bool:
    return str(rule.get("reference") or "").startswith(MARKER_NAMESPACE)


def rule_health(profile: Path) -> dict:
    """Which targetable spaces have a working rule, and which spaces cannot be targeted at all."""
    spaces = read_spaces(profile)
    rules, _ = read_rules(profile)
    problems = []
    targets = []
    for space in spaces:
        wanted = marker_reference(space["cookieStoreId"]) if space["cookieStoreId"] else None
        if not wanted:
            targets.append({**space, "targetable": False, "rule": "space_has_no_container"})
            continue
        bound = [s for s in spaces if s["container"] == space["container"]]
        rule = next((r for r in rules if r.get("reference") == wanted), None)
        if len(bound) != 1:
            targets.append({**space, "targetable": False, "rule": "container_shared_by_spaces"})
            problems.append(f"{space['name']}: its container is bound to more than one space")
        elif rule is None:
            targets.append({**space, "targetable": False, "rule": "rule_missing"})
        elif rule.get("openIn") != space["uuid"]:
            targets.append({**space, "targetable": False, "rule": "rule_points_elsewhere"})
            problems.append(f"{space['name']}: its marker rule opens {rule.get('openIn')}")
        else:
            targets.append({**space, "targetable": True, "rule": "ok"})
    return {
        "spaces": targets,
        "rules_written": any(t.get("targetable") for t in targets),
        "problems": problems,
        "install_needed": any(t.get("rule") == "rule_missing" for t in targets),
    }


def install_rules(profile: Path) -> dict:
    """Write our marker rules, keeping every rule that is not ours. Reports whether Zen must restart."""
    wanted = _wanted_rules(profile)
    if not wanted:
        raise SpaceError("No space is bound to a single container, so no space can be targeted",
                         "space_has_no_container",
                         "Bind a container to a space in Zen's space settings, then retry.")
    with _write_lock:
        rules, default_external = read_rules(profile)
        kept = [rule for rule in rules if not _ours(rule)]
        existing = {rule.get("reference"): rule for rule in rules if _ours(rule)}
        added, updated = 0, 0
        for rule in wanted:
            current = existing.get(rule["reference"])
            if current and current.get("openIn") == rule["openIn"]:
                kept.append({k: v for k, v in current.items() if k != "space"})
                continue
            if current:
                updated += 1
            else:
                added += 1
            kept.append({"id": str(uuid.uuid4()), "reference": rule["reference"],
                         "openIn": rule["openIn"], "matchType": rule["matchType"]})
        path = profile / ROUTING_FILE
        if added or updated:
            if path.is_file():
                backup = path.with_suffix(path.suffix + f".bak-{time.strftime('%Y%m%d-%H%M%S')}")
                shutil.copy2(path, backup)
            path.write_bytes(_encode_json({"routes": kept,
                                           "defaultRouteExternal": default_external or "most-recent-space"}))
            # Read back what Zen will read, so a corrupt write is caught here and not at startup.
            if len(read_rules(profile)[0]) != len(kept):
                raise SpaceError("The routing file did not read back as written", "zen_rules_write_failed")
    return {"added": added, "updated": updated, "spaces": [rule["space"] for rule in wanted],
            "restart_required": bool(added or updated)}


def resolve_space(name_or_uuid: str, profile: Path | None = None) -> dict:
    profile = profile or resolve_profile()
    spaces = read_spaces(profile)
    wanted = str(name_or_uuid).strip()
    match = next((s for s in spaces if s["uuid"] == wanted), None) or \
        next((s for s in spaces if s["name"].casefold() == wanted.casefold()), None)
    if match is None:
        names = ", ".join(space["name"] for space in spaces) or "none"
        raise SpaceError(f"No Zen space named {name_or_uuid!r}. Spaces: {names}", "space_not_found",
                         "Use one of the names browser_status reports, or omit space to use the current space.",
                         {"spaces": [space["name"] for space in spaces]})
    if not match["cookieStoreId"]:
        raise SpaceError(f"Zen space {match['name']!r} has no container, and placement is routed by URL",
                         "space_has_no_container",
                         f"Bind a container to {match['name']!r} in Zen's space settings, or open the tab "
                         "in the current space by omitting space.",
                         {"space": match["name"]})
    return match


def summary(profile: Path | None = None) -> dict:
    """A browser_status block: spaces, whether each can be targeted, and the rule health."""
    try:
        profile = profile or resolve_profile()
        health = rule_health(profile)
        spaces = [{key: value for key, value in space.items() if key != "cookieStoreId"}
                  for space in health["spaces"]]
        return {
            "profile": str(profile),
            "spaces": spaces,
            "install_needed": health["install_needed"],
            "problems": health["problems"],
            "note": "A tab opens in the current space unless browser_tabs action=new names a space.",
        }
    except SpaceError as error:
        return {"error": str(error), "code": error.code, "hint": error.hint}
    except Exception as error:  # the status tool must never fail because the profile is odd
        return {"error": str(error), "code": "zen_spaces_unavailable"}
