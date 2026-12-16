#!/usr/bin/env python3
"""Static cross-plugin contract check for Sato's six lean Pi plugins.

Usage: python3 contract.py [root]   # root contains the six repo dirs
Default root: current directory. Exit 1 on any FAIL.
Catches renames/threshold drift that no single repo's tests can see.
"""
import re, sys
from pathlib import Path

ROOT = Path(sys.argv[1] if len(sys.argv) > 1 else ".")
REPOS = {
    "billion": "billion-context-pi-lean",
    "subagents": "pi-subagents-lean",
    "ask": "rpiv-ask-user-question-lean",
    "todo": "rpiv-todo-lean",
    "docs-slim": "pi-docs-slim",
    "codegraph": "pi-codegraph-lean",
}
fails = []

def read(repo, *parts):
    p = ROOT / REPOS[repo] / Path(*parts)
    if not p.exists():
        fails.append(f"{repo}: missing {p.relative_to(ROOT)}")
        return ""
    return p.read_text(errors="replace")

def check(name, ok, detail=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        fails.append(name)

def const_int(src, name):
    m = re.search(rf"{name}\s*=\s*([\d_]+)", src)
    return int(m.group(1).replace("_", "")) if m else None

sub = read("subagents", "index.ts")
ask = read("ask", "index.ts")
todo = read("todo", "index.ts")
lean_tools = read("docs-slim", "extensions/lean-tools.ts")
codegraph = read("codegraph", "extensions/codegraph.ts")
billion = read("billion", "lean/index.ts")

# 1. docs/units|tasks path convention agrees in all three guards
check("handoff path: subagents HANDOFF_PATH covers tasks+units",
      bool(re.search(r"HANDOFF_PATH\s*=.*docs.*(?:tasks\|units|units\|tasks)", sub)))
check("handoff path: ask GUARD_DISPATCHED covers units+tasks",
      bool(re.search(r"GUARD_DISPATCHED\s*=.*docs\\/(?:\(units\|tasks\)|\(tasks\|units\))", ask)))
check("handoff path: todo PLAN_GUARD_UNIT is docs/units",
      bool(re.search(r"PLAN_GUARD_UNIT\s*=.*/docs\\/units\\//", todo)))

# 2. Output cap order: docs-slim cap < codegraph cap < context-mode cut
cap = const_int(lean_tools, "RESULT_CAP_BYTES")
trigger = const_int(lean_tools, "RESULT_CAP_TRIGGER")
cg_cap = const_int(codegraph, "MAX_OUTPUT_BYTES")
check("cap order 3800 < 4000 < 4096",
      None not in (cap, cg_cap, trigger) and cap < cg_cap < trigger,
      f"docs-slim={cap} codegraph={cg_cap} trigger={trigger}")

# 3. Ask readonly whitelist covers other plugins' readonly tools,
#    excludes mutating ones, unknown tools default-deny.
m = re.search(r"GUARD_READONLY_TOOLS\s*=\s*new Set\(\[(.*?)\]\)", ask, re.S)
whitelist = set(re.findall(r'"([\w-]+)"', m.group(1))) if m else set()
for tool, src, where in [
    ("acp_context", billion, "billion lean facade"),
    ("codegraph_explore", codegraph, "codegraph"),
]:
    check(f"tool {tool} still registered by {where}", f'"{tool}"' in src)
    check(f"ask whitelist allows readonly {tool}", tool in whitelist)
for tool in ["subagent", "todo", "compress", "ctx_execute", "edit", "write", "bash"]:
    check(f"ask whitelist blocks mutating {tool}", tool not in whitelist)
check("ask guard default-denies unknown tools",
      "GUARD_READONLY_TOOLS.has(event.toolName)" in ask)

# 4. Executor-no-ask contract: subagents disallows, ask never arms dispatched
executor_md = read("subagents", "agents/executor.md")
check("executor disallows ask_user_question", "ask_user_question" in executor_md
      and "disallowed" in executor_md.lower())

# 5. rtk rewrite shape judged in both entry points
check("ask guard knows rtk read --head-lines",
      "rtk\\s+read" in ask and "--head-lines" in ask)
check("docs-slim wide guard knows rtk read --head-lines",
      "rtk\\s+read" in lean_tools and "--head-lines" in lean_tools)

# 6. No return-systemPrompt owner left (forceSystemPrompt drops sections).
#    Billion upstream src/ still returns one; the lean facade must suppress it.
check("codegraph never returns systemPrompt",
      not re.search(r"return\s*\{\s*systemPrompt", codegraph))
check("billion lean never returns systemPrompt",
      not re.search(r"return\s*\{\s*systemPrompt", billion))
check("billion lean suppresses upstream prompt hook result",
      "upstreamResult === undefined" in billion)

# 7. Prefix stability: a file that injects system-prompt sections must not
#    source volatile values (clock/random/pid) — a per-turn-changing section
#    breaks the provider prefix cache for everything after it. Volatile
#    state belongs in tool results or messages, never in the prefix.
VOLATILE = re.compile(r"Date\.now\(\)|new Date\(\)|Math\.random\(\)|randomUUID\(\)|process\.pid\b")
INJECTS = re.compile(r"sections\.|appendSystemPrompt|systemPromptOptions")
for name, src in [("docs-slim lean-tools", lean_tools), ("billion lean", billion),
                  ("codegraph", codegraph), ("ask", ask), ("todo", todo),
                  ("subagents", sub)]:
    if INJECTS.search(src):
        # Line-scoped: volatile value on an injection line, or interpolated
        # into a template literal anywhere (the usual way a timestamp would
        # ride into a section). A clock used for throttling elsewhere in
        # the file (codegraph auto-sync) is not a prefix problem.
        hits = []
        for line in src.splitlines():
            if VOLATILE.search(line) and (INJECTS.search(line) or "${" in line):
                hits.append(line.strip()[:80])
        check(f"prefix stability: {name} injects sections without volatile values",
              not hits, f"volatile injection lines: {hits}")

# 8. Defer contract (docs-slim load_tools): the deferred set, the keepers,
#    and the ask whitelist must agree across repos. Renaming load_tools in
#    one place, deferring a keeper, or re-residenting a deferred tool all
#    drift silently without this.
m = re.search(r"optionalTools\s*=\s*new Set\(\[(.*?)\]\)", lean_tools, re.S)
optional = set(re.findall(r'"([\w-]+)"', m.group(1))) if m else set()
check("docs-slim registers load_tools loader", '"load_tools"' in lean_tools)
check("ask whitelist allows load_tools (loaded tools still face the guard)",
      "load_tools" in whitelist)
for tool in ["web_access", "grep", "find", "ls", "ctx_batch_execute",
             "ctx_execute_file", "ctx_resume"]:
    check(f"deferred set contains {tool}", tool in optional)
for tool in ["ctx_execute", "ctx_search", "read", "bash", "edit", "write",
             "ask_user_question", "todo", "subagent", "compress",
             "codegraph_explore", "acp_context", "load_tools"]:
    check(f"keeper {tool} is not deferred", tool not in optional)
check("batch guidance batches bash grep, not the deferred grep tool",
      "bash grep" in lean_tools and "read、grep、" not in lean_tools)

print()
if fails:
    print(f"{len(fails)} FAIL: " + "; ".join(fails))
    sys.exit(1)
print("ALL CONTRACT CHECKS PASS")
