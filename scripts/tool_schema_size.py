"""Report the compact JSON size of Kitsune's enabled MCP tool definitions.

    uv run python scripts/tool_schema_size.py           # table, with deltas vs the snapshot
    uv run python scripts/tool_schema_size.py --json    # machine-readable sizes
    uv run python scripts/tool_schema_size.py --update  # rewrite the committed snapshots

Tool definitions are resent with every model request, so their size is per-request
context (#88, #31). Sizes are characters of compact JSON (no whitespace, non-ASCII
kept) for every core tool of the legacy surface (KITSUNE_SCRIPTING=0), which are Playwright MCP's core tools:
`total` is the whole definition as listed by tools/list, `description` and `inputSchema`
are those fields alone. Characters are not tokenizer counts. Some clients send only the
first paragraph of each description (#135), so `firstParagraph` is that part of the
description and `firstParagraphTotal` the definition as such a client sends it.
tests/test_tool_schema_size.py fails when the sizes differ from tests/tool_schema_sizes.json,
so every change to the definitions shows up in review as a snapshot diff, and when a
total or a single tool grows past its budget below, in either view, which only a
deliberate bump raises. The server instructions are resent with every request too, so
the table ends with their size, and the test fails when they grow past
INSTRUCTIONS_BUDGETS (#386).

The default code-first surface (KITSUNE_SCRIPTING=1, #525) is what agents get, so it is
measured the same way (#691): every tool its tools/list publishes, snapshot in
tests/tool_schema_sizes_code_first.json, its total under CODE_FIRST_TOTAL_BUDGET and each
tool under CODE_FIRST_TOOL_BUDGET (full view; browser_run_python has no blank line, so
truncating clients send all of it). Tools it lists only once a session needs them
(browser_recover, #698) are marked onDemand: the total at session start leaves them out, and
CODE_FIRST_AFTER_STOP_BUDGET covers the list with them.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import subprocess
import sys
from pathlib import Path

SNAPSHOT = Path(__file__).resolve().parent.parent / "tests" / "tool_schema_sizes.json"
CODE_FIRST_SNAPSHOT = SNAPSHOT.with_name("tool_schema_sizes_code_first.json")

# Ceilings in compact JSON characters (#88). Growth past one fails the size test; raise it
# deliberately, with the reason in the change, rather than alongside a snapshot update.
# The core tools are Playwright MCP's, published verbatim (playwright_tools.json), plus Kitsune's
# browser_resume and browser_ask_user (#376). The core budgets sit just above their size (about 60
# characters, about 4% of Kitsune's two tools, after #405 trimmed those to 1,377 characters), so a
# refresh of that file that grows it needs a deliberate raise that shows what Playwright's growth costs.
# browser_take_screenshot's tab_id (#700) and what browser_tabs new returns (#701) took 50 of them: 3 are left.
# +100 for browser_tabs' space parameter: naming a Zen space is the point of this fork, and the
# parameter cannot be moved to another tool without leaving the change invisible to the agent.
TOTAL_BUDGETS = {"core": 21_900}
FIRST_PARAGRAPH_BUDGETS = {"core": 21_900}
TOOL_BUDGET = 3_000  # any single core tool, full view
# Characters of the legacy server instructions with the default read-only user-tab permission,
# which makes them longest. About 5% headroom (#405), well within v0.7.1's 747 characters. Do not
# drop permission/recovery rules to fit: a rule may leave the instructions only when the result
# that needs it says it in its hint.
# The code-first instructions were 627 characters after #691 and 452 after #698 left a script's
# default tab and reading, acting and waiting in one call to browser_run_python's description. They
# are 410 since #698 moved tab management into scripts, which took browser_tabs new and select out of
# them: about 5% headroom again.
INSTRUCTIONS_BUDGETS = {"legacy": 590, "code-first": 430}
# The code-first surface (#691): 8,655 characters of definitions before #691, 5,914 after it,
# when browser_run_python's description became a signature sheet and its caveats moved to
# docstrings and to the errors raised when the mistake happens. Two lines stayed after the local
# fixtures cost calls without them: a tab a script opens is reached with browser.tab(id), and
# handle_dialogs goes before a confirm to accept. #700 and #701 added 88 characters: 6,019.
# #698 made browser_resume, browser_ask_user and browser_tools_call (2,129 characters) the actions of
# one tool, browser_recover (1,515), and moved "an MCP restart clears the current tab" from the
# instructions to browser_run_python's description (28): 5,433, with about 1.4% headroom.
# #698 then left browser_recover out of tools/list until a session needs it: 3,918 at session start,
# with the same 77 characters of headroom. The list after a stop kept the budget the four had.
# #698 then moved screenshots and tab management into scripts: browser_take_screenshot (860) left
# tools/list, browser_tabs lists only the handoff request (731 -> 513), and browser_run_python says how
# a script returns an image (+1 net): 2,841 at session start and 4,356 after a stop, each with the same
# 77 characters of headroom.
CODE_FIRST_TOTAL_BUDGET = 2_918
CODE_FIRST_AFTER_STOP_BUDGET = 4_433
CODE_FIRST_TOOL_BUDGET = 2_330  # any single code-first tool; browser_run_python is the largest


def _compact(value) -> int:
    return len(json.dumps(value, separators=(",", ":"), ensure_ascii=False))


def first_paragraph(description: str) -> str:
    """The description up to its first blank line, as truncating clients send it (#135)."""
    return re.split(r"\n[ \t]*\n", description, maxsplit=1)[0]


def measure(code_first: bool = False) -> dict:
    """Sizes of every core tool, or of every tool the code-first surface lists, at session start or
    on demand (onDemand). The server reads KITSUNE_SCRIPTING at import, so one process measures one
    surface."""
    os.environ["KITSUNE_SCRIPTING"] = "1" if code_first else "0"  # legacy: the surface TOTAL_BUDGETS cover (#525)
    from kitsune.server import GATEWAY_TOOLS, ON_DEMAND_TOOLS, mcp

    tools = {}
    on_demand = [tool for name, tool in asyncio.run(mcp.all_tools()).items() if code_first and name in ON_DEMAND_TOOLS]
    for tool in [*asyncio.run(mcp.list_tools()), *on_demand]:
        if tool.name in GATEWAY_TOOLS and not code_first:
            continue
        definition = tool.model_dump(mode="json", exclude_none=True)
        first = first_paragraph(definition.get("description", ""))
        tools[tool.name] = {
            "description": _compact(definition.get("description", "")),
            "firstParagraph": _compact(first),
            "inputSchema": _compact(definition["inputSchema"]),
            "total": _compact(definition),
            "firstParagraphTotal": _compact({**definition, "description": first}),
            **({"onDemand": True} if tool in on_demand else {}),
        }
    return dict(sorted(tools.items()))


def measure_code_first() -> dict:
    """measure(code_first=True), in a new process."""
    return json.loads(subprocess.run([sys.executable, __file__, "--json", "--code-first"],
                                     capture_output=True, text=True, check=True).stdout)


def measure_instructions() -> dict:
    """Characters of the legacy and code-first server instructions. They are built at import from
    the environment, so this imports the server anew for each."""
    env = {key: value for key, value in os.environ.items() if key != "KITSUNE_USER_TABS"}
    script = "from kitsune import server; print(len(server.mcp._mcp_server.instructions))"
    return {mode: int(subprocess.run([sys.executable, "-c", script], env={**env, "KITSUNE_SCRIPTING": value},
                                     capture_output=True, text=True, check=True).stdout)
            for mode, value in (("legacy", "0"), ("code-first", "1"))}


def instructions_over_budget(sizes: dict) -> list[str]:
    """Instructions that exceed INSTRUCTIONS_BUDGETS."""
    return [f"instructions ({mode}): {size} > budget {INSTRUCTIONS_BUDGETS[mode]}"
            for mode, size in sizes.items() if size > INSTRUCTIONS_BUDGETS[mode]]


def totals(tools: dict, names=None) -> dict:
    selected = [sizes for name, sizes in tools.items() if names is None or name in names]
    return {field: sum(sizes.get(field, 0) for sizes in selected)
            for field in ("description", "firstParagraph", "inputSchema", "total", "firstParagraphTotal")
            } | {"tools": len(selected)}


def selections() -> dict:
    """Tool names behind each budgeted total; None is every core tool."""
    return {"core": None}


# Budgeted views: the field each one totals and its ceilings.
VIEWS = {"full": ("total", TOTAL_BUDGETS), "first paragraph": ("firstParagraphTotal", FIRST_PARAGRAPH_BUDGETS)}


def over_budget(tools: dict) -> list[str]:
    """Totals and tools whose size exceeds TOTAL_BUDGETS, FIRST_PARAGRAPH_BUDGETS or TOOL_BUDGET."""
    problems = [f"{label} ({view}): {size} > budget {budgets[label]}"
                for view, (field, budgets) in VIEWS.items()
                for label, names in selections().items()
                if (size := totals(tools, names)[field]) > budgets[label]]
    return problems + [f"{name}: {sizes['total']} > per-tool budget {TOOL_BUDGET}"
                       for name, sizes in tools.items() if sizes["total"] > TOOL_BUDGET]


def at_start(tools: dict) -> dict:
    """The code-first tools tools/list has when a session starts: all but the onDemand ones."""
    return {name: sizes for name, sizes in tools.items() if not sizes.get("onDemand")}


def code_first_over_budget(tools: dict) -> list[str]:
    """The code-first totals and tools whose full size exceeds CODE_FIRST_TOTAL_BUDGET (at session
    start), CODE_FIRST_AFTER_STOP_BUDGET (with the onDemand tools) or CODE_FIRST_TOOL_BUDGET."""
    start, after_stop = totals(at_start(tools))["total"], totals(tools)["total"]
    problems = [f"code-first: {start} > budget {CODE_FIRST_TOTAL_BUDGET}"] if start > CODE_FIRST_TOTAL_BUDGET else []
    if after_stop > CODE_FIRST_AFTER_STOP_BUDGET:
        problems.append(f"code-first after a stop: {after_stop} > budget {CODE_FIRST_AFTER_STOP_BUDGET}")
    return problems + [f"code-first {name}: {sizes['total']} > per-tool budget {CODE_FIRST_TOOL_BUDGET}"
                       for name, sizes in tools.items() if sizes["total"] > CODE_FIRST_TOOL_BUDGET]


def report(tools: dict, snapshot: dict, code_first: dict, code_first_snapshot: dict) -> str:
    def delta(now: int, before: int | None) -> str:
        return "new" if before is None else f"{now - before:+d}" if now != before else ""

    lines = [f"{'tool':<32}{'description':>12}{'first ¶':>9}{'inputSchema':>12}{'total':>8}{'Δ':>7}"
             f"{'first ¶ total':>14}{'Δ':>7}"]

    def row(heading: str, now: dict, before: dict) -> str:
        return (f"{heading:<32}{now['description']:>12}{now['firstParagraph']:>9}{now['inputSchema']:>12}"
                f"{now['total']:>8}{delta(now['total'], before.get('total')):>7}"
                f"{now['firstParagraphTotal']:>14}"
                f"{delta(now['firstParagraphTotal'], before.get('firstParagraphTotal')):>7}")

    for name, sizes in tools.items():
        lines.append(row(name, sizes, snapshot.get(name, {})))
    for label, names in selections().items():
        now, before = totals(tools, names), totals(snapshot, names)
        lines.append(row(f"{label} ({now['tools']} tools)", now, before)
                     + f"  budgets {TOTAL_BUDGETS[label]} / {FIRST_PARAGRAPH_BUDGETS[label]}")
    lines.append(f"per-tool budget {TOOL_BUDGET} (full view)")
    removed = sorted(set(snapshot) - set(tools))
    if removed:
        lines.append("removed since snapshot: " + ", ".join(removed))
    lines.append("code-first surface (default):")
    for name, sizes in code_first.items():
        heading = f"{name} (on demand)" if sizes.get("onDemand") else name
        lines.append(row(heading, sizes, code_first_snapshot.get(name, {})))
    now, before = totals(at_start(code_first)), totals(at_start(code_first_snapshot))
    lines.append(row(f"code-first ({now['tools']} tools)", now, before)
                 + f"  budget {CODE_FIRST_TOTAL_BUDGET}, per tool {CODE_FIRST_TOOL_BUDGET} (full view)")
    now, before = totals(code_first), totals(code_first_snapshot)
    lines.append(row(f"code-first after a stop ({now['tools']})", now, before)
                 + f"  budget {CODE_FIRST_AFTER_STOP_BUDGET}")
    removed = sorted(set(code_first_snapshot) - set(code_first))
    if removed:
        lines.append("removed since code-first snapshot: " + ", ".join(removed))
    instructions = measure_instructions()
    lines.append("instructions (characters): " + ", ".join(
        f"{mode} {size} / budget {INSTRUCTIONS_BUDGETS[mode]}" for mode, size in instructions.items()))
    lines += ["OVER BUDGET " + problem for problem in over_budget(tools) + code_first_over_budget(code_first)
              + instructions_over_budget(instructions)]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--json", action="store_true", help="print sizes as JSON")
    mode.add_argument("--update", action="store_true",
                      help=f"write sizes to {SNAPSHOT.name} and {CODE_FIRST_SNAPSHOT.name}")
    parser.add_argument("--code-first", action="store_true", help="with --json: the code-first surface's sizes")
    args = parser.parse_args(argv)
    if args.code_first and not args.json:
        parser.error("--code-first needs --json")
    tools = measure(code_first=args.code_first)
    if args.json:
        print(json.dumps(tools, indent=2))
        return 0
    code_first = measure_code_first()
    if args.update:
        for path, sizes in ((SNAPSHOT, tools), (CODE_FIRST_SNAPSHOT, code_first)):
            path.write_text(json.dumps(sizes, indent=2) + "\n")
            print(f"wrote {path}")
    else:
        load = lambda path: json.loads(path.read_text()) if path.exists() else {}  # noqa: E731
        print(report(tools, load(SNAPSHOT), code_first, load(CODE_FIRST_SNAPSHOT)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
