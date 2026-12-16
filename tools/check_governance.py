#!/usr/bin/env python3
"""检查工作区和候选提交中的治理文件改动。"""
import argparse
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from schema import GOVERNANCE


def changed_files(base):
    if base is None:
        status = subprocess.check_output([
            "git", "status", "--porcelain=v1", "-z", "--no-renames",
            "--untracked-files=all",
        ])
        files = {os.fsdecode(record[3:]) for record in status.split(b"\0") if record}
        return sorted(files)
    base_sha = subprocess.check_output([
        "git", "rev-parse", "--verify", "--end-of-options", f"{base}^{{commit}}",
    ], text=True).strip()
    committed = subprocess.check_output([
        "git", "diff", "--name-only", "-z", "--no-renames", f"{base_sha}...HEAD", "--",
    ])
    return sorted(os.fsdecode(path) for path in committed.split(b"\0") if path)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", metavar="REF", help="只检查 REF...HEAD 的已提交 diff（不含工作区改动）")
    args = parser.parse_args()
    try:
        files = changed_files(args.base)
    except subprocess.CalledProcessError:
        print("check_governance: 无法读取 Git 改动。", file=sys.stderr)
        return 2

    hits = [
        path for path in files
        if any(path == rule or (rule.endswith("/") and path.startswith(rule))
               for rule in GOVERNANCE)
    ]
    if not hits:
        return 0
    if args.base is None and os.environ.get("ALLOW_GOVERNANCE") == "1":
        print("check_governance: 治理文件改动已显式放行：")
        for f in hits:
            print(f"  {f}")
        return 0
    print("check_governance: 治理文件被改动，默认拦截：", file=sys.stderr)
    for f in hits:
        print(f"  {f}", file=sys.stderr)
    print("请把命中的文件交给编排者或用户裁决。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
