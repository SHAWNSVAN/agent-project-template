#!/usr/bin/env python3
"""Generate conventions.ts into each lean plugin repo from lean-conventions.json.

Usage: python3 sync-conventions.py <parent-dir-of-plugin-repos> [--check]
--check exits 1 if any generated file is stale (for CI / contract runs).
"""
import hashlib, json, sys
from pathlib import Path

HERE = Path(__file__).parent
MANIFEST = HERE / "lean-conventions.json"
REPOS = {
    "billion-context-pi-lean": "lean/conventions.ts",
    "pi-subagents-lean": "conventions.ts",
    "rpiv-ask-user-question-lean": "conventions.ts",
    "rpiv-todo-lean": "conventions.ts",
    "pi-docs-slim": "extensions/conventions.ts",
    "pi-codegraph-lean": "extensions/conventions.ts",
}

def render(manifest: dict, digest: str) -> str:
    body = json.dumps({k: v for k, v in manifest.items() if not k.startswith("$")},
                      ensure_ascii=False, indent=2)
    return (f"// GENERATED from agent-project-template/conventions/lean-conventions.json\n"
            f"// manifest sha256: {digest}\n"
            f"// Do not hand-edit. Edit the manifest and run sync-conventions.py.\n"
            f"export const CONVENTIONS = {body} as const;\n"
            f"export const DISPATCHED_PATH = new RegExp(\n"
            f"  `${{CONVENTIONS.paths.unitsDir}}/|${{CONVENTIONS.paths.tasksDir}}/`,\n"
            f");\n")

def main() -> int:
    args = [a for a in sys.argv[1:] if a != "--check"]
    check = "--check" in sys.argv
    root = Path(args[0] if args else ".")
    raw = MANIFEST.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()[:16]
    content = render(json.loads(raw), digest)
    stale = []
    for repo, rel in REPOS.items():
        target = root / repo / rel
        if not (root / repo).exists():
            print(f"SKIP {repo} (not found under {root})")
            continue
        if check:
            if not target.exists() or target.read_text() != content:
                stale.append(repo)
                print(f"STALE {repo}/{rel}")
            else:
                print(f"OK    {repo}/{rel}")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
            print(f"WROTE {repo}/{rel}")
    return 1 if stale else 0

if __name__ == "__main__":
    sys.exit(main())
