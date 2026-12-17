#!/usr/bin/env python3
"""orca_dispatch.py 的端到端测试：临时 git 仓库 + PATH 注入 fake orca。"""
import hashlib
import hmac
import io
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import orca_dispatch

TOOLS_DIR = Path(__file__).resolve().parent
DISPATCH = TOOLS_DIR / "orca_dispatch.py"
SIGN_APPROVAL = TOOLS_DIR / "sign_approval.py"
CHECK_DOCS = TOOLS_DIR / "check_docs.py"
_UNSET = object()

FAKE_ORCA = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("FAKE_ORCA_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(args, ensure_ascii=False) + "\n")

capture = os.environ.get("FAKE_ORCA_CAPTURE_STATE")
capture_from = os.environ.get("FAKE_ORCA_CAPTURE_FROM")
if capture and capture_from and Path(capture_from).exists():
    Path(capture).write_text(Path(capture_from).read_text(encoding="utf-8"), encoding="utf-8")

counter_path = os.environ.get("FAKE_ORCA_COUNTER")

def next_handle(prefix):
    n = 1
    if counter_path:
        p = Path(counter_path)
        if p.exists():
            try:
                n = int(p.read_text(encoding="utf-8").strip()) + 1
            except Exception:
                n = 1
        p.write_text(str(n), encoding="utf-8")
    return f"{prefix}-{n}"

def flag(name):
    return os.environ.get(name) == "1"

def die(msg):
    print(msg, file=sys.stderr)
    sys.exit(2)

def opt(name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
    return None

def sim_file():
    path = os.environ.get("FAKE_ORCA_SIM")
    return Path(path) if path else None

def load_sim():
    p = sim_file()
    if p and p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"agents": [], "terminals": [], "ops": {}}

def save_sim(data):
    p = sim_file()
    if p:
        p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

def sim_add_agent(handle, op_id, branch, head):
    sim = load_sim()
    entry = {
        "handle": handle, "operationId": op_id, "orca_session_id": handle,
        "branch": branch, "head": head, "status": "running",
        "requestId": os.environ.get("FAKE_ORCA_REQUEST_ID"),
    }
    sim["agents"].append(entry)
    sim["ops"][op_id] = {"kind": "agent", "handle": handle}
    save_sim(sim)

def sim_add_terminal(handle, title, op_id=None):
    sim = load_sim()
    sim["terminals"].append({
        "handle": handle, "title": title, "status": "running",
        "operationId": op_id,
    })
    if op_id:
        sim["ops"][op_id] = {"kind": "terminal", "handle": handle}
    save_sim(sim)

def sim_find_terminal(handle):
    sim = load_sim()
    for item in sim["terminals"]:
        if item.get("handle") == handle:
            return sim, item
    return sim, None

def worktree_info(branch):
    try:
        out = subprocess.check_output(
            ["git", "-C", os.getcwd(), "worktree", "list", "--porcelain"],
            text=True,
        )
    except Exception:
        return None, None
    cur = {}
    found = []
    for line in out.splitlines():
        if line.strip() == "":
            if cur:
                found.append(cur)
                cur = {}
            continue
        k, _, v = line.partition(" ")
        if k == "worktree":
            cur["path"] = v
        elif k == "HEAD":
            cur["head"] = v
        elif k == "branch":
            cur["branch"] = v.replace("refs/heads/", "", 1)
    if cur:
        found.append(cur)
    for item in found:
        if item.get("branch") == branch:
            return item.get("path"), item.get("head")
    return None, None

if args[:2] == ["worktree", "create"]:
    if flag("FAKE_ORCA_FAIL_WORKTREE"):
        die("worktree create fail")
    name = opt("--name")
    branch = opt("--branch")
    base = opt("--base-branch")
    wtroot = Path(os.environ["FAKE_ORCA_WORKTREE_DIR"])
    path = wtroot / name
    if not flag("FAKE_ORCA_NO_CREATE"):
        wtroot.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            ["git", "-C", os.getcwd(), "worktree", "add", "-b", branch, str(path), base],
            capture_output=True, text=True,
        )
        if r.returncode != 0:
            r2 = subprocess.run(
                ["git", "-C", os.getcwd(), "worktree", "add", str(path), branch],
                capture_output=True, text=True,
            )
            if r2.returncode != 0:
                die(r.stderr + r2.stderr)
    head = base
    if path.exists():
        head = subprocess.check_output(
            ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
        ).strip()
    out_branch = "wrong-branch" if flag("FAKE_ORCA_BAD_BRANCH_RESULT") else branch
    out_head = ("0" * 40) if flag("FAKE_ORCA_BAD_HEAD_RESULT") else head
    out_name = "wrong-name" if flag("FAKE_ORCA_BAD_NAME_RESULT") else name
    out_base = ("0" * 40) if flag("FAKE_ORCA_BAD_BASE_RESULT") else base
    payload = {"branch": out_branch, "head": out_head, "path": str(path)}
    inner = {"branch": out_branch}
    if not flag("FAKE_ORCA_OMIT_WORKTREE_NAME"):
        payload["name"] = out_name
        inner["name"] = out_name
    if not flag("FAKE_ORCA_OMIT_WORKTREE_BASE"):
        payload["base_branch"] = out_base
        inner["base_branch"] = out_base
    payload["worktree"] = inner
    print(json.dumps(payload, ensure_ascii=False))
elif args[:2] == ["agent", "launch"]:
    if flag("FAKE_ORCA_FAIL_AGENT"):
        die("agent launch fail")
    wt = opt("--worktree") or ""
    branch = wt.split(":", 1)[1] if ":" in wt else wt
    _, head = worktree_info(branch)
    retry_op = opt("--retry-launch")
    if retry_op:
        sim = load_sim()
        existing = sim.get("ops", {}).get(retry_op)
        if existing and existing.get("kind") == "agent":
            handle = existing.get("handle")
            if not handle:
                handle = next_handle("agent-handle")
                existing["handle"] = handle
                sim["agents"].append({
                    "handle": handle, "operationId": retry_op,
                    "orca_session_id": handle, "branch": branch, "head": head,
                    "status": "running",
                })
                save_sim(sim)
            payload = {
                "handle": handle, "runId": f"run-{handle}",
                "branch": branch, "head": head,
            }
            print(json.dumps(payload, ensure_ascii=False))
            sys.exit(0)
    out_branch = "wrong-branch" if flag("FAKE_ORCA_BAD_LAUNCH_BRANCH") else branch
    out_head = ("0" * 40) if flag("FAKE_ORCA_BAD_LAUNCH_HEAD") else head
    override = os.environ.get("FAKE_ORCA_LAUNCH_HEAD_OVERRIDE")
    if override is not None:
        out_head = override
    if flag("FAKE_ORCA_LAUNCH_WORKTREE_ID"):
        wt_path, _ = worktree_info(branch)
        handle = next_handle("agent-handle")
        sim_add_agent(handle, f"op-{handle}", branch, head)
        print(json.dumps({"ok": True, "result": {
            "outcome": {"kind": "terminal", "handle": handle},
            "worktreeId": f"repo::{wt_path}",
        }}))
        sys.exit(0)
    handle = next_handle("agent-handle")
    op_id = retry_op or f"op-{handle}"
    if flag("FAKE_ORCA_LOSE_LAUNCH_RECEIPT"):
        mode = os.environ.get("FAKE_ORCA_LOST_LAUNCH_MODE", "launched")
        if mode == "launched":
            sim_add_agent(handle, op_id, branch, out_head)
        else:
            sim = load_sim()
            sim["ops"][op_id] = {"kind": "agent", "handle": None}
            save_sim(sim)
        print(json.dumps({"error": "launch reply lost", "operationId": op_id},
                         ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    sim_add_agent(handle, op_id, branch, out_head)
    payload = {"handle": handle, "runId": f"run-{handle}"}
    if not flag("FAKE_ORCA_OMIT_LAUNCH_BRANCH") and out_branch:
        payload["branch"] = out_branch
    if not flag("FAKE_ORCA_OMIT_LAUNCH_HEAD") and out_head:
        payload["head"] = out_head
    print(json.dumps(payload, ensure_ascii=False))
elif args[:2] == ["worktree", "show"]:
    selector = opt("--worktree")
    worktree_id = selector.removeprefix("id:")
    path = worktree_id.split("::", 1)[1]
    branch = subprocess.check_output(
        ["git", "-C", path, "symbolic-ref", "HEAD"], text=True,
    ).strip()
    head = subprocess.check_output(
        ["git", "-C", path, "rev-parse", "HEAD"], text=True,
    ).strip()
    print(json.dumps({"ok": True, "result": {"worktree": {
        "id": "other" if flag("FAKE_ORCA_BAD_LOOKUP_ID") else worktree_id,
        "branch": branch,
        "head": "0" * 40 if flag("FAKE_ORCA_BAD_LAUNCH_HEAD") else head,
    }}}))
elif args[:2] == ["terminal", "create"]:
    if flag("FAKE_ORCA_FAIL_TERMINAL"):
        die("terminal create fail")
    fail_seat = os.environ.get("FAKE_ORCA_FAIL_TERMINAL_SEAT")
    if fail_seat:
        title = opt("--title") or ""
        command = opt("--command") or ""
        if fail_seat in title or fail_seat in command:
            die(f"terminal create unavailable for seat {fail_seat}")
    if flag("FAKE_ORCA_FAIL_TERMINAL_SECOND"):
        counter = Path(os.environ["FAKE_ORCA_TERMINAL_COUNTER"])
        n = 1
        if counter.exists():
            n = int(counter.read_text(encoding="utf-8").strip()) + 1
        counter.write_text(str(n), encoding="utf-8")
        if n == 2:
            die("terminal create fail on second seat")
    handle = next_handle("verify-handle")
    title = opt("--title") or ""
    if flag("FAKE_ORCA_LOSE_TERMINAL_RECEIPT"):
        mode = os.environ.get("FAKE_ORCA_LOST_LAUNCH_MODE", "launched")
        op_id = f"op-{handle}"
        if mode == "launched":
            sim_add_terminal(handle, title, op_id)
        else:
            sim = load_sim()
            sim["ops"][op_id] = {"kind": "terminal", "handle": None}
            save_sim(sim)
        print(json.dumps({"error": "terminal reply lost", "operationId": op_id},
                         ensure_ascii=False), file=sys.stderr)
        sys.exit(1)
    sim_add_terminal(handle, title)
    print(json.dumps({
        "handle": handle,
        "status": "running",
    }, ensure_ascii=False))
elif args[:2] == ["terminal", "read"]:
    if flag("FAKE_ORCA_FAIL_READ"):
        die("read fail")
    handle = opt("--terminal")
    sim, item = sim_find_terminal(handle)
    if item is not None and item.get("read_error"):
        die(item["read_error"])
    if item is not None and ("output" in item or "tail" in item):
        output = item.get("output")
        if output is None and isinstance(item.get("tail"), list):
            output = "\n".join(item["tail"])
        if output is None:
            output = ""
    elif item is None:
        output = "结论：通过"
    else:
        output = "结论：通过"
    read_handle = item.get("read_handle", handle) if item is not None else handle
    if flag("FAKE_ORCA_REAL_TERMINAL_SHAPE"):
        tail = item.get("tail") if item and isinstance(item.get("tail"), list) else (
            output.splitlines() if output else []
        )
        print(json.dumps({"ok": True, "result": {"terminal": {
            "handle": read_handle,
            "status": item.get("status", "running") if item else "running",
            "tail": tail,
            "source": "stream",
            "truncated": False,
        }}}, ensure_ascii=False))
    else:
        print(json.dumps({
            "terminal": read_handle,
            "output": output,
        }, ensure_ascii=False))
elif args[:2] == ["terminal", "send"]:
    if flag("FAKE_ORCA_FAIL_SEND"):
        die("send fail")
    print(json.dumps({"sent": True, "text": opt("--text")}, ensure_ascii=False))
elif args[:2] == ["terminal", "list"]:
    sim = load_sim()
    print(json.dumps({"terminals": sim.get("terminals", [])}, ensure_ascii=False))
elif args[:2] == ["terminal", "show"]:
    handle = opt("--terminal")
    sim, item = sim_find_terminal(handle)
    if item is None:
        die("terminal not found")
    if item.get("show_error"):
        die(item["show_error"])
    if flag("FAKE_ORCA_REAL_TERMINAL_SHAPE"):
        shown = {
            key: value for key, value in item.items()
            if key not in ("output", "tail", "turns", "finalEvent", "final_event")
        }
        print(json.dumps({"ok": True, "result": {"terminal": shown}}, ensure_ascii=False))
    else:
        print(json.dumps({"terminal": item}, ensure_ascii=False))
elif args[:2] == ["terminal", "close"]:
    handle = opt("--terminal")
    if flag("FAKE_ORCA_FAIL_CLOSE"):
        die("stop request failed")
    sim, item = sim_find_terminal(handle)
    if item is None:
        die("terminal not found")
    if flag("FAKE_ORCA_UNCONFIRMED_CLOSE"):
        item["closed"] = True
        item["ptyClosed"] = True
        save_sim(sim)
        print(json.dumps({
            "ok": True, "terminal": handle, "closed": True, "ptyClosed": True,
        }, ensure_ascii=False))
        sys.exit(0)
    sim["terminals"] = [t for t in sim["terminals"] if t.get("handle") != handle]
    save_sim(sim)
    print(json.dumps({
        "ok": True, "terminal": handle, "stopped": True, "exitCode": 0,
    }, ensure_ascii=False))
elif args[:2] == ["agent", "list"]:
    sim = load_sim()
    print(json.dumps({"agents": sim.get("agents", [])}, ensure_ascii=False))
else:
    die("unknown fake orca args: " + repr(args))
'''

FAKE_SLEEP = r'''#!/usr/bin/env python3
import os, sys
log = os.environ.get("FAKE_SLEEP_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(" ".join(sys.argv[1:]) + "\n")
'''


def run(cmd, cwd, env=None, check=True):
    proc = subprocess.run(
        cmd, cwd=str(cwd), capture_output=True, text=True,
        env=env if env is not None else os.environ.copy(),
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"command failed rc={proc.returncode}: {cmd}\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


UNIT_DOC = """# {unit}

状态：{status}

复杂机制：{complexity}

## §1 目标

测试目标。

## §2 范围

可以改：
- src/**

不能动：
- 无

## §3 验收标准

1. 测试。

## §4 背景

测试背景。

## §5 交回（编排者填写）

- 状态：ready ｜ blocked ｜ failed

## §6 Unit验证
"""

TASK_DOC = """# {task}

所属 Unit：{unit}

状态：{status}

复杂机制：{complexity}

## §1 目标

测试目标。

## §2 范围

可以改：
- src/**

不能动：
- 无

## §3 验收标准

1. 测试。

## §4 背景

测试背景。

## §5 交回

- 状态：ready

## §6 验证
"""


class DispatchTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orca-dispatch-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.bin_dir = self.tmp / "bin"
        self.bin_dir.mkdir()
        orca = self.bin_dir / "orca"
        orca.write_text(FAKE_ORCA, encoding="utf-8")
        orca.chmod(0o755)
        sleep = self.bin_dir / "sleep"
        sleep.write_text(FAKE_SLEEP, encoding="utf-8")
        sleep.chmod(0o755)
        self.orca_log = self.tmp / "orca.log"
        self.sleep_log = self.tmp / "sleep.log"
        self.counter = self.tmp / "counter"
        self.terminal_counter = self.tmp / "terminal-counter"
        self.sim = self.tmp / "orca-sim.json"
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.governance_config = (
            self.home / ".config" / "orca-dispatch" / "governance.json"
        )
        self.approvals_dir = self.home / ".config" / "orca-dispatch" / "approvals"
        self.env = os.environ.copy()
        self.env["HOME"] = str(self.home)
        self.env["PATH"] = str(self.bin_dir) + os.pathsep + self.env.get("PATH", "")
        self.env["FAKE_ORCA_LOG"] = str(self.orca_log)
        self.env["FAKE_ORCA_COUNTER"] = str(self.counter)
        self.env["FAKE_ORCA_TERMINAL_COUNTER"] = str(self.terminal_counter)
        self.env["FAKE_SLEEP_LOG"] = str(self.sleep_log)
        self.env["FAKE_ORCA_SIM"] = str(self.sim)
        self.env.pop("ORCA_STATE_FILE", None)

    def make_repo(self, ignore_state_dir=True):
        idx = 1
        while (self.tmp / ("repo" if idx == 1 else f"repo{idx}")).exists():
            idx += 1
        repo = self.tmp / ("repo" if idx == 1 else f"repo{idx}")
        repo.mkdir()
        run(["git", "init", "-b", "main"], repo)
        run(["git", "config", "user.email", "test@example.com"], repo)
        run(["git", "config", "user.name", "Test"], repo)
        gitignore = "/.orca-dispatch/\n" if ignore_state_dir else "# .orca-dispatch intentionally not ignored\n"
        (repo / ".gitignore").write_text(gitignore, encoding="utf-8")
        (repo / "README.md").write_text("test repo\n", encoding="utf-8")
        run(["git", "add", "."], repo)
        run(["git", "commit", "-m", "init"], repo)
        return repo

    def add_unit_worktree(self, repo, unit="u1", complexity="否", status="进行中"):
        wt_dir = self.tmp / f"wt-{unit}"
        run(["git", "-C", str(repo), "worktree", "add", "-b", unit, str(wt_dir), "main"], repo)
        self.write_and_commit(
            wt_dir / "docs" / "units" / f"{unit}.md",
            UNIT_DOC.format(unit=unit, status=status, complexity=complexity),
            wt_dir,
            f"add {unit} doc",
        )
        return wt_dir

    def write_and_commit(self, path, text, cwd, message):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        run(["git", "add", str(path)], cwd)
        run(["git", "commit", "-m", message], cwd)

    def add_task_doc(self, wt_unit, task, unit, status="进行中", complexity="否"):
        path = wt_unit / "docs" / "tasks" / f"{task}.md"
        self.write_and_commit(
            path,
            TASK_DOC.format(task=task, unit=unit, status=status, complexity=complexity),
            wt_unit,
            f"add {task} doc",
        )

    def add_task_worktree(self, wt_unit, task, unit, status="待验证", complexity="否"):
        if not (wt_unit / "docs" / "tasks" / f"{task}.md").exists():
            self.add_task_doc(wt_unit, task, unit, status="进行中", complexity=complexity)
        wt_task = self.tmp / f"wt-{task}"
        run(["git", "-C", str(wt_unit), "worktree", "add", "-b", task, str(wt_task), unit], wt_unit)
        doc_path = wt_task / "docs" / "tasks" / f"{task}.md"
        new_text = TASK_DOC.format(
            task=task, unit=unit, status=status, complexity=complexity
        )
        if not doc_path.exists() or doc_path.read_text(encoding="utf-8") != new_text:
            self.write_and_commit(
                doc_path, new_text, wt_task, f"update {task} status {status}"
            )
        return wt_task

    def dispatch_env(self, **extra):
        env = self.env.copy()
        env.setdefault("FAKE_ORCA_WORKTREE_DIR", str(self.tmp / "worktrees"))
        env.update(extra)
        return env

    def run_dispatch(self, args, cwd, env=None, check=True):
        return run(
            [sys.executable, str(DISPATCH), *args],
            cwd,
            env=env if env is not None else self.dispatch_env(),
            check=check,
        )

    def orca_calls(self):
        if not self.orca_log.exists():
            return []
        return [
            json.loads(line)
            for line in self.orca_log.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def clear_logs(self):
        if self.orca_log.exists():
            self.orca_log.unlink()
        if self.sleep_log.exists():
            self.sleep_log.unlink()

    def state_path(self, unit_root):
        return unit_root / ".orca-dispatch" / "state.json"

    def read_state(self, path):
        return json.loads(Path(path).read_text(encoding="utf-8"))

    def find_attempt_in_state(self, state, attempt_id):
        for key, entry in state.get("verify", {}).items():
            for round_key, data in entry.get("rounds", {}).items():
                for attempt in data.get("attempts", []):
                    if attempt.get("attempt_id") == attempt_id:
                        return key, int(round_key), attempt
        raise AssertionError(f"attempt not found: {attempt_id}")

    def make_event(self, state, wt_unit, unit, attempt_id, verdict="通过", **overrides):
        key, round_no, attempt = self.find_attempt_in_state(state, attempt_id)
        record = state["launch_reservations"][attempt["request_id"]]
        event = {
            "repo": orca_dispatch.repo_identity(wt_unit),
            "unit": unit,
            "object_kind": record["object_kind"],
            "object": record["object_name"],
            "candidate": attempt["快照 HEAD"],
            "round": round_no,
            "attempt_id": attempt_id,
            "run_id": attempt["run_id"],
            "turn_id": "turn-1",
            "model": orca_dispatch.schema.SEAT_MODEL[attempt["席位"]],
            "verdict": verdict,
            "evidence": ["验收证据齐全"],
            "blockers": [],
            "final": True,
        }
        event.update(overrides)
        return event

    def set_terminal_event(self, handle, event, *, turns=None, extra=None):
        if self.sim.exists():
            sim = json.loads(self.sim.read_text(encoding="utf-8"))
        else:
            sim = {"agents": [], "terminals": [], "ops": {}}
        for item in sim.get("terminals", []):
            if item.get("handle") == handle:
                if turns is None:
                    turns = [
                        {"id": "turn-0", "final": False,
                         "event": {"partial": True}},
                        {"id": event.get("turn_id", "turn-1"), "final": True,
                         "event": event},
                    ]
                item["turns"] = turns
                if extra:
                    item.update(extra)
                break
        else:
            raise AssertionError(f"terminal handle not in sim: {handle}")
        self.sim.write_text(json.dumps(sim, ensure_ascii=False), encoding="utf-8")

    def update_terminal(self, handle, **changes):
        sim = json.loads(self.sim.read_text(encoding="utf-8"))
        for item in sim.get("terminals", []):
            if item.get("handle") == handle:
                for key, value in changes.items():
                    if value is _UNSET:
                        item.pop(key, None)
                    else:
                        item[key] = value
                break
        else:
            raise AssertionError(f"terminal handle not in sim: {handle}")
        self.sim.write_text(json.dumps(sim, ensure_ascii=False), encoding="utf-8")

    def finalize_attempt(self, wt_unit, attempt_id, event, *, handle=None,
                         check=True, env=None):
        if handle is None:
            state = self.read_state(self.state_path(wt_unit))
            _, _, attempt = self.find_attempt_in_state(state, attempt_id)
            handle = attempt["terminal_handle"]
        self.set_terminal_event(handle, event)
        return self.run_dispatch(
            ["finalize", attempt_id], wt_unit, check=check, env=env,
        )

    def write_governance_config(self, *, status="verified", mode="refuse",
                                user="user1", trust_anchor="test-anchor"):
        self.governance_config.parent.mkdir(parents=True, exist_ok=True)
        self.governance_config.write_text(json.dumps({
            "user": user,
            "trust_anchor": trust_anchor,
            "channel": {"status": status, "mode": mode},
            "approvals_dir": str(self.approvals_dir),
        }, ensure_ascii=False), encoding="utf-8")

    @staticmethod
    def approval_signature(trust_anchor, document):
        signed = {
            key: document.get(key)
            for key in ("id", "operation", "user", "payload")
        }
        message = json.dumps(
            signed, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hmac.new(
            str(trust_anchor).encode("utf-8"), message, hashlib.sha256
        ).hexdigest()

    def write_approval(self, approval_id, operation, payload, *,
                       user="user1", trust_anchor="test-anchor",
                       signature="auto", filename=None):
        self.approvals_dir.mkdir(parents=True, exist_ok=True)
        document = {
            "id": approval_id,
            "operation": operation,
            "user": user,
            "payload": payload,
        }
        if signature == "auto":
            document["signature"] = self.approval_signature(trust_anchor, document)
        elif signature is not None:
            document["signature"] = signature
        path = self.approvals_dir / (filename or f"{approval_id}.json")
        path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
        return document

    def add_task_map(self, wt_unit, unit, entries, *, unit_entries=None):
        tasks = {}
        for task_id, spec in entries.items():
            tasks[task_id] = {
                "depends_on": list(spec.get("depends_on", [])),
                "target": spec.get("target", "测试目标。"),
                "scope": spec.get(
                    "scope",
                    {"can_change": ["src/**"], "must_not_change": []},
                ),
                "acceptance": list(spec.get("acceptance", ["1. 测试。"])),
                "seats": list(spec.get("seats", ["Verifier-A (model-a)"])),
            }
        if unit_entries is None:
            doc = orca_dispatch.parse_doc_basic(wt_unit, "unit", unit)
            semantics = orca_dispatch.doc_semantics(
                doc["lines"], f"Unit {unit} "
            )
            seats = orca_dispatch.derive_initial_seats(doc["complexity"])
            entry = {
                "target": semantics["target"],
                "scope": semantics["scope"],
                "acceptance": semantics["acceptance"],
                "seats": seats,
                "round": 2,
            }
            unit_entries = {"verify": entry, "handback": dict(entry)}
        data = {
            "version": 1,
            "unit": unit,
            "tasks": tasks,
            "unit_integration": unit_entries,
        }
        self.write_and_commit(
            wt_unit / "docs" / "units" / f"{unit}.task-map.json",
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            wt_unit,
            f"add {unit} task map",
        )

    def map_approval_payload(self, wt_unit, unit):
        task_map = orca_dispatch.load_task_map(wt_unit, unit)
        return orca_dispatch.map_approval_payload(wt_unit, unit, task_map)

    def unit_request_payload(self, wt_unit, unit):
        map_path = wt_unit / "docs" / "units" / f"{unit}.task-map.json"
        map_digest = None
        if map_path.is_file():
            map_digest = orca_dispatch.load_task_map(wt_unit, unit)["digest"]
        return {
            "repo": orca_dispatch.repo_identity(wt_unit),
            "unit": unit,
            "unit_scope_digest": orca_dispatch.unit_scope_digest(wt_unit, unit),
            "task_map_digest": map_digest,
        }

    def task_dispatch_payload(self, wt_unit, unit, task):
        return {
            **self.approval_binding(wt_unit, unit),
            "task": task,
        }

    def approval_binding(self, wt_unit, unit):
        map_path = wt_unit / "docs" / "units" / f"{unit}.task-map.json"
        map_digest = None
        if map_path.is_file():
            map_digest = orca_dispatch.load_task_map(wt_unit, unit)["digest"]
        return {
            "repo": orca_dispatch.repo_identity(wt_unit),
            "unit": unit,
            "unit_scope_digest": orca_dispatch.unit_scope_digest(wt_unit, unit),
            "task_map_digest": map_digest,
        }

    def assert_blocked_no_orca(self, proc, label):
        calls = self.orca_calls()
        launches = [c for c in calls if c[:2] == ["agent", "launch"]]
        creates = [c for c in calls if c[:2] == ["worktree", "create"]]
        ok = proc.returncode != 0 and not calls
        print(
            f"ASSERT {label}: rc={proc.returncode} "
            f"orca_launch={len(launches)} worktree_create={len(creates)} "
            f"total_calls={len(calls)} -> {'ok' if ok else 'FAIL'}"
        )
        self.assertNotEqual(proc.returncode, 0, label)
        self.assertEqual(len(launches), 0, label)
        self.assertEqual(len(creates), 0, label)
        self.assertEqual(calls, [], label)

class TestP0AndDerivation(DispatchTestBase):
    def test_p0_rejects_main_detached_and_dirty(self):
        repo = self.make_repo()
        self.add_task_doc(repo, "t1", "u1")  # main branch not used, placeholder doc on main
        # main 拒绝：在当前 main 工作区直接 task/unit
        proc = self.run_dispatch(["task", "t1"], repo, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("main", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

        wt_unit = self.add_unit_worktree(repo, "u1")
        # detached HEAD 拒绝
        run(["git", "checkout", "--detach"], wt_unit)
        proc = self.run_dispatch(["unit", "u1"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("detached", proc.stderr)
        run(["git", "checkout", "u1"], wt_unit)
        # 脏工作区拒绝并列文件
        (wt_unit / "dirty.txt").write_text("x", encoding="utf-8")
        proc = self.run_dispatch(["unit", "u1"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("dirty.txt", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        # .orca-dispatch/ 下未跟踪 state 不作为脏文件
        (wt_unit / "dirty.txt").unlink()
        state_dir = wt_unit / ".orca-dispatch"
        state_dir.mkdir()
        (state_dir / "junk.txt").write_text("x", encoding="utf-8")
        proc = self.run_dispatch(["unit", "u1"], wt_unit, check=True)
        self.assertIn("agent-handle-1", proc.stdout)

    def test_p0_excludes_orca_dispatch_state_even_when_git_would_report_it(self):
        # gitignore 配好时：state 文件确实被 Git 忽略
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        state_file = wt_unit / ".orca-dispatch" / "state.json"
        state_file.parent.mkdir(parents=True)
        state_file.write_text('{"tasks": {}, "units": {}, "verify": {}}\n', encoding="utf-8")
        check = run(
            ["git", "check-ignore", "-q", ".orca-dispatch/state.json"],
            wt_unit, check=False,
        )
        self.assertEqual(check.returncode, 0)
        proc = self.run_dispatch(["unit", "u1"], wt_unit)
        self.assertIn("agent-handle-1", proc.stdout)

        # 真正证明脚本自身排除逻辑：未忽略该目录时 git status 会列出未跟踪 state 文件，
        # dispatch 仍只排除 .orca-dispatch/ 而不误伤其他脏文件
        repo2 = self.make_repo(ignore_state_dir=False)
        wt_u2 = self.add_unit_worktree(repo2, "u2")
        state2 = wt_u2 / ".orca-dispatch" / "state.json"
        state2.parent.mkdir(parents=True)
        state2.write_text('{"tasks": {}, "units": {}, "verify": {}}\n', encoding="utf-8")
        raw_status = run(
            ["git", "status", "--porcelain=v1", "--untracked-files=all"], wt_u2
        ).stdout
        self.assertIn(".orca-dispatch/state.json", raw_status)
        proc = self.run_dispatch(["unit", "u2"], wt_u2)
        self.assertTrue(json.loads(proc.stdout)["handle"].startswith("agent-handle-"))
        (wt_u2 / "dirty.txt").write_text("x", encoding="utf-8")
        proc = self.run_dispatch(["unit", "u2"], wt_u2, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("dirty.txt", proc.stderr)
        self.assertNotIn(".orca-dispatch/state.json", proc.stderr)

    def test_unit_derives_prompt_and_saves_handle(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        proc = self.run_dispatch(["unit", "u1"], wt_unit)
        result = json.loads(proc.stdout)
        calls = self.orca_calls()
        self.assertEqual(len(calls), 1)
        launch = calls[0]
        self.assertEqual(launch[:2], ["agent", "launch"])
        self.assertIn("--worktree", launch)
        self.assertEqual(launch[launch.index("--worktree") + 1], "name:u1")
        self.assertEqual(
            launch[launch.index("--prompt") + 1],
            "按 docs/roles/orchestrator.md 和 docs/units/u1.md 工作",
        )
        self.assertEqual(result["handle"], "agent-handle-1")
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["units"]["u1"]["terminal_handle"], "agent-handle-1")

        # --state 与 env 定位顺序 & 放在子命令后的 --state
        alt_env = self.tmp / "env-state" / "state.json"
        alt_cli = self.tmp / "cli-state" / "state.json"
        env = self.dispatch_env(ORCA_STATE_FILE=str(alt_env))
        proc = self.run_dispatch(["unit", "u1"], wt_unit, env=env)
        self.assertEqual(json.loads(proc.stdout)["state"], str(alt_env.resolve()))
        self.assertTrue(alt_env.exists())
        proc = self.run_dispatch(
            ["unit", "u1", "--state", str(alt_cli)], wt_unit, env=env
        )
        self.assertEqual(json.loads(proc.stdout)["state"], str(alt_cli.resolve()))
        self.assertTrue(alt_cli.exists())

        # launch 回执分支/HEAD 缺失或不符：报错停止且不覆盖状态
        for flag, needle in (
            ("FAKE_ORCA_BAD_LAUNCH_BRANCH", "分支不符"),
            ("FAKE_ORCA_OMIT_LAUNCH_BRANCH", "缺少分支"),
            ("FAKE_ORCA_OMIT_LAUNCH_HEAD", "缺少 HEAD"),
            ("FAKE_ORCA_BAD_LAUNCH_HEAD", "HEAD 不符"),
        ):
            self.clear_logs()
            bad_env = self.dispatch_env(**{flag: "1"})
            proc = self.run_dispatch(["unit", "u1"], wt_unit, env=bad_env, check=False)
            self.assertNotEqual(proc.returncode, 0, flag)
            self.assertIn(needle, proc.stderr)
            self.assertEqual(len(self.orca_calls()), 1)
            state = self.read_state(self.state_path(wt_unit))
            self.assertEqual(state["units"]["u1"]["terminal_handle"], "agent-handle-1")

    def test_unit_launch_resolves_worktree_id_before_saving_handle(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        env = self.dispatch_env(FAKE_ORCA_LAUNCH_WORKTREE_ID="1")
        proc = self.run_dispatch(["unit", "u1"], wt_unit, env=env)
        handle = json.loads(proc.stdout)["handle"]
        self.assertEqual(self.orca_calls()[1], [
            "worktree", "show", "--worktree", f"id:repo::{wt_unit}", "--json",
        ])
        state_path = self.state_path(wt_unit)
        self.assertEqual(self.read_state(state_path)["units"]["u1"]["terminal_handle"], handle)

        for flag, diagnostic in (
            ("FAKE_ORCA_BAD_LOOKUP_ID", "工作区 ID 不符"),
            ("FAKE_ORCA_BAD_LAUNCH_HEAD", "HEAD 不符"),
        ):
            bad_env = self.dispatch_env(FAKE_ORCA_LAUNCH_WORKTREE_ID="1", **{flag: "1"})
            proc = self.run_dispatch(["unit", "u1"], wt_unit, env=bad_env, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(diagnostic, proc.stderr)
            self.assertEqual(self.read_state(state_path)["units"]["u1"]["terminal_handle"], handle)

    def test_task_derives_worktree_and_receipt_mismatch(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.add_task_doc(wt_unit, "t1", "u1")
        unit_head = run(["git", "rev-parse", "HEAD"], wt_unit).stdout.strip()
        proc = self.run_dispatch(["task", "t1"], wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["baseline"], unit_head)
        self.assertEqual(result["dispatch_count"], 1)
        calls = self.orca_calls()
        self.assertEqual(calls[0][:2], ["worktree", "create"])
        wc = calls[0]
        self.assertEqual(wc[wc.index("--name") + 1], "t1")
        self.assertEqual(wc[wc.index("--branch") + 1], "t1")
        self.assertEqual(wc[wc.index("--base-branch") + 1], unit_head)
        self.assertEqual(wc[wc.index("--parent-worktree") + 1], "branch:u1")
        self.assertIn("--json", wc)
        self.assertEqual(calls[1][:2], ["agent", "launch"])
        launch = calls[1]
        self.assertEqual(launch[launch.index("--worktree") + 1], "name:t1")
        self.assertEqual(
            launch[launch.index("--prompt") + 1],
            "按 docs/roles/executor.md 和 docs/tasks/t1.md 工作",
        )
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 1)
        self.assertEqual(state["tasks"]["t1"]["terminal_handle"], result["handle"])

        # 回执分支不符：停止且不计数、不 launch
        self.add_task_doc(wt_unit, "t2", "u1")
        self.clear_logs()
        env = self.dispatch_env(FAKE_ORCA_BAD_BRANCH_RESULT="1")
        proc = self.run_dispatch(["task", "t2"], wt_unit, env=env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("分支不符", proc.stderr)
        calls = self.orca_calls()
        self.assertEqual([c[:2] for c in calls], [["worktree", "create"]])
        state = self.read_state(self.state_path(wt_unit))
        self.assertNotIn("t2", state["tasks"])

        # 回执 HEAD 不符
        self.add_task_doc(wt_unit, "t3", "u1")
        self.clear_logs()
        env = self.dispatch_env(FAKE_ORCA_BAD_HEAD_RESULT="1")
        proc = self.run_dispatch(["task", "t3"], wt_unit, env=env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HEAD 不符", proc.stderr)
        self.assertEqual([c[:2] for c in self.orca_calls()], [["worktree", "create"]])

        # worktree 回执 base/name 缺失或不符、launch HEAD 不符均拦
        for idx, (flag, needle) in enumerate((
            ("FAKE_ORCA_OMIT_WORKTREE_BASE", "缺少基线"),
            ("FAKE_ORCA_BAD_BASE_RESULT", "基线不符"),
            ("FAKE_ORCA_OMIT_WORKTREE_NAME", "缺少 worktree 名"),
            ("FAKE_ORCA_BAD_NAME_RESULT", "worktree 名不符"),
            ("FAKE_ORCA_BAD_LAUNCH_HEAD", "HEAD 不符"),
        )):
            task = f"tb{idx}"
            self.add_task_doc(wt_unit, task, "u1")
            self.clear_logs()
            env = self.dispatch_env(**{flag: "1"})
            proc = self.run_dispatch(["task", task], wt_unit, env=env, check=False)
            self.assertNotEqual(proc.returncode, 0, flag)
            self.assertIn(needle, proc.stderr)
            expected_calls = (
                [["worktree", "create"], ["agent", "launch"]]
                if flag == "FAKE_ORCA_BAD_LAUNCH_HEAD"
                else [["worktree", "create"]]
            )
            self.assertEqual([c[:2] for c in self.orca_calls()], expected_calls)
            state = self.read_state(self.state_path(wt_unit))
            self.assertNotIn(task, state["tasks"])

    def test_task_reused_worktree_launch_checks_current_task_branch_head(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.add_task_doc(wt_unit, "t_reuse", "u1")
        unit_head = run(["git", "rev-parse", "HEAD"], wt_unit).stdout.strip()
        proc = self.run_dispatch(["task", "t_reuse"], wt_unit)
        self.assertEqual(json.loads(proc.stdout)["dispatch_count"], 1)
        wt_task = self.tmp / "worktrees" / "t_reuse"
        (wt_task / "change.txt").write_text("x\n", encoding="utf-8")
        run(["git", "add", "change.txt"], wt_task)
        run(["git", "commit", "-m", "advance task branch"], wt_task)
        new_head = run(["git", "rev-parse", "HEAD"], wt_task).stdout.strip()
        self.assertNotEqual(new_head, unit_head)

        # 复用工作区 launch 期望 HEAD = 当前任务分支 HEAD，不是 Unit 基线
        self.clear_logs()
        env = self.dispatch_env(FAKE_ORCA_LAUNCH_HEAD_OVERRIDE=unit_head)
        proc = self.run_dispatch(["task", "t_reuse"], wt_unit, env=env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("HEAD 不符", proc.stderr)
        self.assertEqual([c[:2] for c in self.orca_calls()], [["agent", "launch"]])
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t_reuse"]["executor_dispatch_count"], 1)

        proc = self.run_dispatch(["task", "t_reuse"], wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["dispatch_count"], 2)
        self.assertEqual(result["baseline"], unit_head)
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t_reuse"]["executor_dispatch_count"], 2)

    def test_task_status_reads_task_worktree_copy(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        # Unit 分支副本仍为 进行中，但任务工作区分支副本已是 待验证：拒绝派工
        self.add_task_doc(wt_unit, "t1", "u1", status="进行中")
        self.add_task_worktree(wt_unit, "t1", "u1", status="待验证")
        self.assertIn("状态：进行中", (wt_unit / "docs/tasks/t1.md").read_text(encoding="utf-8"))
        proc = self.run_dispatch(["task", "t1"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("待验证", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

        # 任务工作区副本已放弃：拒绝派工
        self.add_task_doc(wt_unit, "t2", "u1", status="进行中")
        self.add_task_worktree(wt_unit, "t2", "u1", status="已放弃")
        proc = self.run_dispatch(["task", "t2"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("已放弃", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

        # 首次创建任务工作区前读 Unit 分支副本：已放弃拒绝
        self.add_task_doc(wt_unit, "t3", "u1", status="已放弃")
        proc = self.run_dispatch(["task", "t3"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("已放弃", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

    def test_rebase_special_no_worktree_no_count(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.add_task_doc(wt_unit, "u1-rebase", "u1")
        baseline = run(["git", "rev-parse", "HEAD"], wt_unit).stdout.strip()
        proc = self.run_dispatch(["rebase", "u1"], wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["task"], "u1-rebase")
        self.assertEqual(result["branch"], "u1")
        self.assertEqual(result["worktree"], "u1")
        self.assertEqual(result["baseline"], baseline)
        self.assertFalse(result["dispatch_count_written"])
        calls = self.orca_calls()
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][:2], ["agent", "launch"])
        self.assertEqual(calls[0][calls[0].index("--worktree") + 1], "name:u1")
        self.assertEqual(
            calls[0][calls[0].index("--prompt") + 1],
            "按 docs/roles/executor.md 和 docs/tasks/u1-rebase.md 工作",
        )
        state = self.read_state(self.state_path(wt_unit))
        entry = state["tasks"]["u1-rebase"]
        self.assertNotIn("executor_dispatch_count", entry)
        self.assertEqual(entry["rebase_baseline"], baseline)
        # 接受完整任务名，仍不计数
        proc = self.run_dispatch(["rebase", "u1-rebase"], wt_unit)
        self.assertEqual(json.loads(proc.stdout)["task"], "u1-rebase")
        state = self.read_state(self.state_path(wt_unit))
        self.assertNotIn("executor_dispatch_count", state["tasks"]["u1-rebase"])

    def test_dispatch_count_limit_and_launch_failure_no_increment(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.add_task_doc(wt_unit, "t1", "u1")
        self.run_dispatch(["task", "t1"], wt_unit)
        self.run_dispatch(["task", "t1"], wt_unit)  # 复用已有 worktree
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 2)
        # 启动失败不增
        self.clear_logs()
        env = self.dispatch_env(FAKE_ORCA_FAIL_AGENT="1")
        proc = self.run_dispatch(["task", "t1"], wt_unit, env=env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 2)
        # 成功到 3
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], wt_unit)
        self.assertEqual(json.loads(proc.stdout)["dispatch_count"], 3)
        # 3 后再派拒绝，且不调用 orca
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("3", proc.stderr)
        self.assertIn("上报用户", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 3)


class TestStateAndLock(DispatchTestBase):
    def test_lock_serializes_and_atomic_write(self):
        state_dir = self.tmp / "locked"
        state_file = state_dir / "state.json"
        code = (
            "import sys, time; sys.path.insert(0, %r); import orca_dispatch as d\n"
            "def m(s):\n"
            "    n = s.get('counter', 0)\n"
            "    time.sleep(0.25)\n"
            "    s['counter'] = n + 1\n"
            "d.update_state(%r, m)\n"
        ) % (str(TOOLS_DIR), str(state_file))
        start = time.monotonic()
        procs = [
            subprocess.Popen([sys.executable, "-c", code], cwd=self.tmp)
            for _ in range(2)
        ]
        for p in procs:
            self.assertEqual(p.wait(), 0)
        elapsed = time.monotonic() - start
        self.assertGreaterEqual(elapsed, 0.45)
        data = json.loads(state_file.read_text(encoding="utf-8"))
        self.assertEqual(data["counter"], 2)
        self.assertTrue((state_dir / "state.json.lock").exists())
        self.assertEqual(list(state_dir.glob("*.tmp")), [])

    def test_state_location_order_and_errors(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        # 主工作区 main 无法解析 state，报错不猜测
        proc = self.run_dispatch(["read", "missing-handle"], repo, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("无法定位 state", proc.stderr)
        # 任务工作区通过 所属 Unit 解析到 Unit 工作区 state
        self.add_task_doc(wt_unit, "t1", "u1")
        wt_task = self.add_task_worktree(wt_unit, "t1", "u1", status="进行中")
        state = self.state_path(wt_unit)
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({
            "tasks": {"t1": {"executor_dispatch_count": 1, "terminal_handle": "h-task"}},
            "units": {}, "verify": {},
        }, ensure_ascii=False), encoding="utf-8")
        proc = self.run_dispatch(["read", "h-task"], wt_task)
        self.assertIn("结论：通过", proc.stdout)
        log = self.orca_calls()
        self.assertEqual(log[-1][:2], ["terminal", "read"])
        self.assertIn("--limit", log[-1])
        self.assertEqual(log[-1][log[-1].index("--limit") + 1], "4000")
        self.assertEqual(log[-1][log[-1].index("--terminal") + 1], "h-task")
        # ORCA_STATE_FILE 覆盖 worktree 解析
        alt = self.tmp / "alt" / "state.json"
        alt.parent.mkdir()
        alt.write_text(json.dumps({
            "tasks": {"t1": {"terminal_handle": "h-alt"}},
            "units": {}, "verify": {},
        }), encoding="utf-8")
        env = self.dispatch_env(ORCA_STATE_FILE=str(alt))
        proc = self.run_dispatch(["read", "h-alt"], wt_task, env=env)
        self.assertIn("结论：通过", proc.stdout)
        # --state 覆盖 env
        alt2 = self.tmp / "alt2" / "state.json"
        alt2.parent.mkdir()
        alt2.write_text(json.dumps({
            "tasks": {"t1": {"terminal_handle": "h-cli"}},
            "units": {}, "verify": {},
        }), encoding="utf-8")
        env = self.dispatch_env(ORCA_STATE_FILE=str(alt))
        proc = self.run_dispatch(["read", "h-cli", "--state", str(alt2)], wt_task, env=env)
        self.assertIn("结论：通过", proc.stdout)
        # 任务文档指向的 Unit 没有 worktree 时报错
        repo2 = self.make_repo()
        wt_u2 = self.add_unit_worktree(repo2, "u2")
        self.add_task_doc(wt_u2, "t2", "u2")
        wt_t2 = self.add_task_worktree(wt_u2, "t2", "u2")
        run(["git", "-C", str(repo2), "worktree", "remove", "--force", str(wt_u2)], repo2)
        proc = self.run_dispatch(["verify", "task", "t2", "--seat", "Verifier-A (model-a)"], wt_t2, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("找不到分支 u2 的 worktree", proc.stderr)

    def test_handle_send_wait_and_unknown_handle(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        state = self.state_path(wt_unit)
        state.parent.mkdir(parents=True, exist_ok=True)
        state.write_text(json.dumps({
            "tasks": {}, "units": {"u1": {"terminal_handle": "h1"}}, "verify": {},
        }), encoding="utf-8")
        proc = self.run_dispatch(["read", "nope"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("没有落盘 handle", proc.stderr)
        proc = self.run_dispatch(["send", "h1", "--text", "hello"], wt_unit)
        self.assertIn('"sent": true', proc.stdout)
        log = self.orca_calls()
        self.assertEqual(log[-1], ["terminal", "send", "--terminal", "h1", "--text", "hello", "--enter"])
        proc = self.run_dispatch(["wait", "119"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("120", proc.stderr)
        self.clear_logs()
        proc = self.run_dispatch(["wait", "120"], wt_unit)
        self.assertIn('"agents"', proc.stdout)
        self.assertEqual(self.sleep_log.read_text(encoding="utf-8").strip(), "120")
        calls = self.orca_calls()
        self.assertEqual(calls[-1], ["agent", "list", "--json"])


class TestAtomicCleanupWarnings(DispatchTestBase):
    def test_save_state_atomic_cleanup_failure_warns_and_reraises_original(self):
        target = self.tmp / "state.json"
        stderr = io.StringIO()
        with mock.patch(
            "orca_dispatch.os.unlink", side_effect=OSError("cleanup boom")
        ):
            with redirect_stderr(stderr):
                with self.assertRaises(TypeError):
                    orca_dispatch.save_state_atomic(target, {"bad": {1, 2}})
        self.assertIn("清理临时文件失败", stderr.getvalue())
        self.assertIn("cleanup boom", stderr.getvalue())

    def test_atomic_write_text_cleanup_failure_warns_and_reraises_original(self):
        target = self.tmp / "note.txt"
        stderr = io.StringIO()
        with mock.patch(
            "orca_dispatch.os.unlink", side_effect=OSError("cleanup boom")
        ):
            with redirect_stderr(stderr):
                with self.assertRaises(TypeError):
                    orca_dispatch.atomic_write_text(target, object())
        self.assertIn("清理临时文件失败", stderr.getvalue())
        self.assertIn("cleanup boom", stderr.getvalue())


class TestVerifyAndBackfill(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.wt_unit = self.add_unit_worktree(self.repo, "u1", complexity="否")
        self.add_task_doc(self.wt_unit, "t1", "u1")
        self.wt_task = self.add_task_worktree(self.wt_unit, "t1", "u1", status="待验证")
        self.task_head = run(["git", "rev-parse", "HEAD"], self.wt_task).stdout.strip()
        self.unit_head = run(["git", "rev-parse", "HEAD"], self.wt_unit).stdout.strip()
        self.state = self.state_path(self.wt_unit)

    def test_verify_snapshot_round_fillin_and_degradation(self):
        # 文档状态不是 待验证 时拒绝：先切回 进行中 的另一个任务
        self.add_task_doc(self.wt_unit, "t0", "u1", status="待验证")
        wt_t0 = self.add_task_worktree(self.wt_unit, "t0", "u1", status="进行中")
        proc = self.run_dispatch(
            ["verify", "task", "t0", "--seat", "Verifier-A (model-a)"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("待验证", proc.stderr)
        # 未知席位拒绝
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "No Such Seat"], self.wt_unit, check=False
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("非法席位", proc.stderr)

        # 正常新开第 1 轮
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["verify_round"], 1)
        self.assertTrue(result["round_incremented"])
        self.assertEqual(result["snapshot_head"], self.task_head)
        self.assertEqual(result["porcelain"], "")
        expected_base = run(
            ["git", "merge-base", "refs/heads/t1", "refs/heads/u1"], self.wt_unit
        ).stdout.strip()
        self.assertEqual(result["baseline"], expected_base)
        self.assertFalse(result["degradation_combo"])
        self.assertTrue(result["降级组合"].startswith("否"))
        calls = self.orca_calls()
        self.assertEqual(len(calls), 1)
        create = calls[0]
        self.assertEqual(create[:2], ["terminal", "create"])
        self.assertEqual(create[create.index("--worktree") + 1], "name:t1")
        self.assertIn("--keep-open", create)
        self.assertIn("--json", create)
        command = create[create.index("--command") + 1]
        self.assertIn("docs/tasks/t1.md", command)
        self.assertIn(expected_base, command)
        self.assertIn(self.task_head, command)
        self.assertIn("model-a", command)
        handle1 = result["handle"] if "handle" in result else result["attempts"][0]["terminal_handle"]
        state = self.read_state(self.state)
        entry = state["verify"]["task:t1"]
        self.assertEqual(entry["verify_round"], 1)
        self.assertEqual(entry["verify_snapshot"]["head"], self.task_head)
        self.assertEqual(entry["verify_snapshot"]["porcelain"], "")
        self.assertEqual(len(entry["attempts"]), 1)
        self.assertEqual(entry["attempts"][0]["terminal_handle"], handle1)
        self.assertEqual(entry["attempts"][0]["状态"], "运行中")
        self.assertEqual(entry["attempts"][0]["是否生效"], "是")

        # 对象工作区 porcelain 脏：拒绝派工并列出脏文件，不递增
        (self.wt_task / "dirty.txt").write_text("x", encoding="utf-8")
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("dirty.txt", proc.stderr)
        self.assertIn("不干净", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        self.assertEqual(self.read_state(self.state)["verify"]["task:t1"]["verify_round"], 1)
        (self.wt_task / "dirty.txt").unlink()

        # 新开整轮 +1
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-C (model-c)"],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["verify_round"], 2)
        self.assertTrue(result["round_incremented"])
        self.assertEqual(len(result["attempts"]), 1)
        round2_pi_handle = result["attempts"][0]["terminal_handle"]

        # read 旧轮 handle：拒绝，避免误收旧结论
        self.clear_logs()
        proc = self.run_dispatch(["read", handle1], self.wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("旧轮", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

        # --replace 未配 --same-round：直接报错，不静默新开整轮
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--seat", "Verifier-A (model-a)",
                "--replace", "Verifier-C (model-c)",
            ],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("--same-round", proc.stderr)
        self.assertIn("补位", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        self.assertEqual(self.read_state(self.state)["verify"]["task:t1"]["verify_round"], 2)

        # 同轮补位：不递增，旧尝试作废，新尝试生效
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", "Verifier-C (model-c)",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["verify_round"], 2)
        self.assertFalse(result["round_incremented"])
        self.assertTrue(result["same_round"])
        self.assertEqual(result["derived_target_seat"], "Verifier-D (executor-model)")
        self.assertEqual(result["effective_seats"], ["Verifier-D (executor-model)"])
        self.assertEqual(len(self.orca_calls()), 1)
        state = self.read_state(self.state)
        entry = state["verify"]["task:t1"]
        round2 = entry["rounds"]["2"]
        self.assertEqual(len(round2["attempts"]), 2)
        old = [a for a in round2["attempts"] if a["席位"] == "Verifier-C (model-c)"][-1]
        new = [a for a in round2["attempts"] if a["席位"] == "Verifier-D (executor-model)"][-1]
        self.assertEqual(old["状态"], "运行中")
        self.assertEqual(old["是否生效"], "是")
        self.assertEqual(new["状态"], "运行中")
        self.assertEqual(new["是否生效"], "是")
        new_handle = new["terminal_handle"]

        # 软补位并行竞争期间原尝试仍可收取事件，直到首份终稿原子登记
        self.clear_logs()
        proc = self.run_dispatch(["read", round2_pi_handle], self.wt_unit)
        self.assertIn("结论：通过", proc.stdout)
        self.assertEqual(len(self.orca_calls()), 1)

        # 同轮补位时 HEAD 变化：快照失效拒绝，不递增
        (self.wt_task / "extra.txt").write_text("x", encoding="utf-8")
        run(["git", "add", "extra.txt"], self.wt_task)
        run(["git", "commit", "-m", "advance"], self.wt_task)
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", "Verifier-D (executor-model)",
            ],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("快照失效", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        self.assertEqual(self.read_state(self.state)["verify"]["task:t1"]["verify_round"], 2)

        # read 收结论前 HEAD != 快照：拒绝并报快照失效
        self.clear_logs()
        proc = self.run_dispatch(["read", new_handle], self.wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("快照失效", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        # 恢复快照 HEAD 后可读
        run(["git", "reset", "--hard", self.task_head], self.wt_task)
        self.clear_logs()
        proc = self.run_dispatch(["read", new_handle], self.wt_unit)
        self.assertIn("结论：通过", proc.stdout)
        calls = self.orca_calls()
        self.assertEqual(calls[0], [
            "terminal", "read", "--terminal", new_handle, "--limit", "4000", "--json",
        ])

        # 降级组合：Executor (executor-model) 与执行者同家族
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Executor (executor-model)"],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertTrue(result["degradation_combo"])
        self.assertTrue(result["降级组合"].startswith("是"))

    def test_verify_dual_count_and_unit_integration(self):
        # 复杂机制=是：缺一席拒绝
        self.add_task_doc(self.wt_unit, "t2", "u1", complexity="是")
        wt_t2 = self.add_task_worktree(self.wt_unit, "t2", "u1", status="待验证", complexity="是")
        proc = self.run_dispatch(
            ["verify", "task", "t2", "--seat", "Verifier-A (model-a)"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("需要 2 个验证席位", proc.stderr)
        proc = self.run_dispatch(
            [
                "verify", "task", "t2",
                "--seat", "Verifier-A (model-a)",
                "--seat", "Verifier-B (model-b)",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(len(self.orca_calls()), 2)
        self.assertEqual(result["effective_seats"], ["Verifier-A (model-a)", "Verifier-B (model-b)"])
        ExecHarness_call = self.orca_calls()[1]
        ExecHarness_command = ExecHarness_call[ExecHarness_call.index("--command") + 1]
        self.assertIn("exec-harness exec --effort high", ExecHarness_command)
        self.assertIn("--output-format json --output-schema ", ExecHarness_command)
        self.assertIn(str(TOOLS_DIR / "_verifier-verdict.schema.json"), ExecHarness_command)
        self.assertIn("结论写入 verdict", ExecHarness_command)
        self.assertNotIn("--timeout", ExecHarness_command)
        self.assertNotIn("--max-steps", ExecHarness_command)

        # 先取消 t2 的验证尝试并确认停止，释放 Unit 验证并发占位
        state_before_unit = self.read_state(self.state)
        t2_attempts = state_before_unit["verify"]["task:t2"]["rounds"]["1"]["attempts"]
        for attempt in list(t2_attempts):
            proc = self.run_dispatch(["cancel", attempt["attempt_id"]], self.wt_unit)
            self.assertEqual(json.loads(proc.stdout)["stop_status"], "已确认")

        # Unit 集成验证：要求 进行中，快照在 Unit 工作区，基线 merge-base unit main
        current_unit_head = run(["git", "rev-parse", "HEAD"], self.wt_unit).stdout.strip()
        proc = self.run_dispatch(
            ["verify", "unit", "u1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["kind"], "unit")
        self.assertEqual(result["verify_round"], 1)
        self.assertEqual(result["snapshot_head"], current_unit_head)
        expected_base = run(
            ["git", "merge-base", "refs/heads/u1", "refs/heads/main"], self.wt_unit
        ).stdout.strip()
        self.assertEqual(result["baseline"], expected_base)
        create = self.orca_calls()[-1]
        self.assertEqual(create[create.index("--worktree") + 1], "name:u1")
        self.assertIn("docs/units/u1.md", create[create.index("--command") + 1])

    def test_verify_dual_second_terminal_failure_persists_first_attempt(self):
        self.add_task_doc(self.wt_unit, "t2", "u1", complexity="是")
        wt_t2 = self.add_task_worktree(
            self.wt_unit, "t2", "u1", status="待验证", complexity="是"
        )
        t2_head = run(["git", "rev-parse", "HEAD"], wt_t2).stdout.strip()
        env = self.dispatch_env(FAKE_ORCA_FAIL_TERMINAL_SECOND="1")
        proc = self.run_dispatch(
            [
                "verify", "task", "t2",
                "--seat", "Verifier-A (model-a)",
                "--seat", "Verifier-B (model-b)",
            ],
            self.wt_unit, env=env, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("terminal create fail on second seat", proc.stderr)
        self.assertIn("已逐席落盘保留", proc.stderr)
        calls = self.orca_calls()
        self.assertEqual([c[:2] for c in calls], [
            ["terminal", "create"], ["terminal", "create"],
        ])
        state = self.read_state(self.state)
        entry = state["verify"]["task:t2"]
        self.assertEqual(entry["verify_round"], 1)
        self.assertEqual(entry["verify_snapshot"]["head"], t2_head)
        self.assertEqual(entry["rounds"]["1"]["verify_snapshot"]["head"], t2_head)
        self.assertEqual(len(entry["attempts"]), 2)
        first = entry["attempts"][0]
        second = entry["attempts"][1]
        self.assertEqual(first["席位"], "Verifier-A (model-a)")
        self.assertEqual(first["terminal_handle"], "verify-handle-1")
        self.assertEqual(first["状态"], "运行中")
        self.assertEqual(first["是否生效"], "是")
        self.assertEqual(first["快照 HEAD"], t2_head)
        self.assertEqual(second["席位"], "Verifier-B (model-b)")
        self.assertEqual(second["状态"], "席位不可用")
        self.assertEqual(second["是否生效"], "否")
        self.assertIn("terminal create fail on second seat", second["席位失败原因"])

        # 保留的首席尝试可在同轮补位第二席，轮次不递增
        proc = self.run_dispatch(
            [
                "verify", "task", "t2",
                "--seat", "Verifier-B (model-b)",
                "--same-round",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["verify_round"], 1)
        self.assertFalse(result["round_incremented"])
        self.assertTrue(result["same_round"])
        self.assertEqual(
            result["effective_seats"],
            ["Verifier-A (model-a)", "Verifier-B (model-b)"],
        )
        state = self.read_state(self.state)
        entry = state["verify"]["task:t2"]
        self.assertEqual(entry["verify_round"], 1)
        self.assertEqual(len(entry["attempts"]), 3)
        self.assertEqual(
            [a["席位"] for a in entry["attempts"]],
            ["Verifier-A (model-a)", "Verifier-B (model-b)",
             "Verifier-B (model-b)"],
        )
        self.assertEqual(entry["attempts"][1]["状态"], "席位不可用")
        self.assertEqual(entry["attempts"][2]["状态"], "运行中")

    def test_backfill_task_rejects_manual_and_passes_check_docs(self):
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit,
        )
        verify_result = json.loads(proc.stdout)
        snapshot = verify_result["snapshot_head"]
        doc_path = self.wt_task / "docs" / "tasks" / "t1.md"
        before_head = run(["git", "rev-parse", "HEAD"], self.wt_task).stdout.strip()
        original_doc = doc_path.read_text(encoding="utf-8")

        # 拒绝手填 SHA、轮次、结论与证据
        for extra, needle in (
            (["--commit", "deadbeef"], "拒绝手填 --commit"),
            (["--sha", "deadbeef"], "拒绝手填 --sha"),
            (["--已验证提交", "deadbeef"], "拒绝手填 --已验证提交"),
            (["--round", "2"], "拒绝手填 --round"),
            (["--verdict", "Verifier-A (model-a)=通过"], "拒绝手填 --verdict"),
            (["--basis", "手填依据"], "拒绝手填 --basis"),
            (["--evidence", "手填证据"], "拒绝手填 --evidence"),
            (["--issues", "无"], "拒绝手填 --issues"),
        ):
            args = [
                "backfill", "task", "t1",
                "--decision", "合并（验证通过）",
                *extra,
            ]
            proc = self.run_dispatch(args, self.wt_unit, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(needle, proc.stderr)
        self.assertEqual(doc_path.read_text(encoding="utf-8"), original_doc)

        # 无采信终稿时拒绝回填手填替代
        proc = self.run_dispatch(
            ["backfill", "task", "t1", "--decision", "合并（验证通过）"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("拒绝手填替代", proc.stderr)

        # state 中快照不是完整 40 位 SHA：拒绝
        state_data = self.read_state(self.state)
        good_head = state_data["verify"]["task:t1"]["verify_snapshot"]["head"]
        state_data["verify"]["task:t1"]["verify_snapshot"]["head"] = "abc123"
        state_data["verify"]["task:t1"]["rounds"]["1"]["verify_snapshot"]["head"] = "abc123"
        self.state.write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")
        proc = self.run_dispatch(
            ["backfill", "task", "t1", "--decision", "合并"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("40 位 SHA", proc.stderr)
        state_data["verify"]["task:t1"]["verify_snapshot"]["head"] = good_head
        state_data["verify"]["task:t1"]["rounds"]["1"]["verify_snapshot"]["head"] = good_head
        self.state.write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")

        # 先从本尝试最终 turn 收取并采信终稿，再回填
        state = self.read_state(self.state)
        attempt_id = verify_result["attempts"][0]["attempt_id"]
        event = self.make_event(
            state, self.wt_unit, "u1", attempt_id,
            evidence=["逐条满足"], blockers=[],
        )
        self.finalize_attempt(self.wt_unit, attempt_id, event)
        proc = self.run_dispatch(
            [
                "backfill", "task", "t1",
                "--decision", "合并（验证通过）",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["commit"], snapshot)
        self.assertEqual(result["round"], 1)
        self.assertFalse(result["created_commit"])
        text = doc_path.read_text(encoding="utf-8")
        self.assertIn("验证轮次：1", text)
        self.assertIn("- 验证者：Verifier-A (model-a)", text)
        self.assertIn(f"- 已验证提交：{snapshot}", text)
        self.assertIn("- 结论：通过", text)
        self.assertIn("逐条依据：逐条满足", text)
        self.assertIn("另外发现的问题：无", text)
        self.assertIn("决定：合并（验证通过）", text)
        # 只写文件，不提交
        self.assertEqual(run(["git", "rev-parse", "HEAD"], self.wt_task).stdout.strip(), before_head)
        status = run(["git", "status", "--porcelain=v1"], self.wt_task).stdout
        self.assertIn("docs/tasks/t1.md", status)
        # state attempts 回填结论与有效状态
        state = self.read_state(self.state)
        attempt = state["verify"]["task:t1"]["attempts"][0]
        self.assertEqual(attempt["状态"], "有效")
        self.assertEqual(attempt["结论"], "通过")
        self.assertEqual(attempt["是否生效"], "是")
        # 回填格式可通过 check_docs
        proc = run([sys.executable, str(CHECK_DOCS), str(self.wt_task)], self.wt_task, env=self.env)
        self.assertIn("errors=0", proc.stderr)
        self.assertEqual(proc.returncode, 0)

    def test_backfill_unit_and_decision_rejection(self):
        # Unit 回填
        proc = self.run_dispatch(
            ["verify", "unit", "u1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit,
        )
        verify_result = json.loads(proc.stdout)
        snapshot = verify_result["snapshot_head"]
        doc_path = self.wt_unit / "docs" / "units" / "u1.md"
        # 未收取最终事件时拒绝回填
        proc = self.run_dispatch(
            ["backfill", "unit", "u1"], self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("拒绝手填替代", proc.stderr)
        # 拒绝手填结论/证据
        proc = self.run_dispatch(
            ["backfill", "unit", "u1", "--verdict", "Verifier-A (model-a)=通过"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("拒绝手填 --verdict", proc.stderr)
        state = self.read_state(self.state)
        attempt_id = verify_result["attempts"][0]["attempt_id"]
        event = self.make_event(
            state, self.wt_unit, "u1", attempt_id,
            evidence=["验收证据齐全"], blockers=[],
        )
        self.finalize_attempt(self.wt_unit, attempt_id, event)
        # Unit 不接受决定字段
        proc = self.run_dispatch(
            ["backfill", "unit", "u1", "--decision", "合并"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("没有 决定", proc.stderr)
        # 编排者可先把 Unit 状态写成 待合并（与 §5/§6 同一提交），再调用回填
        doc_path.write_text(
            doc_path.read_text(encoding="utf-8").replace("状态：进行中", "状态：待合并", 1),
            encoding="utf-8",
        )
        proc = self.run_dispatch(
            ["backfill", "unit", "u1"], self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["commit"], snapshot)
        text = doc_path.read_text(encoding="utf-8")
        self.assertIn("验证轮次：1", text)
        self.assertIn(f"- 已验证提交：{snapshot}", text)
        self.assertIn("验收结论与证据：验收证据齐全", text)
        self.assertNotIn("决定：", text)
        proc = run([sys.executable, str(CHECK_DOCS), str(self.wt_unit)], self.wt_unit, env=self.env)
        self.assertIn("errors=0", proc.stderr)
        self.assertEqual(proc.returncode, 0)


class TestApprovalGovernance(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.wt_unit = self.add_unit_worktree(self.repo, "u1")
        self.add_task_doc(self.wt_unit, "t1", "u1")
        self.add_task_map(self.wt_unit, "u1", {"t1": {}})
        self.write_governance_config(status="verified", mode="refuse")

    def launch_orchestrator(self, approval_id="unit-ok"):
        payload = self.unit_request_payload(self.wt_unit, "u1")
        self.write_approval(approval_id, "unit_request", payload)
        proc = self.run_dispatch(["unit", "u1"], self.wt_unit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_approval_negative_missing_signature_blocks_dispatch(self):
        self.launch_orchestrator()
        self.clear_logs()
        payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        self.write_approval("unsigned-task", "task_dispatch", payload, signature=None)
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("缺少签名", proc.stderr)
        self.assert_blocked_no_orca(proc, "无签名")

        self.write_approval(
            "bad-signature", "task_dispatch", payload, signature="deadbeef"
        )
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("签名无效", proc.stderr)
        self.assert_blocked_no_orca(proc, "无效签名")

        for path in self.approvals_dir.glob("*.json"):
            path.unlink()
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("缺少匹配的已签名批准", proc.stderr)
        self.assert_blocked_no_orca(proc, "缺少批准文件")

    def test_approval_negative_target_or_acceptance_change_reuses_signature(self):
        self.launch_orchestrator()
        self.clear_logs()
        old_payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        self.write_approval("old-target", "task_dispatch", old_payload)
        task_doc = TASK_DOC.format(
            task="t1", unit="u1", status="进行中", complexity="否"
        ).replace("测试目标。", "改后的目标。")
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t1.md",
            task_doc, self.wt_unit, "change t1 target",
        )
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {"target": "改后的目标。"},
        })
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("拒绝", proc.stderr)
        self.assert_blocked_no_orca(proc, "改目标后复用旧签名")

        new_payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        self.write_approval("old-acceptance", "task_dispatch", new_payload)
        task_doc = task_doc.replace("1. 测试。", "1. 改后的验收。")
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t1.md",
            task_doc, self.wt_unit, "change t1 acceptance",
        )
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {
                "target": "改后的目标。",
                "acceptance": ["1. 改后的验收。"],
            },
        })
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("拒绝", proc.stderr)
        self.assert_blocked_no_orca(proc, "改验收后复用旧签名")

    def test_approval_negative_unit_scope_change_reuses_signature(self):
        old_payload = self.unit_request_payload(self.wt_unit, "u1")
        self.write_approval("unit-old-target", "unit_request", old_payload)
        unit_doc = UNIT_DOC.format(
            unit="u1", status="进行中", complexity="否"
        ).replace("测试目标。", "改后的 Unit 目标。")
        self.write_and_commit(
            self.wt_unit / "docs" / "units" / "u1.md",
            unit_doc, self.wt_unit, "change unit target",
        )
        proc = self.run_dispatch(["unit", "u1"], self.wt_unit, check=False)
        self.assertIn("拒绝", proc.stderr)
        self.assert_blocked_no_orca(proc, "改 Unit 目标后复用旧签名")

        new_payload = self.unit_request_payload(self.wt_unit, "u1")
        self.write_approval("unit-old-acceptance", "unit_request", new_payload)
        unit_doc = unit_doc.replace("1. 测试。", "1. 改后的 Unit 验收。")
        self.write_and_commit(
            self.wt_unit / "docs" / "units" / "u1.md",
            unit_doc, self.wt_unit, "change unit acceptance",
        )
        proc = self.run_dispatch(["unit", "u1"], self.wt_unit, check=False)
        self.assertIn("拒绝", proc.stderr)
        self.assert_blocked_no_orca(proc, "改 Unit 验收后复用旧签名")

    def test_approval_negative_swapped_unit_and_task(self):
        self.launch_orchestrator()
        self.clear_logs()
        payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        swapped_unit = dict(payload)
        swapped_unit["unit"] = "u2"
        self.write_approval("swap-unit", "task_dispatch", swapped_unit)
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assert_blocked_no_orca(proc, "换 Unit")

        swapped_task = dict(payload)
        swapped_task["task"] = "t2"
        self.write_approval("swap-task", "task_dispatch", swapped_task)
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assert_blocked_no_orca(proc, "换任务")

        swapped_repo = dict(payload)
        swapped_repo["repo"] = str(self.tmp / "another-repo" / ".git")
        self.write_approval("swap-repo", "task_dispatch", swapped_repo)
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assert_blocked_no_orca(proc, "换仓库")

        self.write_approval("swap-user", "task_dispatch", payload, user="other")
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("用户身份不符", proc.stderr)
        self.assert_blocked_no_orca(proc, "换用户")

    def test_approval_negative_swapped_candidate_reason_and_target_seat(self):
        self.launch_orchestrator()
        self.add_task_worktree(self.wt_unit, "t1", "u1", status="待验证")
        wt_task = self.tmp / "wt-t1"
        task_head = run(["git", "rev-parse", "HEAD"], wt_task).stdout.strip()
        baseline = run(
            ["git", "merge-base", "refs/heads/t1", "refs/heads/u1"], self.wt_unit
        ).stdout.strip()
        binding = self.approval_binding(self.wt_unit, "u1")
        verify_base = {
            **binding,
            "object_kind": "task",
            "object": "t1",
            "baseline": baseline,
            "candidate": task_head,
        }
        wrong_candidate = dict(verify_base)
        wrong_candidate["candidate"] = "0" * 40
        wrong_candidate["seats"] = ["Verifier-A (model-a)"]
        self.write_approval("wrong-candidate", "verify_attempt", wrong_candidate)
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit, check=False,
        )
        self.assert_blocked_no_orca(proc, "换候选（派验证）")

        self.write_approval(
            "initial-verify", "verify_attempt",
            {**verify_base, "seats": ["Verifier-C (model-c)"]},
        )
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-C (model-c)"],
            self.wt_unit,
        )
        first = json.loads(proc.stdout)
        attempt_id = first["attempts"][0]["attempt_id"]
        self.clear_logs()

        derived_seat = "Verifier-D (executor-model)"
        replacement_base = {
            **verify_base,
            "round": 1,
            "original_attempt_id": attempt_id,
            "reason": "原席失败",
            "target_seat": derived_seat,
        }
        degradation = {
            **verify_base,
            "round": 1,
            "seats": [derived_seat],
            "target_seat": derived_seat,
        }
        replacement_args = [
            "verify", "task", "t1",
            "--same-round",
            "--replace", "Verifier-C (model-c)",
            "--replace-reason", "原席失败",
        ]

        swapped_candidate = dict(replacement_base)
        swapped_candidate["candidate"] = "1" * 40
        self.write_approval("swap-candidate", "replacement", swapped_candidate)
        self.write_approval("deg-for-swaps", "degradation", degradation)
        proc = self.run_dispatch(replacement_args, self.wt_unit, check=False)
        self.assert_blocked_no_orca(proc, "换候选（补位）")

        swapped_reason = dict(replacement_base)
        swapped_reason["reason"] = "另一个原因"
        self.write_approval("swap-reason", "replacement", swapped_reason)
        proc = self.run_dispatch(replacement_args, self.wt_unit, check=False)
        self.assert_blocked_no_orca(proc, "换原因")

        swapped_seat = dict(replacement_base)
        swapped_seat["target_seat"] = "Verifier-B (model-b)"
        self.write_approval("swap-seat", "replacement", swapped_seat)
        proc = self.run_dispatch(replacement_args, self.wt_unit, check=False)
        self.assert_blocked_no_orca(proc, "换目标席")

        (self.approvals_dir / "deg-for-swaps.json").unlink()
        swapped_degradation = dict(degradation)
        swapped_degradation["target_seat"] = "Verifier-B (model-b)"
        self.write_approval("swap-deg-seat", "degradation", swapped_degradation)
        self.write_approval("swap-reason-ok", "replacement", replacement_base)
        proc = self.run_dispatch(replacement_args, self.wt_unit, check=False)
        self.assertIn("degradation", proc.stderr)
        self.assert_blocked_no_orca(proc, "换降级目标席")
        (self.approvals_dir / "swap-reason-ok.json").unlink()
        (self.approvals_dir / "swap-deg-seat.json").unlink()

        self.write_approval("only-replacement", "replacement", replacement_base)
        proc = self.run_dispatch(replacement_args, self.wt_unit, check=False)
        self.assertIn("degradation", proc.stderr)
        self.assert_blocked_no_orca(proc, "补位与降级只批一项（仅补位）")

        (self.approvals_dir / "only-replacement.json").unlink()
        self.write_approval("only-degradation", "degradation", degradation)
        proc = self.run_dispatch(replacement_args, self.wt_unit, check=False)
        self.assertIn("replacement", proc.stderr)
        self.assert_blocked_no_orca(proc, "补位与降级只批一项（仅降级）")

        self.write_approval("valid-replacement", "replacement", replacement_base)
        proc = self.run_dispatch(replacement_args, self.wt_unit)
        result = json.loads(proc.stdout)
        self.assertTrue(result["same_round"])
        self.assertEqual(result["derived_target_seat"], derived_seat)
        self.assertEqual(result["attempts"][0]["席位"], derived_seat)
        self.assertIn("valid-replacement", result["approval_ids"])
        self.assertIn("only-degradation", result["approval_ids"])
        creates = [c for c in self.orca_calls() if c[:2] == ["terminal", "create"]]
        self.assertEqual(len(creates), 1)

    def test_approval_replay_rejected(self):
        self.launch_orchestrator("replay-unit")
        self.clear_logs()
        proc = self.run_dispatch(["unit", "u1"], self.wt_unit, check=False)
        self.assertIn("批准重放", proc.stderr)
        self.assert_blocked_no_orca(proc, "批准重放（Unit 请求）")

        payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        self.write_approval("replay-task", "task_dispatch", payload)
        self.run_dispatch(["task", "t1"], self.wt_unit)
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("批准重放", proc.stderr)
        self.assert_blocked_no_orca(proc, "批准重放（任务派发）")

    def test_signature_channel_warn_then_refuse_two_phase(self):
        self.write_governance_config(status="unverified", mode="refuse")
        self.add_task_doc(self.wt_unit, "t_dep", "u1")
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {},
            "t_dep": {"depends_on": ["t1"]},
        })

        proc = self.run_dispatch(["unit", "u1"], self.wt_unit)
        self.assertIn("警告", proc.stderr)
        self.assertIn("未启用拒绝", proc.stderr)
        self.assertEqual(len(self.orca_calls()), 1)
        self.clear_logs()

        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        self.assertIn("警告", proc.stderr)
        self.assertEqual(len(self.orca_calls()), 2)
        self.assertEqual([c[:2] for c in self.orca_calls()], [
            ["worktree", "create"], ["agent", "launch"],
        ])
        self.clear_logs()

        self.write_governance_config(status="verified", mode="refuse")
        self.add_task_doc(self.wt_unit, "t2", "u1")
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {},
            "t2": {},
            "t_dep": {"depends_on": ["t1"]},
        })
        proc = self.run_dispatch(["task", "t2"], self.wt_unit, check=False)
        self.assertIn("缺少匹配的已签名批准", proc.stderr)
        self.assert_blocked_no_orca(proc, "refuse 未授权派工")

        dependent = self.task_dispatch_payload(self.wt_unit, "u1", "t_dep")
        self.write_approval("dep-approved", "task_dispatch", dependent)
        proc = self.run_dispatch(["task", "t_dep"], self.wt_unit, check=False)
        self.assertIn("依赖未满足", proc.stderr)
        self.assert_blocked_no_orca(proc, "refuse 依赖未满足派工")

        allowed = self.task_dispatch_payload(self.wt_unit, "u1", "t2")
        self.write_approval("t2-allowed", "task_dispatch", allowed)
        proc = self.run_dispatch(["task", "t2"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["task"], "t2")

    def test_authorized_dispatch_registers_operations_and_fixed_role_config(self):
        self.add_task_doc(self.wt_unit, "t2", "u1")
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {},
            "t2": {"depends_on": ["t1"]},
        })
        unit_result = self.launch_orchestrator("ok-unit")
        state = self.read_state(self.state_path(self.wt_unit))
        unit_req = state["registry"]["unit_requests"]["ok-unit"]
        self.assertEqual(unit_req["role"], "coordinator")
        self.assertEqual(unit_req["target_role"], "orchestrator")
        self.assertEqual(unit_req["agent_config"]["agent"], "pi")
        self.assertEqual(
            unit_req["agent_config"]["model"], "executor-model"
        )
        self.assertEqual(
            state["sessions"][unit_result["handle"]]["role"], "orchestrator"
        )
        launch = self.orca_calls()[0]
        self.assertEqual(launch[:2], ["agent", "launch"])
        self.assertEqual(launch[launch.index("--model") + 1], "executor-model")
        self.assertEqual(
            launch[launch.index("--prompt") + 1],
            "按 docs/roles/orchestrator.md 和 docs/units/u1.md 工作",
        )
        self.clear_logs()

        t1_payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        self.write_approval("ok-task1", "task_dispatch", t1_payload)
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        t1_result = json.loads(proc.stdout)
        state = self.read_state(self.state_path(self.wt_unit))
        task_req = state["registry"]["task_dispatches"]["ok-task1"]
        self.assertEqual(task_req["role"], "orchestrator")
        self.assertEqual(task_req["target_role"], "executor")
        self.assertEqual(task_req["agent_config"]["model"], "executor-model")
        self.assertEqual(state["sessions"][t1_result["handle"]]["role"], "executor")
        self.assertEqual([c[:2] for c in self.orca_calls()], [
            ["worktree", "create"], ["agent", "launch"],
        ])
        self.clear_logs()

        early_payload = self.task_dispatch_payload(self.wt_unit, "u1", "t2")
        self.write_approval("early-t2", "task_dispatch", early_payload)
        proc = self.run_dispatch(["task", "t2"], self.wt_unit, check=False)
        self.assertIn("依赖未满足", proc.stderr)
        self.assert_blocked_no_orca(proc, "依赖顺序（t1 未合并）")

        merged_doc = TASK_DOC.format(
            task="t1", unit="u1", status="已合并", complexity="否"
        )
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t1.md",
            merged_doc, self.wt_unit, "mark t1 merged",
        )
        proc = self.run_dispatch(["task", "t2"], self.wt_unit)
        t2_result = json.loads(proc.stdout)
        self.assertEqual([c[:2] for c in self.orca_calls()], [
            ["worktree", "create"], ["agent", "launch"],
        ])
        self.clear_logs()

        wt_t2 = self.tmp / "worktrees" / "t2"
        pending_doc = TASK_DOC.format(
            task="t2", unit="u1", status="待验证", complexity="否"
        )
        self.write_and_commit(
            wt_t2 / "docs" / "tasks" / "t2.md",
            pending_doc, wt_t2, "mark t2 pending verify",
        )
        task_head = run(["git", "rev-parse", "HEAD"], wt_t2).stdout.strip()
        baseline = run(
            ["git", "merge-base", "refs/heads/t2", "refs/heads/u1"], self.wt_unit
        ).stdout.strip()
        binding = self.approval_binding(self.wt_unit, "u1")
        seat = "Verifier-A (model-a)"
        self.write_approval("ok-verify", "verify_attempt", {
            **binding,
            "object_kind": "task",
            "object": "t2",
            "baseline": baseline,
            "candidate": task_head,
            "seats": [seat],
        })
        proc = self.run_dispatch(
            ["verify", "task", "t2", "--seat", seat], self.wt_unit
        )
        verify_result = json.loads(proc.stdout)
        attempt_id = verify_result["attempts"][0]["attempt_id"]
        state = self.read_state(self.state_path(self.wt_unit))
        attempt_reg = state["registry"]["verify_attempts"][attempt_id]
        self.assertEqual(attempt_reg["target_role"], "verifier")
        self.assertEqual(attempt_reg["seat"], seat)
        self.assertEqual(
            state["sessions"][verify_result["attempts"][0]["terminal_handle"]]["role"],
            "verifier",
        )
        command = self.orca_calls()[0][self.orca_calls()[0].index("--command") + 1]
        self.assertIn("print-harness -p --permission-mode auto --model model-a", command)
        self.assertIn("--output-format json", command)
        self.assertIn("--json-schema", command)
        self.assertIn("docs/tasks/t2.md", command)
        self.clear_logs()

        self.write_approval("ok-backfill", "formal_handback", {
            **binding,
            "object_kind": "task",
            "object": "t2",
            "candidate": task_head,
            "round": 1,
        })
        event = self.make_event(
            state, self.wt_unit, "u1", attempt_id,
            evidence=["验收标准 1 通过"], blockers=[],
        )
        self.finalize_attempt(
            self.wt_unit, attempt_id, event,
            handle=verify_result["attempts"][0]["terminal_handle"],
        )
        proc = self.run_dispatch([
            "backfill", "task", "t2",
            "--decision", "合并（验证通过）",
        ], self.wt_unit)
        backfill_result = json.loads(proc.stdout)
        self.assertEqual(backfill_result["request_id"], "ok-backfill")
        state = self.read_state(self.state_path(self.wt_unit))
        self.assertIn("ok-backfill", state["registry"]["handbacks"])
        self.assertEqual(
            state["registry"]["handbacks"]["ok-backfill"]["role"],
            "orchestrator",
        )

        self.clear_logs()
        proc = self.run_dispatch(
            ["task", "t2", "--agent", "claude"], self.wt_unit, check=False
        )
        self.assertIn("unrecognized arguments", proc.stderr)
        self.assert_blocked_no_orca(proc, "未知 agent 参数")
        with self.assertRaises(orca_dispatch.DispatchError) as ctx:
            orca_dispatch.role_launch_config(
                "unknown-agent", unit="u1", doc_rel="docs/units/u1.md", worktree="u1"
            )
        self.assertIn("未知角色或 agent 类型", str(ctx.exception))

    def test_role_and_unit_acl_rejects_wrong_role_and_wrong_unit(self):
        self.add_unit_worktree(self.repo, "u2")
        u1 = self.launch_orchestrator("acl-unit1")
        self.clear_logs()
        wt_u2 = self.tmp / "wt-u2"
        payload_u2 = self.unit_request_payload(wt_u2, "u2")
        self.write_approval("acl-unit2", "unit_request", payload_u2)
        shared_env = self.dispatch_env(
            ORCA_STATE_FILE=str(self.state_path(self.wt_unit))
        )
        proc = self.run_dispatch(["unit", "u2"], wt_u2, env=shared_env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        u2 = json.loads(proc.stdout)
        self.clear_logs()

        task_payload = self.task_dispatch_payload(self.wt_unit, "u1", "t1")
        self.write_approval("acl-task1", "task_dispatch", task_payload)
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        executor = json.loads(proc.stdout)
        self.clear_logs()

        proc = self.run_dispatch(
            ["task", "t1", "--session", executor["handle"]],
            self.wt_unit, check=False,
        )
        self.assertIn("错角色", proc.stderr)
        self.assert_blocked_no_orca(proc, "错角色（执行者冒充编排者派任务）")

        proc = self.run_dispatch(
            ["unit", "u1", "--session", u1["handle"]],
            self.wt_unit, check=False,
        )
        self.assertIn("错角色", proc.stderr)
        self.assert_blocked_no_orca(proc, "错角色（编排者发起 Unit 请求）")

        proc = self.run_dispatch(
            ["task", "t1", "--session", u2["handle"]],
            self.wt_unit, check=False,
        )
        self.assertIn("错 Unit", proc.stderr)
        self.assert_blocked_no_orca(proc, "错 Unit（u2 编排者操作 u1 任务）")

        proc = self.run_dispatch(
            ["send", u1["handle"], "--text", "hi",
             "--session", executor["handle"]],
            self.wt_unit, check=False,
        )
        self.assertIn("错角色", proc.stderr)
        self.assert_blocked_no_orca(proc, "错角色（执行者路由终端 handle）")

        proc = self.run_dispatch(
            ["send", u2["handle"], "--text", "hi",
             "--session", u1["handle"]],
            self.wt_unit, check=False,
        )
        self.assertIn("错 Unit", proc.stderr)
        self.assert_blocked_no_orca(proc, "错 Unit（跨 Unit 路由终端 handle）")

        with self.assertRaises(orca_dispatch.DispatchError) as ctx:
            orca_dispatch.role_launch_config(
                "evil-agent", unit="u1", doc_rel="docs/units/u1.md", worktree="u1"
            )
        self.assertIn("未知角色或 agent 类型", str(ctx.exception))
        print("ASSERT 未知 agent 类型: role_launch_config raised -> ok")


class TestMapApproval(DispatchTestBase):
    def setUp(self):
        super().setUp()
        self.repo = self.make_repo()
        self.wt_unit = self.add_unit_worktree(self.repo, "u1")
        self.add_task_doc(self.wt_unit, "t1", "u1")
        self.add_task_map(self.wt_unit, "u1", {"t1": {}})
        self.write_governance_config(status="verified", mode="refuse")

    def launch_orchestrator(self, approval_id="unit-ok"):
        payload = self.unit_request_payload(self.wt_unit, "u1")
        self.write_approval(approval_id, "unit_request", payload)
        proc = self.run_dispatch(["unit", "u1"], self.wt_unit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)["handle"]

    def sign_map_approval(self, approval_id="map-v1"):
        return self.write_approval(
            approval_id,
            orca_dispatch.schema.MAP_APPROVAL_OPERATION,
            self.map_approval_payload(self.wt_unit, "u1"),
        )

    def verify_payload(self, wt_unit, wt_task, unit, task, seats):
        baseline = run(
            ["git", "merge-base", f"refs/heads/{task}", f"refs/heads/{unit}"],
            wt_unit,
        ).stdout.strip()
        candidate = run(["git", "rev-parse", "HEAD"], wt_task).stdout.strip()
        return {
            **self.approval_binding(wt_unit, unit),
            "object_kind": "task",
            "object": task,
            "baseline": baseline,
            "candidate": candidate,
            "seats": sorted(seats),
        }

    def custom_task_doc(self, task, *, can_change, must_not_change=None,
                        status="进行中"):
        text = TASK_DOC.format(
            task=task, unit="u1", status=status, complexity="否"
        )
        can_block = "\n".join(f"- {item}" for item in can_change)
        must_block = (
            "\n".join(f"- {item}" for item in must_not_change)
            if must_not_change else "- 无"
        )
        return text.replace(
            "可以改：\n- src/**", f"可以改：\n{can_block}"
        ).replace(
            "不能动：\n- 无", f"不能动：\n{must_block}"
        )

    def mark_task_ready_for_verify(self, wt_task, task="t1", complexity="否"):
        self.write_and_commit(
            wt_task / "docs" / "tasks" / f"{task}.md",
            TASK_DOC.format(
                task=task, unit="u1", status="待验证", complexity=complexity
            ),
            wt_task,
            f"{task} 待验证",
        )

    def test_map_approval_positive_covers_dispatch_verify_handback_and_usage(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-positive")
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        dispatch_result = json.loads(proc.stdout)
        self.assertEqual(dispatch_result["approval_ids"], ["map-positive"])
        state = self.read_state(self.state_path(self.wt_unit))
        usage = state["map_approval_usage"]["map-positive"]
        self.assertEqual(usage["total_count"], 1)
        self.assertEqual(usage["operations"]["task_dispatch"], 1)
        self.assertEqual(
            usage["uses"][0]["request_id"], dispatch_result["request_id"]
        )
        registry_record = next(
            r for r in state["registry"]["task_dispatches"].values()
            if r.get("request_id") == dispatch_result["request_id"]
        )
        self.assertEqual(registry_record["approval_ids"], ["map-positive"])

        wt_task = self.tmp / "worktrees" / "t1"
        self.mark_task_ready_for_verify(wt_task)
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            self.wt_unit,
        )
        verify_result = json.loads(proc.stdout)
        self.assertEqual(verify_result["approval_ids"], ["map-positive"])
        state = self.read_state(self.state_path(self.wt_unit))
        usage = state["map_approval_usage"]["map-positive"]
        self.assertEqual(usage["total_count"], 2)
        self.assertEqual(usage["operations"]["verify_attempt"], 1)

        attempt = verify_result["attempts"][0]
        event = self.make_event(
            state, self.wt_unit, "u1", attempt["attempt_id"],
            evidence=["图批准覆盖常规交回"], blockers=[],
        )
        self.set_terminal_event(attempt["terminal_handle"], event)
        proc = self.run_dispatch(
            ["finalize", attempt["attempt_id"]], self.wt_unit
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_dispatch(
            ["backfill", "task", "t1", "--decision", "合并（图批准放行）"],
            self.wt_unit,
        )
        handback_result = json.loads(proc.stdout)
        self.assertEqual(handback_result["approval_ids"], ["map-positive"])
        state = self.read_state(self.state_path(self.wt_unit))
        usage = state["map_approval_usage"]["map-positive"]
        self.assertEqual(usage["total_count"], 3)
        self.assertEqual(usage["operations"]["formal_handback"], 1)
        self.assertEqual(
            [u["operation"] for u in usage["uses"]],
            ["task_dispatch", "verify_attempt", "formal_handback"],
        )
        print(
            "ASSERT 单份图批准覆盖 task_dispatch/verify_attempt/formal_handback "
            "并登记批准 ID 与累计次数=3 -> ok"
        )

    def test_map_approval_does_not_cover_exceptions_and_out_of_map_task(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        self.clear_logs()
        proc = self.run_dispatch(["unit", "u1"], self.wt_unit, check=False)
        self.assertIn("unit_request", proc.stderr)
        self.assert_blocked_no_orca(proc, "图批准不覆盖 unit_request")

        self.add_task_doc(self.wt_unit, "t2", "u1")
        self.clear_logs()
        proc = self.run_dispatch(["task", "t2"], self.wt_unit, check=False)
        self.assertIn("不在 task map", proc.stderr)
        self.assert_blocked_no_orca(proc, "图批准不覆盖图外任务")

        payload = self.task_dispatch_payload(self.wt_unit, "u1", "t2")
        self.write_approval("out-of-map-task", "task_dispatch", payload)
        proc = self.run_dispatch(["task", "t2"], self.wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["approval_ids"], ["out-of-map-task"])
        state = self.read_state(self.state_path(self.wt_unit))
        self.assertEqual(
            state.get("map_approval_usage", {}).get("map-v1", {}).get("total_count", 0),
            0,
        )
        print(
            "ASSERT 图外任务拒绝图批准、单独签名放行且图批准累计次数不增 -> ok"
        )

    def test_replacement_and_degradation_need_separate_signatures_not_map(self):
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {"seats": ["Verifier-C (model-c)"]},
        })
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        wt_task = self.add_task_worktree(self.wt_unit, "t1", "u1", status="待验证")
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-C (model-c)"],
            self.wt_unit,
        )
        first = json.loads(proc.stdout)
        self.assertEqual(first["approval_ids"], ["map-v1"])
        attempt_id = first["attempts"][0]["attempt_id"]
        task_head = run(["git", "rev-parse", "HEAD"], wt_task).stdout.strip()
        baseline = run(
            ["git", "merge-base", "refs/heads/t1", "refs/heads/u1"],
            self.wt_unit,
        ).stdout.strip()
        verify_base = {
            **self.approval_binding(self.wt_unit, "u1"),
            "object_kind": "task",
            "object": "t1",
            "baseline": baseline,
            "candidate": task_head,
        }
        derived = "Verifier-D (executor-model)"
        replacement = {
            **verify_base,
            "round": 1,
            "original_attempt_id": attempt_id,
            "reason": "原席失败",
            "target_seat": derived,
        }
        degradation = {
            **verify_base,
            "round": 1,
            "seats": [derived],
            "target_seat": derived,
        }
        args = [
            "verify", "task", "t1", "--same-round",
            "--replace", "Verifier-C (model-c)",
            "--replace-reason", "原席失败",
        ]
        self.clear_logs()
        proc = self.run_dispatch(args, self.wt_unit, check=False)
        self.assertIn("replacement", proc.stderr)
        self.assertIn("degradation", proc.stderr)
        self.assert_blocked_no_orca(proc, "图批准不覆盖补位与降级")

        self.write_approval("only-replacement", "replacement", replacement)
        self.clear_logs()
        proc = self.run_dispatch(args, self.wt_unit, check=False)
        self.assertIn("degradation", proc.stderr)
        self.assert_blocked_no_orca(proc, "图批准与仅补位批准仍缺降级")

        self.write_approval("only-degradation", "degradation", degradation)
        proc = self.run_dispatch(args, self.wt_unit)
        result = json.loads(proc.stdout)
        self.assertIn("only-replacement", result["approval_ids"])
        self.assertIn("only-degradation", result["approval_ids"])
        self.assertNotIn("map-v1", result["approval_ids"])
        state = self.read_state(self.state_path(self.wt_unit))
        self.assertEqual(state["map_approval_usage"]["map-v1"]["total_count"], 1)
        print(
            "ASSERT 图批准不覆盖 replacement/degradation，两项单独签名齐全后放行 -> ok"
        )

    def test_verify_seat_deviation_needs_separate_signature(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        wt_task = self.add_task_worktree(self.wt_unit, "t1", "u1", status="待验证")
        seat = "Verifier-C (model-c)"
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat],
            self.wt_unit, check=False,
        )
        self.assertIn("席位组合偏离", proc.stderr)
        self.assert_blocked_no_orca(proc, "图批准不覆盖偏离席位组合")

        payload = self.verify_payload(self.wt_unit, wt_task, "u1", "t1", [seat])
        self.write_approval("separate-seats", "verify_attempt", payload)
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], self.wt_unit
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["approval_ids"], ["separate-seats"])
        state = self.read_state(self.state_path(self.wt_unit))
        self.assertEqual(
            state.get("map_approval_usage", {}).get("map-v1", {}).get("total_count", 0),
            0,
        )
        print(
            "ASSERT 偏离 task map 席位组合时图批准拒绝、单独签名放行 -> ok"
        )

    def test_task_target_and_acceptance_change_need_separate_signature(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        text = TASK_DOC.format(
            task="t1", unit="u1", status="进行中", complexity="否"
        ).replace("测试目标。", "改后的目标。").replace(
            "1. 测试。", "1. 改后的验收。"
        )
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t1.md",
            text, self.wt_unit, "change t1 target and acceptance",
        )
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("目标与 task map 不一致", proc.stderr)
        self.assertIn("验收与 task map 不一致", proc.stderr)
        self.assert_blocked_no_orca(proc, "目标与验收变化图批准不覆盖")
        self.write_approval(
            "t1-changed", "task_dispatch",
            self.task_dispatch_payload(self.wt_unit, "u1", "t1"),
        )
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["approval_ids"], ["t1-changed"])
        print(
            "ASSERT 任务目标与验收变化后图批准拒绝、单独签名放行 -> ok"
        )

    def test_scope_paths_out_of_map_and_forbidden_reject_map_approval(self):
        self.add_task_doc(self.wt_unit, "t2", "u1")
        self.add_task_doc(self.wt_unit, "t3", "u1")
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t1.md",
            self.custom_task_doc("t1", can_change=["src/a/**"]),
            self.wt_unit,
            "t1 legal sub-scope",
        )
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t2.md",
            self.custom_task_doc("t2", can_change=["tools/tool.py"]),
            self.wt_unit,
            "t2 out of map scope",
        )
        self.write_and_commit(
            self.wt_unit / "docs" / "tasks" / "t3.md",
            self.custom_task_doc("t3", can_change=["src/secret/x.gd"]),
            self.wt_unit,
            "t3 forbidden path",
        )
        self.add_task_map(self.wt_unit, "u1", {
            "t1": {
                "scope": {
                    "can_change": ["src/**", "tools/**"],
                    "must_not_change": [],
                }
            },
            "t2": {
                "scope": {
                    "can_change": ["src/**"],
                    "must_not_change": [],
                }
            },
            "t3": {
                "scope": {
                    "can_change": ["src/**"],
                    "must_not_change": ["src/secret/**"],
                }
            },
        })
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["approval_ids"], ["map-v1"])
        self.clear_logs()
        proc = self.run_dispatch(["task", "t2"], self.wt_unit, check=False)
        self.assertIn("超出 task map 范围", proc.stderr)
        self.assert_blocked_no_orca(proc, "范围外写入路径图批准拒绝")
        self.write_approval(
            "t2-separate", "task_dispatch",
            self.task_dispatch_payload(self.wt_unit, "u1", "t2"),
        )
        proc = self.run_dispatch(["task", "t2"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["approval_ids"], ["t2-separate"])
        self.clear_logs()
        proc = self.run_dispatch(["task", "t3"], self.wt_unit, check=False)
        self.assertIn("不能动路径", proc.stderr)
        self.assert_blocked_no_orca(proc, "命中不能动路径图批准拒绝")
        print(
            "ASSERT 合法子范围图批准放行，范围外/不能动路径图批准拒绝 -> ok"
        )

    def test_unit_scope_change_invalidates_map_approval_separate_signature_allows(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["approval_ids"], ["map-v1"])
        unit_doc = UNIT_DOC.format(unit="u1", status="进行中", complexity="否")
        self.write_and_commit(
            self.wt_unit / "docs" / "units" / "u1.md",
            unit_doc.replace("测试目标。", "改后的目标。"),
            self.wt_unit,
            "change unit target",
        )
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("图批准已失效", proc.stderr)
        self.assert_blocked_no_orca(proc, "范围摘要变化旧图批准失效")
        self.write_approval(
            "t1-separate", "task_dispatch",
            self.task_dispatch_payload(self.wt_unit, "u1", "t1"),
        )
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["approval_ids"], ["t1-separate"])
        print(
            "ASSERT Unit 范围摘要变化后旧图批准失效，单独签名仍可放行 -> ok"
        )

    def test_map_digest_change_invalidates_and_map_id_reuse_rejected(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-reuse")
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        self.assertEqual(json.loads(proc.stdout)["approval_ids"], ["map-reuse"])
        self.add_task_doc(self.wt_unit, "t2", "u1")
        self.add_task_map(self.wt_unit, "u1", {"t1": {}, "t2": {}})
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("图批准已失效", proc.stderr)
        self.assert_blocked_no_orca(proc, "map 摘要变化旧图批准失效")
        self.write_approval(
            "map-reuse", orca_dispatch.schema.MAP_APPROVAL_OPERATION,
            self.map_approval_payload(self.wt_unit, "u1"),
        )
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("批准 ID 复用", proc.stderr)
        self.assert_blocked_no_orca(proc, "图批准 ID 复用于新摘要被拒")
        print(
            "ASSERT map 摘要变化旧图批准失效，同 ID 重签复用被拒 -> ok"
        )

    def test_dispatch_count_and_verify_round_limits_need_separate_signature(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-v1")
        for expected in (1, 2, 3):
            proc = self.run_dispatch(["task", "t1"], self.wt_unit)
            self.assertEqual(json.loads(proc.stdout)["dispatch_count"], expected)
        self.clear_logs()
        proc = self.run_dispatch(["task", "t1"], self.wt_unit, check=False)
        self.assertIn("3 次派工上限", proc.stderr)
        self.assert_blocked_no_orca(proc, "超重派上限图批准不覆盖")
        self.write_approval(
            "dispatch-over-limit", "task_dispatch",
            self.task_dispatch_payload(self.wt_unit, "u1", "t1"),
        )
        proc = self.run_dispatch(["task", "t1"], self.wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["dispatch_count"], 4)
        self.assertIn("dispatch-over-limit", result["approval_ids"])
        state = self.read_state(self.state_path(self.wt_unit))
        self.assertEqual(state["map_approval_usage"]["map-v1"]["total_count"], 3)

        wt_task = self.tmp / "worktrees" / "t1"
        self.mark_task_ready_for_verify(wt_task)
        seat = "Verifier-A (model-a)"
        for _ in (1, 2):
            proc = self.run_dispatch(
                ["verify", "task", "t1", "--seat", seat], self.wt_unit
            )
            self.assertIn("map-v1", json.loads(proc.stdout)["approval_ids"])
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat],
            self.wt_unit, check=False,
        )
        self.assertIn("验证轮次 3 超过上限 2", proc.stderr)
        self.assert_blocked_no_orca(proc, "超验证轮次上限图批准不覆盖")
        self.write_approval(
            "verify-over-limit", "verify_attempt",
            self.verify_payload(self.wt_unit, wt_task, "u1", "t1", [seat]),
        )
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], self.wt_unit
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["verify_round"], 3)
        self.assertEqual(result["approval_ids"], ["verify-over-limit"])
        state = self.read_state(self.state_path(self.wt_unit))
        self.assertEqual(
            state["map_approval_usage"]["map-v1"]["operations"]["verify_attempt"], 2
        )
        print(
            "ASSERT 派工 3 次/验证 2 轮上限内图批准覆盖，超限转单独签名 -> ok"
        )

    def test_unit_round2_verify_and_handback_by_map_approval(self):
        self.launch_orchestrator()
        self.sign_map_approval("map-unit")
        first = json.loads(
            self.run_dispatch(["verify", "unit", "u1"], self.wt_unit).stdout
        )
        self.assertEqual(first["verify_round"], 1)
        self.assertEqual(first["approval_ids"], ["map-unit"])
        second = json.loads(
            self.run_dispatch(["verify", "unit", "u1"], self.wt_unit).stdout
        )
        self.assertEqual(second["verify_round"], 2)
        self.assertEqual(second["approval_ids"], ["map-unit"])
        attempt = second["attempts"][0]
        state = self.read_state(self.state_path(self.wt_unit))
        event = self.make_event(
            state, self.wt_unit, "u1", attempt["attempt_id"],
            evidence=["Unit 第 2 轮集成验证图批准"], blockers=[],
        )
        self.set_terminal_event(attempt["terminal_handle"], event)
        proc = self.run_dispatch(
            ["finalize", attempt["attempt_id"]], self.wt_unit
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        proc = self.run_dispatch(["backfill", "unit", "u1"], self.wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["round"], 2)
        self.assertEqual(result["approval_ids"], ["map-unit"])
        state = self.read_state(self.state_path(self.wt_unit))
        usage = state["map_approval_usage"]["map-unit"]
        self.assertEqual(usage["operations"]["verify_attempt"], 2)
        self.assertEqual(usage["operations"]["formal_handback"], 1)
        text = (self.wt_unit / "docs" / "units" / "u1.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("验证轮次：2", text)
        print(
            "ASSERT Unit 第 2 轮 verify/handback 按图批准放行并登记累计次数 -> ok"
        )

    def test_repo_task_map_entries_and_digest_binding(self):
        # 模板版：合成仓库的 task map 条目与摘要绑定（原项目读真实仓库图）。
        unit = "u1"
        repo_root = self.wt_unit
        doc = orca_dispatch.parse_doc_basic(repo_root, "unit", unit)
        semantics = orca_dispatch.doc_semantics(doc["lines"], f"Unit {unit} ")
        entry = {
            "target": semantics["target"],
            "scope": semantics["scope"],
            "acceptance": semantics["acceptance"],
            "seats": ["Verifier-A (model-a)", "Verifier-B (model-b)"],
            "round": 2,
        }
        self.add_task_map(
            repo_root, unit,
            {"t1": {"seats": ["Verifier-A (model-a)", "Verifier-B (model-b)"]}},
            unit_entries={"verify": entry, "handback": dict(entry)},
        )
        task_map = orca_dispatch.load_task_map(repo_root, unit)
        data = task_map["data"]
        self.assertIn("t1", data["tasks"])
        task_entry = data["tasks"]["t1"]
        self.assertEqual(
            task_entry["seats"],
            ["Verifier-A (model-a)", "Verifier-B (model-b)"],
        )
        for key in ("verify", "handback"):
            entry = data["unit_integration"][key]
            self.assertIsInstance(entry["round"], int)
            self.assertGreaterEqual(entry["round"], 1)
            self.assertEqual(
                entry["seats"],
                ["Verifier-A (model-a)", "Verifier-B (model-b)"],
            )
        payload = orca_dispatch.map_approval_payload(repo_root, unit, task_map)
        self.assertEqual(payload["task_map_version"], 1)
        self.assertEqual(payload["task_map_digest"], task_map["digest"])
        self.assertEqual(payload["tasks"], data["tasks"])
        self.assertEqual(payload["unit_integration"], data["unit_integration"])
        self.assertEqual(
            payload["limits"],
            {
                "max_dispatches": orca_dispatch.schema.MAX_EXECUTOR_DISPATCHES,
                "max_verify_rounds": orca_dispatch.schema.MAX_VERIFY_ROUNDS,
            },
        )
        task_info = orca_dispatch.parse_doc_basic(repo_root, "task", "t1")
        self.assertEqual(
            orca_dispatch.validate_task_against_map(
                repo_root, unit, "t1",
                task_info["lines"], task_map,
            ),
            [],
        )
        unit_info = orca_dispatch.parse_doc_basic(repo_root, "unit", unit)
        for key in ("verify", "handback"):
            self.assertEqual(
                orca_dispatch.document_map_issues(
                    unit_info["lines"], f"Unit {unit} ",
                    data["unit_integration"][key],
                ),
                [],
            )
        changed = json.loads(json.dumps(data))
        changed["unit_integration"]["verify"]["round"] = (
            data["unit_integration"]["verify"]["round"] + 1
        )
        self.assertNotEqual(
            orca_dispatch.sha256_json(changed), task_map["digest"]
        )
        print(
            "ASSERT task map 含任务与 Unit verify/handback 条目，"
            "席位、摘要与批准载荷绑定 -> ok"
        )

    def run_tty_sign(self, args, answer):
        master, slave = pty.openpty()
        proc = subprocess.Popen(
            [sys.executable, str(SIGN_APPROVAL), *args],
            stdin=slave, stdout=slave, stderr=slave,
            env=self.dispatch_env(), close_fds=True,
        )
        os.close(slave)
        output = b""
        sent = False
        deadline = time.monotonic() + 10
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.2)
                if ready:
                    try:
                        chunk = os.read(master, 4096)
                    except OSError:
                        chunk = b""
                    if chunk:
                        output += chunk
                    elif proc.poll() is not None:
                        break
                if not sent and "yes".encode() in output:
                    os.write(master, answer)
                    sent = True
                if proc.poll() is not None:
                    continue
            if proc.poll() is None:
                proc.kill()
            proc.wait(timeout=5)
        finally:
            os.close(master)
        return proc.returncode, output.decode("utf-8", errors="replace")

    def test_sign_approval_script_rejects_non_tty_and_confirms_tty_summary(self):
        self.add_task_doc(self.wt_unit, "t2", "u1")
        self.add_task_map(self.wt_unit, "u1", {"t1": {}, "t2": {}})
        non_tty = subprocess.run(
            [
                sys.executable, str(SIGN_APPROVAL), "map",
                "--unit", "u1", "--root", str(self.wt_unit),
                "--id", "sign-non-tty",
            ],
            input="yes\n", capture_output=True, text=True,
            env=self.dispatch_env(),
        )
        self.assertNotEqual(non_tty.returncode, 0)
        self.assertIn("TTY", non_tty.stderr)
        self.assertFalse((self.approvals_dir / "sign-non-tty.json").exists())

        rc, output = self.run_tty_sign(
            ["map", "--unit", "u1", "--root", str(self.wt_unit),
             "--id", "sign-tty"],
            b"yes\n",
        )
        self.assertEqual(rc, 0, output)
        self.assertIn("t1", output)
        self.assertIn("src/**", output)
        self.assertIn("Verifier-A (model-a)", output)
        path = self.approvals_dir / "sign-tty.json"
        self.assertTrue(path.is_file())
        document = json.loads(path.read_text(encoding="utf-8"))
        self.assertEqual(document["operation"], "task_map")
        self.assertEqual(document["user"], "user1")
        self.assertEqual(
            document["payload"], self.map_approval_payload(self.wt_unit, "u1")
        )
        self.assertEqual(
            document["signature"],
            self.approval_signature("test-anchor", document),
        )
        rc, output = self.run_tty_sign(
            ["map", "--unit", "u1", "--root", str(self.wt_unit),
             "--id", "sign-declined"],
            b"no\n",
        )
        self.assertNotEqual(rc, 0)
        self.assertFalse((self.approvals_dir / "sign-declined.json").exists())
        print(
            "ASSERT sign_approval.py 非 TTY 拒绝不写文件，TTY 打印任务/路径/席位摘要"
            "并手动确认后写入签名 -> ok"
        )


class RuntimeConcurrencyTests(DispatchTestBase):
    def prepare_task(self, wt_unit, task, unit="u1", complexity="否"):
        self.add_task_doc(wt_unit, task, unit, status="进行中", complexity=complexity)
        return self.add_task_worktree(
            wt_unit, task, unit, status="待验证", complexity=complexity
        )

    def find_attempt(self, state, attempt_id):
        for key, entry in state.get("verify", {}).items():
            for round_key, data in entry.get("rounds", {}).items():
                for attempt in data.get("attempts", []):
                    if attempt.get("attempt_id") == attempt_id:
                        return key, int(round_key), attempt
        raise AssertionError(f"attempt not found: {attempt_id}")

    def test_reservation_persisted_before_launch_binds_handle_and_failure_releases(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.add_task_doc(wt_unit, "t1", "u1")
        self.add_task_doc(wt_unit, "t2", "u1")
        self.add_task_map(wt_unit, "u1", {"t1": {}, "t2": {}})
        self.write_governance_config(status="verified", mode="refuse")
        self.write_approval(
            "unit-ok", "unit_request", self.unit_request_payload(wt_unit, "u1")
        )
        proc = self.run_dispatch(["unit", "u1"], wt_unit)
        self.assertEqual(proc.returncode, 0, proc.stderr)

        state_path = self.state_path(wt_unit)
        payload = self.task_dispatch_payload(wt_unit, "u1", "t1")
        self.write_approval("req-bind", "task_dispatch", payload)
        capture = self.tmp / "captured-state.json"
        env = self.dispatch_env(
            FAKE_ORCA_CAPTURE_STATE=str(capture),
            FAKE_ORCA_CAPTURE_FROM=str(state_path),
        )
        proc = self.run_dispatch(["task", "t1"], wt_unit, env=env)
        result = json.loads(proc.stdout)
        self.assertEqual(result["request_id"], "req-bind")
        captured = json.loads(capture.read_text(encoding="utf-8"))
        reserved = captured["launch_reservations"]["req-bind"]
        self.assertEqual(reserved["status"], "预留")
        self.assertTrue(reserved["占用"])
        self.assertIsNone(reserved["handle"])
        self.assertNotIn("t1", captured["tasks"])
        state = self.read_state(state_path)
        fulfilled = state["launch_reservations"]["req-bind"]
        self.assertEqual(fulfilled["status"], "已兑现")
        self.assertEqual(fulfilled["handle"], result["handle"])
        self.assertTrue(fulfilled["run_id"])
        self.assertTrue(fulfilled["占用"])
        self.assertEqual(state["tasks"]["t1"]["terminal_handle"], result["handle"])
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 1)
        print(
            "ASSERT 预留先落盘 request_id=req-bind status=预留 handle=None，"
            f"绑定 {result['handle']} 后才兑现并计数 -> ok"
        )

        fail_payload = self.task_dispatch_payload(wt_unit, "u1", "t2")
        self.write_approval("req-fail", "task_dispatch", fail_payload)
        capture_fail = self.tmp / "captured-fail.json"
        fail_env = self.dispatch_env(
            FAKE_ORCA_FAIL_AGENT="1",
            FAKE_ORCA_CAPTURE_STATE=str(capture_fail),
            FAKE_ORCA_CAPTURE_FROM=str(state_path),
        )
        proc = self.run_dispatch(["task", "t2"], wt_unit, env=fail_env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        captured = json.loads(capture_fail.read_text(encoding="utf-8"))
        self.assertEqual(captured["launch_reservations"]["req-fail"]["status"], "预留")
        state = self.read_state(state_path)
        released = state["launch_reservations"]["req-fail"]
        self.assertEqual(released["status"], "已释放")
        self.assertFalse(released["占用"])
        self.assertIsNone(released["handle"])
        self.assertNotIn("t2", state["tasks"])
        print(
            "ASSERT 启动失败才释放 req-fail：status=已释放 占用=False，"
            "任务未计数 -> ok"
        )

    def test_same_lock_concurrent_last_online_slot_allows_only_one(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        for task in ("t1", "t2", "t3", "t4"):
            self.add_task_doc(wt_unit, task, "u1")
        self.run_dispatch(["task", "t1"], wt_unit)
        self.run_dispatch(["task", "t2"], wt_unit)
        self.clear_logs()
        env = self.dispatch_env()
        procs = [
            subprocess.Popen(
                [sys.executable, str(DISPATCH), "task", task],
                cwd=str(wt_unit), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True,
            )
            for task in ("t3", "t4")
        ]
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            results.append((proc.returncode, out, err))
        succeeded = [r for r in results if r[0] == 0]
        failed = [r for r in results if r[0] != 0]
        self.assertEqual(len(succeeded), 1, results)
        self.assertEqual(len(failed), 1, results)
        self.assertIn("并发上限", failed[0][2])
        self.assertIn("合计 3", failed[0][2])
        calls = self.orca_calls()
        launches = [c for c in calls if c[:2] == ["agent", "launch"]]
        creates = [c for c in calls if c[:2] == ["worktree", "create"]]
        self.assertEqual(len(launches), 1)
        self.assertEqual(len(creates), 1)
        state = self.read_state(self.state_path(wt_unit))
        active = [
            r for r in state["launch_reservations"].values()
            if r.get("占用") and r.get("status") in ("预留", "已兑现")
        ]
        self.assertEqual(len(active), 3)
        print(
            "ASSERT 同一锁并发抢最后一席：1 成功 1 被并发上限拒绝，"
            "agent_launch=1 worktree_create=1 active=3 -> ok"
        )

    def test_same_lock_concurrent_last_verifier_slot_allows_only_one(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        for task in ("t0", "t1", "t2"):
            self.prepare_task(wt_unit, task)
        self.run_dispatch(
            ["verify", "task", "t0", "--seat", "Verifier-A (model-a)"],
            wt_unit,
        )
        self.clear_logs()
        env = self.dispatch_env()
        procs = [
            subprocess.Popen(
                [
                    sys.executable, str(DISPATCH), "verify", "task", task,
                    "--seat", "Verifier-B (model-b)",
                ],
                cwd=str(wt_unit), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True,
            )
            for task in ("t1", "t2")
        ]
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=30)
            results.append((proc.returncode, out, err))
        self.assertEqual(len([r for r in results if r[0] == 0]), 1, results)
        failed = [r for r in results if r[0] != 0][0]
        self.assertIn("并发上限", failed[2])
        self.assertIn("2 名验证者", failed[2])
        calls = self.orca_calls()
        creates = [c for c in calls if c[:2] == ["terminal", "create"]]
        self.assertEqual(len(creates), 1)
        state = self.read_state(self.state_path(wt_unit))
        active_verifiers = [
            r for r in state["launch_reservations"].values()
            if r.get("占用") and r.get("role") == "verifier"
        ]
        self.assertEqual(len(active_verifiers), 2)
        print(
            "ASSERT 同一锁并发抢最后验证席：1 成功 1 被上限 2 拒绝，"
            "terminal_create=1 active_verifiers=2 -> ok"
        )

    def test_lost_launch_receipt_reconciles_without_duplicate_and_idempotent_replay(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.add_task_doc(wt_unit, "t1", "u1")
        env = self.dispatch_env(FAKE_ORCA_LOSE_LAUNCH_RECEIPT="1")
        proc = self.run_dispatch(["task", "t1"], wt_unit, env=env)
        result = json.loads(proc.stdout)
        calls = self.orca_calls()
        launches = [c for c in calls if c[:2] == ["agent", "launch"]]
        self.assertEqual(len(launches), 1)
        self.assertTrue(any(c[:2] == ["agent", "list"] for c in calls))
        state = self.read_state(self.state_path(wt_unit))
        record = state["launch_reservations"][result["request_id"]]
        self.assertEqual(record["status"], "已兑现")
        self.assertEqual(record["handle"], result["handle"])
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 1)
        self.clear_logs()
        replay = self.run_dispatch(
            ["task", "t1", "--request-id", result["request_id"]], wt_unit
        )
        self.assertEqual(json.loads(replay.stdout)["handle"], result["handle"])
        self.assertEqual(self.orca_calls(), [])
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(state["tasks"]["t1"]["executor_dispatch_count"], 1)
        print(
            "ASSERT 回执丢失先 agent list 对账绑定 handle，launch=1；"
            "同 request_id replay 零 Orca 调用、计数仍 1 -> ok"
        )

        self.add_task_doc(wt_unit, "t2", "u1")
        sim_before = json.loads(self.sim.read_text(encoding="utf-8"))
        self.clear_logs()
        env_retry = self.dispatch_env(
            FAKE_ORCA_LOSE_LAUNCH_RECEIPT="1",
            FAKE_ORCA_LOST_LAUNCH_MODE="not_launched",
        )
        proc = self.run_dispatch(["task", "t2"], wt_unit, env=env_retry)
        result2 = json.loads(proc.stdout)
        calls = self.orca_calls()
        launches = [c for c in calls if c[:2] == ["agent", "launch"]]
        self.assertEqual(len(launches), 2)
        self.assertNotIn("--retry-launch", launches[0])
        retry_index = launches[1].index("--retry-launch")
        op_id = launches[1][retry_index + 1]
        self.assertTrue(op_id.startswith("op-"))
        self.assertEqual(launches[1][0:2], ["agent", "launch"])
        state = self.read_state(self.state_path(wt_unit))
        record2 = state["launch_reservations"][result2["request_id"]]
        self.assertEqual(record2["operation_id"], op_id)
        self.assertEqual(record2["status"], "已兑现")
        self.assertEqual(record2["handle"], result2["handle"])
        self.assertEqual(state["tasks"]["t2"]["executor_dispatch_count"], 1)
        print(
            "ASSERT 回执丢失且 Orca 未列出时用同一 operationId --retry-launch 重试，"
            "未另起新请求 -> ok"
        )

    def test_lost_terminal_receipt_reconciles_by_request_title_and_replays(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        env = self.dispatch_env(FAKE_ORCA_LOSE_TERMINAL_RECEIPT="1")
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            wt_unit, env=env,
        )
        result = json.loads(proc.stdout)
        attempt = result["attempts"][0]
        calls = self.orca_calls()
        creates = [c for c in calls if c[:2] == ["terminal", "create"]]
        self.assertEqual(len(creates), 1)
        self.assertTrue(any(c[:2] == ["terminal", "list"] for c in calls))
        self.assertIn(f"[req:{attempt['request_id']}]", creates[0][creates[0].index("--title") + 1])
        state = self.read_state(self.state_path(wt_unit))
        record = state["launch_reservations"][attempt["request_id"]]
        self.assertEqual(record["status"], "已兑现")
        self.assertEqual(record["handle"], attempt["terminal_handle"])
        self.clear_logs()
        replay = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--seat", "Verifier-A (model-a)",
                "--same-round", "--request-id", attempt["request_id"],
            ],
            wt_unit,
        )
        self.assertEqual(
            json.loads(replay.stdout)["attempts"][0]["terminal_handle"],
            attempt["terminal_handle"],
        )
        self.assertEqual(self.orca_calls(), [])
        print(
            "ASSERT 终端回执丢失按 title 请求标记对账绑定，terminal_create=1；"
            "同 ID replay 零 Orca 调用 -> ok"
        )

    def test_reconcile_restart_observations_unconfirmed_stop_occupies_and_run_stop_distinct(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        for task in ("t1", "t2", "t3"):
            self.prepare_task(wt_unit, task)
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            wt_unit,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        attempt_id = attempt["attempt_id"]
        handle = attempt["terminal_handle"]
        state_path = self.state_path(wt_unit)

        sim = json.loads(self.sim.read_text(encoding="utf-8"))
        sim["terminals"] = []
        self.sim.write_text(json.dumps(sim), encoding="utf-8")
        proc = self.run_dispatch(["reconcile"], wt_unit)
        rec = json.loads(proc.stdout)
        self.assertIn("handle_missing", [o["类型"] for o in rec["observations"]])
        state = self.read_state(state_path)
        attempt_state = self.find_attempt(state, attempt_id)[2]
        self.assertEqual(attempt_state["是否生效"], "是")
        self.assertEqual(attempt_state["状态"], "运行中")
        self.assertEqual(state["launch_reservations"][attempt["request_id"]]["占用"], True)
        self.assertFalse(any(o["类型"] == "run_stopped" for o in state["observations"]))
        print("ASSERT 重启对账记录 handle_missing，未当作运行停止，仍占位 -> ok")

        sim["terminals"] = [{
            "handle": handle, "title": f"verifier [req:{attempt['request_id']}]",
            "status": "pty_closed", "ptyClosed": True,
        }]
        self.sim.write_text(json.dumps(sim), encoding="utf-8")
        proc = self.run_dispatch(["reconcile"], wt_unit)
        rec = json.loads(proc.stdout)
        self.assertIn("pty_closed", [o["类型"] for o in rec["observations"]])
        state = self.read_state(state_path)
        obs_types = [o["类型"] for o in state["observations"]]
        self.assertIn("handle_missing", obs_types)
        self.assertIn("pty_closed", obs_types)
        self.assertNotIn("run_stopped", obs_types)
        print("ASSERT PTY 关闭单独记录 pty_closed，仍不当作具体运行停止 -> ok")

        unconfirmed_env = self.dispatch_env(FAKE_ORCA_UNCONFIRMED_CLOSE="1")
        proc = self.run_dispatch(
            ["cancel", attempt_id], wt_unit, env=unconfirmed_env
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["stop_status"], "未证实")
        self.assertTrue(result["occupies"])
        cancel_id = result["cancel_id"]
        state = self.read_state(state_path)
        self.assertEqual(state["cancel_requests"][cancel_id]["status"], "未证实")
        self.assertFalse(state["stop_receipts"][cancel_id]["confirmed"])
        self.assertTrue(state["launch_reservations"][attempt["request_id"]]["占用"])
        cancelled_attempt = self.find_attempt(state, attempt_id)[2]
        self.assertEqual(cancelled_attempt["是否生效"], "否")
        self.assertEqual(cancelled_attempt["停止状态"], "未证实")
        self.assertFalse(any(o["类型"] == "run_stopped" for o in state["observations"]))
        print(
            "ASSERT 取消未证实：cancel_requests 持久化 未证实、stop_receipts confirmed=False，"
            "预留继续占位 -> ok"
        )

        proc = self.run_dispatch(
            ["verify", "task", "t2", "--seat", "Verifier-B (model-b)"], wt_unit
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t3", "--seat", "Verifier-A (model-a)"],
            wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("并发上限", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        print("ASSERT 停止未证实期间继续占位，第三名验证者被并发上限拒绝 -> ok")

        proc = self.run_dispatch(["reconcile"], wt_unit)
        rec = json.loads(proc.stdout)
        self.assertTrue(
            any(c["cancel_id"] == cancel_id and c["confirmed"] for c in rec["cancel_results"])
        )
        state = self.read_state(state_path)
        self.assertEqual(state["cancel_requests"][cancel_id]["status"], "已确认")
        self.assertTrue(state["stop_receipts"][cancel_id]["confirmed"])
        self.assertEqual(self.find_attempt(state, attempt_id)[2]["停止状态"], "已确认")
        self.assertFalse(state["launch_reservations"][attempt["request_id"]]["占用"])
        obs_types = [o["类型"] for o in state["observations"]]
        self.assertIn("run_stopped", obs_types)
        self.assertIn("pty_closed", obs_types)
        print(
            "ASSERT 重试取消取得停止回执后 run_stopped 与 pty_closed 分别记录，"
            "预留才释放 -> ok"
        )

    def test_hard_deadlines_task_30m_and_unit_40m_revoke_and_cancel(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        t0 = 1_000_000.0
        env0 = self.dispatch_env(ORCA_DISPATCH_NOW=str(t0))
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            wt_unit, env=env0,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        state_path = self.state_path(wt_unit)
        state = self.read_state(state_path)
        stored = self.find_attempt(state, attempt["attempt_id"])[2]
        self.assertEqual(stored["time_limit_seconds"], 30 * 60)
        self.assertEqual(stored["deadline_at"], t0 + 1800)
        print(
            "ASSERT 任务验证每席时限 1800 秒，deadline=start+1800 -> ok"
        )

        proc = self.run_dispatch(
            ["read", attempt["terminal_handle"]], wt_unit,
            env=self.dispatch_env(ORCA_DISPATCH_NOW=str(t0 + 1799)),
        )
        self.assertIn("结论：通过", proc.stdout)
        proc = self.run_dispatch(
            ["reconcile"], wt_unit,
            env=self.dispatch_env(ORCA_DISPATCH_NOW=str(t0 + 1799)),
        )
        self.assertEqual(json.loads(proc.stdout)["expired"], [])

        proc = self.run_dispatch(
            ["reconcile"], wt_unit,
            env=self.dispatch_env(ORCA_DISPATCH_NOW=str(t0 + 1800)),
        )
        rec = json.loads(proc.stdout)
        self.assertEqual([e["attempt_id"] for e in rec["expired"]], [attempt["attempt_id"]])
        state = self.read_state(state_path)
        expired_attempt = self.find_attempt(state, attempt["attempt_id"])[2]
        self.assertEqual(expired_attempt["是否生效"], "否")
        self.assertEqual(expired_attempt["状态"], "超时")
        self.assertEqual(expired_attempt["资格撤销原因"], "硬截止到期")
        cancel_id = expired_attempt["取消请求ID"]
        self.assertEqual(state["cancel_requests"][cancel_id]["reason"], "timeout")
        self.assertEqual(state["cancel_requests"][cancel_id]["status"], "已确认")
        self.assertTrue(state["stop_receipts"][cancel_id]["confirmed"])
        self.assertFalse(state["launch_reservations"][attempt["request_id"]]["占用"])
        proc = self.run_dispatch(
            ["read", attempt["terminal_handle"]], wt_unit,
            env=self.dispatch_env(ORCA_DISPATCH_NOW=str(t0 + 1800)),
            check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        print(
            "ASSERT 到期撤销采信资格（是否生效=否）、生成取消请求并取得停止回执 -> ok"
        )

        t1 = 2_000_000.0
        proc = self.run_dispatch(
            ["verify", "unit", "u1", "--seat", "Verifier-A (model-a)"],
            wt_unit, env=self.dispatch_env(ORCA_DISPATCH_NOW=str(t1)),
        )
        unit_attempt = json.loads(proc.stdout)["attempts"][0]
        state = self.read_state(state_path)
        stored = self.find_attempt(state, unit_attempt["attempt_id"])[2]
        self.assertEqual(stored["time_limit_seconds"], 40 * 60)
        self.assertEqual(stored["deadline_at"], t1 + 2400)
        proc = self.run_dispatch(
            ["reconcile"], wt_unit,
            env=self.dispatch_env(ORCA_DISPATCH_NOW=str(t1 + 2400)),
        )
        rec = json.loads(proc.stdout)
        self.assertEqual([e["attempt_id"] for e in rec["expired"]], [unit_attempt["attempt_id"]])
        print(
            "ASSERT Unit 集成验证每席时限 2400 秒，到期同样撤销并取消 -> ok"
        )

    def test_soft_checkpoint_replacement_competes_and_first_final_wins_even_fail(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            wt_unit,
        )
        first = json.loads(proc.stdout)["attempts"][0]
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", "Verifier-A (model-a)",
                "--replace-reason", "软检查点无新证据",
            ],
            wt_unit,
        )
        replacement_result = json.loads(proc.stdout)
        self.assertEqual(replacement_result["derived_target_seat"], "Verifier-B (model-b)")
        second = replacement_result["attempts"][0]
        state_path = self.state_path(wt_unit)
        state = self.read_state(state_path)
        old_attempt = self.find_attempt(state, first["attempt_id"])[2]
        new_attempt = self.find_attempt(state, second["attempt_id"])[2]
        self.assertEqual(old_attempt["状态"], "运行中")
        self.assertEqual(old_attempt["是否生效"], "是")
        self.assertEqual(new_attempt["状态"], "运行中")
        self.assertEqual(new_attempt["是否生效"], "是")
        self.assertEqual(old_attempt["竞争组"], new_attempt["竞争组"])
        creates = [c for c in self.orca_calls() if c[:2] == ["terminal", "create"]]
        self.assertEqual(len(creates), 1)
        print(
            "ASSERT 软检查点补位并行启动第二尝试，原尝试仍运行且同为竞争组 -> ok"
        )

        state = self.read_state(state_path)
        bad_events = [
            ({"run_id": "run-old-event"}, "旧运行事件"),
            ({"candidate": "0" * 40}, "候选提交"),
            ({"model": "wrong-model"}, "实际模型"),
            ({"repo": str(self.tmp / "other" / ".git")}, "仓库"),
        ]
        for overrides, needle in bad_events:
            event = self.make_event(
                state, wt_unit, "u1", second["attempt_id"], **overrides
            )
            proc = self.finalize_attempt(
                wt_unit, second["attempt_id"], event,
                handle=second["terminal_handle"], check=False,
            )
            self.assertNotEqual(proc.returncode, 0, overrides)
            self.assertIn(needle, proc.stderr)
        state = self.read_state(state_path)
        self.assertEqual(state["final_drafts"], {})
        self.assertEqual(state["accepted_results"], {})
        print(
            "ASSERT 旧运行/错候选/错模型/错仓库最终事件均拒绝登记，终稿与采信为空 -> ok"
        )

        event = self.make_event(
            state, wt_unit, "u1", first["attempt_id"], verdict="不通过"
        )
        self.clear_logs()
        proc = self.finalize_attempt(
            wt_unit, first["attempt_id"], event,
            handle=first["terminal_handle"],
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["winner"], first["attempt_id"])
        self.assertEqual(result["verdict"], "不通过")
        self.assertEqual([r["attempt_id"] for r in result["revoked"]], [second["attempt_id"]])
        self.assertEqual(result["cancel_results"][0]["confirmed"], True)
        state = self.read_state(state_path)
        self.assertIn(result["draft_id"], state["final_drafts"])
        self.assertEqual(state["final_drafts"][result["draft_id"]]["verdict"], "不通过")
        self.assertIn(result["accepted_result_id"], state["accepted_results"])
        self.assertEqual(
            state["accepted_results"][result["accepted_result_id"]]["attempt_id"],
            first["attempt_id"],
        )
        old_state = self.find_attempt(state, first["attempt_id"])[2]
        new_state = self.find_attempt(state, second["attempt_id"])[2]
        self.assertEqual(old_state["状态"], "已完成")
        self.assertEqual(old_state["结论"], "不通过")
        self.assertEqual(old_state["终稿ID"], result["draft_id"])
        self.assertEqual(old_state["采信结果ID"], result["accepted_result_id"])
        self.assertEqual(new_state["是否生效"], "否")
        self.assertEqual(new_state["状态"], "已撤销")
        self.assertEqual(new_state["停止状态"], "已确认")
        cancel_id = new_state["取消请求ID"]
        self.assertEqual(state["cancel_requests"][cancel_id]["status"], "已确认")
        self.assertTrue(state["stop_receipts"][cancel_id]["confirmed"])
        self.assertFalse(state["launch_reservations"][first["request_id"]]["占用"])
        self.assertFalse(state["launch_reservations"][second["request_id"]]["占用"])
        closes = [c for c in self.orca_calls() if c[:2] == ["terminal", "close"]]
        self.assertEqual(len(closes), 1)
        self.assertIn(second["terminal_handle"], closes[0])
        print(
            "ASSERT 首份终稿虽为不通过仍原子登记获胜，终稿/采信/取消请求/停止回执分别持久化，"
            "另一尝试撤销资格并确认取消 -> ok"
        )

        self.clear_logs()
        replay = self.run_dispatch(
            ["finalize", first["attempt_id"]], wt_unit,
        )
        self.assertTrue(json.loads(replay.stdout)["idempotent"])
        self.assertEqual(self.orca_calls(), [])
        late_event = self.make_event(
            state, wt_unit, "u1", second["attempt_id"], verdict="通过"
        )
        proc = self.run_dispatch(
            ["finalize", second["attempt_id"]], wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("非生效", proc.stderr)
        print("ASSERT 同一终稿 replay 幂等零 Orca 调用，落败尝试的迟到终稿被拒绝 -> ok")

    def test_replacement_blocked_by_verifier_cap_and_total_cap(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1", complexity="是")
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--seat", "Verifier-A (model-a)",
                "--seat", "Verifier-B (model-b)",
            ],
            wt_unit,
        )
        first = json.loads(proc.stdout)["attempts"][0]
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", "Verifier-A (model-a)",
                "--replace-reason", "软检查点",
            ],
            wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("2 名验证者", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(len(state["verify"]["task:t1"]["attempts"]), 2)
        print("ASSERT 软补位受同 Unit 验证者上限 2 约束，拒绝时不调用 Orca -> ok")

        repo2 = self.make_repo()
        wt_unit2 = self.add_unit_worktree(repo2, "u2")
        for task in ("a1", "a2"):
            self.add_task_doc(wt_unit2, task, "u2")
        self.run_dispatch(["task", "a1"], wt_unit2)
        self.run_dispatch(["task", "a2"], wt_unit2)
        self.prepare_task(wt_unit2, "a3", unit="u2")
        proc = self.run_dispatch(
            ["verify", "task", "a3", "--seat", "Verifier-A (model-a)"],
            wt_unit2,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "a3",
                "--same-round",
                "--replace", "Verifier-A (model-a)",
                "--replace-reason", "软检查点",
            ],
            wt_unit2, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("合计 3", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        print(
            "ASSERT 软补位同时受在线执行者+验证者合计上限 3 约束（1 验证+2 执行占满），"
            "拒绝时不调用 Orca -> ok"
        )

    def test_concurrent_finalize_atomic_single_winner(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Verifier-A (model-a)"],
            wt_unit,
        )
        first = json.loads(proc.stdout)["attempts"][0]
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", "Verifier-A (model-a)",
                "--replace-reason", "软检查点",
            ],
            wt_unit,
        )
        second = json.loads(proc.stdout)["attempts"][0]
        state = self.read_state(self.state_path(wt_unit))
        events = [
            self.make_event(
                state, wt_unit, "u1", attempt["attempt_id"], verdict="不通过"
            )
            for attempt in (first, second)
        ]
        for attempt, event in zip((first, second), events):
            self.set_terminal_event(attempt["terminal_handle"], event)
        env = self.dispatch_env()
        procs = [
            subprocess.Popen(
                [
                    sys.executable, str(DISPATCH), "finalize",
                    attempt["attempt_id"],
                ],
                cwd=str(wt_unit), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True,
            )
            for attempt, event in zip((first, second), events)
        ]
        results = []
        for p in procs:
            out, err = p.communicate(timeout=30)
            results.append((p.returncode, out, err))
        self.assertEqual(len([r for r in results if r[0] == 0]), 1, results)
        self.assertEqual(len([r for r in results if r[0] != 0]), 1, results)
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(len(state["final_drafts"]), 1)
        self.assertEqual(len(state["accepted_results"]), 1)
        accepted = list(state["accepted_results"].values())[0]
        self.assertEqual(accepted["verdict"], "不通过")
        winner_id = accepted["attempt_id"]
        loser_id = (
            second["attempt_id"] if winner_id == first["attempt_id"]
            else first["attempt_id"]
        )
        winner = self.find_attempt(state, winner_id)[2]
        loser = self.find_attempt(state, loser_id)[2]
        self.assertEqual(winner["状态"], "已完成")
        self.assertEqual(loser["是否生效"], "否")
        self.assertEqual(loser["状态"], "已撤销")
        self.assertEqual(loser["停止状态"], "已确认")
        print(
            "ASSERT 两尝试并发 finalize 同一锁内仅一份终稿/采信获胜（结论不通过也获胜），"
            "另一尝试撤销并确认停止 -> ok"
        )

    def test_dual_verify_model_family_constraint(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1", complexity="是")
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--seat", "Verifier-D (executor-model)",
                "--seat", "Executor (executor-model)",
            ],
            wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("模型家族必须不同", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        print("ASSERT 双验同模型家族 ds+ds 被拒绝，Orca 调用 0 -> ok")

        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--seat", "Verifier-D (executor-model)",
                "--seat", "Verifier-A (model-a)",
            ],
            wt_unit,
        )
        attempts = json.loads(proc.stdout)["attempts"]
        self.assertEqual(len(attempts), 2)
        families = [
            orca_dispatch.schema.MODEL_FAMILY[a["席位"]] for a in attempts
        ]
        self.assertEqual(len(set(families)), 2)
        state = self.read_state(self.state_path(wt_unit))
        accepted_ids = []
        for attempt in attempts:
            event = self.make_event(state, wt_unit, "u1", attempt["attempt_id"])
            proc = self.finalize_attempt(
                wt_unit, attempt["attempt_id"], event,
                handle=attempt["terminal_handle"],
            )
            accepted_ids.append(json.loads(proc.stdout)["accepted_result_id"])
            state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(len(state["accepted_results"]), 2)
        self.assertEqual(len(state["final_drafts"]), 2)
        print(
            "ASSERT 双验家族不同 放行并分别登记终稿/采信，双验组合家族不同 -> ok"
        )


class SeatsEvidenceTests(DispatchTestBase):
    def prepare_task(self, wt_unit, task, unit="u1", complexity="否"):
        self.add_task_doc(wt_unit, task, unit, status="进行中", complexity=complexity)
        return self.add_task_worktree(
            wt_unit, task, unit, status="待验证", complexity=complexity
        )

    def launch_orchestrator(self, wt_unit, unit="u1", approval_id="unit-ok"):
        self.write_governance_config(status="verified", mode="refuse")
        payload = self.unit_request_payload(wt_unit, unit)
        self.write_approval(approval_id, "unit_request", payload)
        proc = self.run_dispatch(["unit", unit], wt_unit)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)["handle"]

    def verify_payload(self, wt_unit, wt_task, unit, task, seats):
        baseline = run(
            ["git", "merge-base", f"refs/heads/{task}", f"refs/heads/{unit}"],
            wt_unit,
        ).stdout.strip()
        candidate = run(["git", "rev-parse", "HEAD"], wt_task).stdout.strip()
        return {
            **self.approval_binding(wt_unit, unit),
            "object_kind": "task",
            "object": task,
            "baseline": baseline,
            "candidate": candidate,
            "seats": sorted(seats),
        }

    def test_auto_seat_priority_unavailable_reason_and_dual_family(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        proc = self.run_dispatch(["verify", "task", "t1"], wt_unit)
        first = json.loads(proc.stdout)
        self.assertEqual(first["attempts"][0]["席位"], "Verifier-A (model-a)")
        self.assertEqual(first["effective_seats"], ["Verifier-A (model-a)"])
        self.assertEqual(len(self.orca_calls()), 1)
        print("ASSERT 无 --seat 时按 SEATS 顺位自动首派 Verifier-A (model-a) -> ok")

        self.clear_logs()
        self.prepare_task(wt_unit, "t2")
        env = self.dispatch_env(FAKE_ORCA_FAIL_TERMINAL_SEAT="model-a")
        proc = self.run_dispatch(["verify", "task", "t2"], wt_unit, env=env)
        result = json.loads(proc.stdout)
        self.assertEqual(result["effective_seats"], ["Verifier-B (model-b)"])
        self.assertEqual(result["attempts"][0]["席位"], "Verifier-B (model-b)")
        self.assertEqual(len(result["skipped_seats"]), 1)
        self.assertEqual(
            result["skipped_seats"][0]["seat"], "Verifier-A (model-a)"
        )
        self.assertIn("terminal create unavailable", result["skipped_seats"][0]["reason"])
        state = self.read_state(self.state_path(wt_unit))
        attempts = state["verify"]["task:t2"]["attempts"]
        self.assertEqual(attempts[0]["席位"], "Verifier-A (model-a)")
        self.assertEqual(attempts[0]["状态"], "席位不可用")
        self.assertEqual(attempts[0]["是否生效"], "否")
        self.assertIn("terminal create unavailable", attempts[0]["席位失败原因"])
        self.assertEqual(attempts[1]["席位"], "Verifier-B (model-b)")
        self.assertEqual(attempts[1]["状态"], "运行中")
        print(
            "ASSERT 席位不可用留下 状态=席位不可用/是否生效=否/席位失败原因 后"
            "按顺位改派 ExecHarness，不静默跳席 -> ok"
        )

        repo2 = self.make_repo()
        wt_unit2 = self.add_unit_worktree(repo2, "u2")
        self.prepare_task(wt_unit2, "d1", unit="u2", complexity="是")
        proc = self.run_dispatch(["verify", "task", "d1"], wt_unit2)
        result = json.loads(proc.stdout)
        self.assertEqual(
            [a["席位"] for a in result["attempts"]],
            ["Verifier-A (model-a)", "Verifier-B (model-b)"],
        )
        families = [
            orca_dispatch.schema.MODEL_FAMILY[a["席位"]] for a in result["attempts"]
        ]
        self.assertEqual(len(set(families)), 2)
        print("ASSERT 复杂机制=是 自动首派 SEATS 顺位前两个不同家族席位 -> ok")

    def test_exit_without_final_reason_and_replacement_derives_next_seat(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        proc = self.run_dispatch(["verify", "task", "t1"], wt_unit)
        attempt = json.loads(proc.stdout)["attempts"][0]
        handle = attempt["terminal_handle"]
        sim = json.loads(self.sim.read_text(encoding="utf-8"))
        for item in sim["terminals"]:
            if item.get("handle") == handle:
                item["status"] = "exited"
                item["exitCode"] = 0
        self.sim.write_text(json.dumps(sim, ensure_ascii=False), encoding="utf-8")
        proc = self.run_dispatch(["reconcile"], wt_unit)
        rec = json.loads(proc.stdout)
        self.assertTrue(
            any(o["类型"] == "exited_without_final" for o in rec["observations"])
        )
        state = self.read_state(self.state_path(wt_unit))
        stored = self.find_attempt_in_state(state, attempt["attempt_id"])[2]
        self.assertEqual(stored["状态"], "退出无终稿")
        self.assertEqual(stored["是否生效"], "否")
        self.assertIn("进程退出", stored["资格撤销原因"])
        self.assertIn("进程退出", stored["席位失败原因"])
        self.assertFalse(
            state["launch_reservations"][attempt["request_id"]]["占用"]
        )
        print(
            "ASSERT 终端退出无终稿：observation=exited_without_final，"
            "尝试记录 状态=退出无终稿 与可核查原因，释放占位 -> ok"
        )

        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", "Verifier-A (model-a)",
                "--replace-reason", "退出无终稿",
            ],
            wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["derived_target_seat"], "Verifier-B (model-b)")
        self.assertEqual(result["attempts"][0]["席位"], "Verifier-B (model-b)")
        self.assertEqual(result["effective_seats"], ["Verifier-B (model-b)"])
        creates = [c for c in self.orca_calls() if c[:2] == ["terminal", "create"]]
        self.assertEqual(len(creates), 1)
        self.assertIn("exec-harness exec", creates[0][creates[0].index("--command") + 1])
        print(
            "ASSERT 补位省略 --seat 时由脚本推导下一合法席 ExecHarness，旧失败原因保留 -> ok"
        )

    def test_pending_replacement_degradation_binding_and_old_final_invalidates(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        wt_task = self.prepare_task(wt_unit, "t1")
        orch = self.launch_orchestrator(wt_unit)
        initial_seat = "Verifier-C (model-c)"
        self.write_approval("initial-seat", "verify_attempt", {
            **self.verify_payload(wt_unit, wt_task, "u1", "t1", [initial_seat]),
        })
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", initial_seat, "--session", orch],
            wt_unit,
        )
        initial = json.loads(proc.stdout)
        attempt_id = initial["attempts"][0]["attempt_id"]
        handle = initial["attempts"][0]["terminal_handle"]
        self.clear_logs()

        replacement_args = [
            "verify", "task", "t1",
            "--same-round",
            "--replace", initial_seat,
            "--replace-reason", "原席失效",
            "--session", orch,
        ]
        proc = self.run_dispatch(replacement_args, wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("replacement", proc.stderr)
        self.assertIn("degradation", proc.stderr)
        self.assertIn("待批请求", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        state = self.read_state(self.state_path(wt_unit))
        pending = list(state["pending_approval_requests"].values())
        self.assertEqual(len(pending), 2)
        by_op = {r["operation"]: r for r in pending}
        self.assertEqual(set(by_op), {"replacement", "degradation"})
        derived = "Verifier-D (executor-model)"
        for record in pending:
            self.assertEqual(record["status"], "待批准")
            payload = record["payload"]
            self.assertEqual(payload["repo"], orca_dispatch.repo_identity(wt_unit))
            self.assertEqual(payload["unit"], "u1")
            self.assertEqual(payload["object_kind"], "task")
            self.assertEqual(payload["object"], "t1")
            self.assertEqual(payload["candidate"], self.verify_payload(
                wt_unit, wt_task, "u1", "t1", [initial_seat]
            )["candidate"])
            self.assertEqual(payload["round"], 1)
            self.assertEqual(payload["target_seat"], derived)
            self.assertEqual(record["related_attempt_id"], attempt_id)
        self.assertEqual(by_op["replacement"]["payload"]["original_attempt_id"], attempt_id)
        self.assertEqual(by_op["replacement"]["payload"]["reason"], "原席失效")
        self.assertEqual(by_op["degradation"]["payload"]["seats"], [derived])
        print(
            "ASSERT 补位推导 ds 降级席并生成 replacement+degradation 待批请求，"
            "两项 payload 绑定 repo/Unit/task/base/candidate/round/原尝试/原因/目标席 -> ok"
        )

        self.write_approval(
            "rep-only", "replacement", by_op["replacement"]["payload"]
        )
        proc = self.run_dispatch(replacement_args, wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("degradation", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        state = self.read_state(self.state_path(wt_unit))
        self.assertNotIn("rep-only", state["consumed_approvals"])
        self.assertEqual(
            state["pending_approval_requests"][
                orca_dispatch.pending_request_id(
                    "degradation", by_op["degradation"]["payload"]
                )
            ]["status"],
            "待批准",
        )
        print("ASSERT 降级未批时阻塞该席并保留待裁决请求，不消费 replacement 批准 -> ok")

        state = self.read_state(self.state_path(wt_unit))
        event = self.make_event(state, wt_unit, "u1", attempt_id)
        self.finalize_attempt(wt_unit, attempt_id, event, handle=handle)
        state = self.read_state(self.state_path(wt_unit))
        for record in state["pending_approval_requests"].values():
            self.assertEqual(record["status"], "已失效")
            self.assertIn("终稿", record["invalidated_reason"])
        self.assertTrue(state["accepted_results"])
        self.clear_logs()
        proc = self.run_dispatch(replacement_args, wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("补位前已收到合格原席终稿", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        print("ASSERT 原席终稿采信后旧补位待批请求失效，再派补位零 Orca 调用被拒 -> ok")

    def test_approval_id_bound_to_request_lost_receipt_reconciles_once(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        wt_task = self.prepare_task(wt_unit, "t1")
        orch = self.launch_orchestrator(wt_unit)
        seat = "Verifier-A (model-a)"
        payload = self.verify_payload(wt_unit, wt_task, "u1", "t1", [seat])
        self.write_approval("approve-seat", "verify_attempt", payload)
        env = self.dispatch_env(FAKE_ORCA_LOSE_TERMINAL_RECEIPT="1")
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat, "--session", orch],
            wt_unit, env=env,
        )
        result = json.loads(proc.stdout)
        handle = result["attempts"][0]["terminal_handle"]
        self.assertEqual(result["request_id"], "approve-seat")
        self.assertTrue(handle.startswith("verify-handle-"))
        calls = self.orca_calls()
        creates = [c for c in calls if c[:2] == ["terminal", "create"]]
        self.assertEqual(len(creates), 1)
        self.assertTrue(any(c[:2] == ["terminal", "list"] for c in calls))
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(
            state["consumed_approvals"]["approve-seat"]["request_id"], "approve-seat"
        )
        reservation = state["launch_reservations"]["approve-seat"]
        self.assertEqual(reservation["approval_ids"], ["approve-seat"])
        self.assertEqual(reservation["handle"], handle)
        print(
            "ASSERT 批准 ID=approve-seat 一次性绑定启动请求，终端回执丢失按同一请求"
            "对账绑定 handle -> ok"
        )

        self.clear_logs()
        replay = self.run_dispatch(
            [
                "verify", "task", "t1", "--seat", seat,
                "--request-id", "approve-seat", "--session", orch,
            ],
            wt_unit,
        )
        self.assertEqual(
            json.loads(replay.stdout)["attempts"][0]["terminal_handle"],
            handle,
        )
        self.assertEqual(self.orca_calls(), [])
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat, "--session", orch],
            wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("批准重放", proc.stderr)
        self.assertEqual(self.orca_calls(), [])
        print(
            "ASSERT 同 request_id replay 零 Orca 调用；消费过的批准再次启动被拒为批准重放 -> ok"
        )

    def test_interactive_final_turn_gap_wrong_source_and_backfill_evidence(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        seat = "Verifier-C (model-c)"
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], wt_unit,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        attempt_id = attempt["attempt_id"]
        handle = attempt["terminal_handle"]
        state_path = self.state_path(wt_unit)
        self.clear_logs()

        proc = self.run_dispatch(
            ["finalize", attempt_id, "--event", "{}"], wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("拒绝手填替代", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

        proc = self.run_dispatch(["collect", attempt_id], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("证据缺口", proc.stderr)
        self.assertIn("可用材料", proc.stderr)
        state = self.read_state(state_path)
        gap = state["evidence_gaps"][attempt_id]
        self.assertIn("交互席最终 turn 事件", gap["missing"])
        self.assertIn("terminal", gap["available"])
        self.assertEqual(state["final_drafts"], {})
        print(
            "ASSERT 拒绝 --event 手填；缺少交互席最终 turn 时暴露缺口字段与可用终端材料 -> ok"
        )

        state = self.read_state(state_path)
        event = self.make_event(state, wt_unit, "u1", attempt_id)
        self.set_terminal_event(
            handle, event,
            turns=[{"id": "turn-1", "final": False, "event": event}],
        )
        proc = self.run_dispatch(["collect", attempt_id], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("最后一个 turn 尚未终结", proc.stderr)
        state = self.read_state(state_path)
        self.assertIn("last_turn", state["evidence_gaps"][attempt_id]["available"])
        self.assertEqual(state["final_drafts"], {})

        missing_evidence = dict(event)
        missing_evidence.pop("evidence")
        self.set_terminal_event(handle, missing_evidence)
        proc = self.run_dispatch(["collect", attempt_id], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("evidence", proc.stderr)
        self.assertIn("可用材料", proc.stderr)
        state = self.read_state(state_path)
        self.assertIn("evidence", state["evidence_gaps"][attempt_id]["missing"])
        print(
            "ASSERT 最后 turn 未终结与缺少 evidence 均先记录缺口/可用材料，不登记终稿 -> ok"
        )

        wrong = dict(event)
        wrong["attempt_id"] = "attempt-other"
        self.set_terminal_event(handle, wrong)
        proc = self.run_dispatch(["finalize", attempt_id], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("错误来源回填", proc.stderr)
        state = self.read_state(state_path)
        self.assertEqual(state["final_drafts"], {})
        self.assertEqual(state["accepted_results"], {})
        print("ASSERT 错误来源（attempt_id 不符）的最终事件被拒，终稿与采信为空 -> ok")

        self.set_terminal_event(handle, event)
        proc = self.run_dispatch(["finalize", attempt_id], wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["verdict"], "通过")
        self.assertEqual(result["evidence"], ["验收证据齐全"])
        state = self.read_state(state_path)
        self.assertEqual(
            state["collected_events"][attempt_id]["source"], "final_turn"
        )
        self.assertNotIn(attempt_id, state["evidence_gaps"])
        proc = self.run_dispatch(
            ["backfill", "task", "t1", "--decision", "合并（验证通过）"],
            wt_unit,
        )
        backfill = json.loads(proc.stdout)
        self.assertEqual(backfill["conclusions"], {seat: "通过"})
        self.assertEqual(
            backfill["evidence"], {seat: ["验收证据齐全"]}
        )
        text = (self.tmp / "wt-t1" / "docs" / "tasks" / "t1.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("逐条依据：验收证据齐全", text)
        print("ASSERT 仅消费本尝试最终 turn 事件采信并回填结论/证据 -> ok")

    def test_exec_harness_structured_output_source_model_and_conclusion_format(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        seat = "Verifier-B (model-b)"
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], wt_unit,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        attempt_id = attempt["attempt_id"]
        handle = attempt["terminal_handle"]
        state_path = self.state_path(wt_unit)
        model = orca_dispatch.schema.SEAT_MODEL[seat]
        env = self.dispatch_env(FAKE_ORCA_REAL_TERMINAL_SHAPE="1")

        def exec_result(verdict="通过", evidence=None, blockers=None, **overrides):
            payload = {
                "schemaVersion": 1,
                "type": "exec.result",
                "runId": "exec_turn_example001",
                "sessionId": "session_example001",
                "turnId": "turn_example001",
                "status": "succeeded",
                "durationMs": 450000,
                "model": {
                    "modelId": "model-b",
                    "providerId": "provider-b",
                    "providerKind": "provider-managed",
                    "providerSource": "provider",
                    "structuredOutputMode": "native_strict",
                    "variant": "thinking",
                },
                "requestedModel": {
                    "modelId": "model-b",
                    "providerId": "provider-b",
                    "providerKind": "provider-managed",
                    "providerSource": "provider",
                    "variant": "thinking",
                },
                "output": {
                    "verdict": verdict,
                    "evidence": (
                        evidence if evidence is not None
                        else ["结构化输出席位依据"]
                    ),
                    "blockers": blockers if blockers is not None else [],
                },
                "usage": {
                    "cacheReadTokens": 1000000,
                    "inputTokens": 80000,
                    "outputTokens": 20000,
                    "totalTokens": 1100000,
                },
                "usageIncomplete": False,
                "usageSource": "completed_responses",
                "usageTotalIncludesCacheRead": True,
            }
            payload.update(overrides)
            return payload

        def set_output(payload):
            sim = json.loads(self.sim.read_text(encoding="utf-8"))
            for item in sim["terminals"]:
                if item.get("handle") == handle:
                    item.pop("turns", None)
                    item["output"] = "\n".join([
                        "user@host:~/workspaces/example$",
                        json.dumps(payload, ensure_ascii=False),
                        "user@host:~/workspaces/example$",
                    ])
            self.sim.write_text(json.dumps(sim, ensure_ascii=False), encoding="utf-8")

        def collect_fails(payload, needle):
            set_output(payload)
            proc = self.run_dispatch(
                ["collect", attempt_id], wt_unit, env=env, check=False,
            )
            self.assertNotEqual(proc.returncode, 0, needle)
            self.assertIn(needle, proc.stderr)
            state = self.read_state(state_path)
            self.assertNotIn(attempt_id, state["collected_events"])
            self.assertIn(attempt_id, state["evidence_gaps"])
            return proc, state

        proc, state = collect_fails(exec_result(verdict="maybe"), "结论格式非法")
        self.assertIn("可用材料", proc.stderr)
        gap = state["evidence_gaps"][attempt_id]
        self.assertIn("结论格式非法", gap["reason"])
        self.assertIn("available", gap)

        missing_output = exec_result()
        missing_output.pop("output")
        collect_fails(missing_output, "缺少 output")

        missing_verdict = exec_result()
        missing_verdict["output"].pop("verdict")
        collect_fails(missing_verdict, "verdict")

        forged_top = exec_result()
        forged_top.update({
            "verdict": "不通过",
            "evidence": ["顶层伪造"],
            "blockers": ["伪造阻塞"],
        })
        collect_fails(forged_top, "顶层结论字段")
        forged_without_output = {
            **forged_top,
        }
        forged_without_output.pop("output")
        collect_fails(forged_without_output, "顶层结论字段")
        collect_fails(exec_result(status="running"), "非 final")
        collect_fails(exec_result(final=False), "final")

        wrong_model = exec_result()
        wrong_model["model"]["modelId"] = "other-model"
        collect_fails(wrong_model, "事件模型")
        wrong_requested = exec_result()
        wrong_requested["requestedModel"]["modelId"] = "other-model"
        collect_fails(wrong_requested, "事件模型")
        forged_output_model = exec_result()
        forged_output_model["output"]["modelId"] = "other-model"
        collect_fails(forged_output_model, "事件模型")
        collect_fails(exec_result(runId="exec_turn_other"), "runId 与 turnId")

        for overrides, needle in (
            ({"attempt_id": "attempt-other"}, "attempt_id"),
            ({"candidate": "0" * 40}, "候选提交"),
            ({"round": 99}, "轮次"),
            ({"run_id": "run-old-other"}, "旧运行事件"),
            ({"turn_id": "turn-other"}, "turn_id"),
        ):
            collect_fails(exec_result(**overrides), needle)

        set_output(exec_result())
        proc = self.run_dispatch(["collect", attempt_id], wt_unit, env=env)
        collected = json.loads(proc.stdout)
        self.assertEqual(collected["verdict"], "通过")
        self.assertEqual(collected["model"], model)
        self.assertEqual(collected["source"], "structured_output")
        state = self.read_state(state_path)
        self.assertNotIn(attempt_id, state["evidence_gaps"])
        stored = state["collected_events"][attempt_id]
        self.assertEqual(stored["source"], "structured_output")
        self.assertEqual(stored["model"], model)
        self.assertEqual(stored["run_id"], attempt["run_id"])
        self.assertEqual(stored["event"]["model"], model)
        self.assertEqual(stored["event"]["verdict"], "通过")
        self.assertNotIn("output", stored["event"])
        proc = self.run_dispatch(["finalize", attempt_id], wt_unit)
        result = json.loads(proc.stdout)
        self.assertEqual(result["verdict"], "通过")
        self.assertEqual(result["evidence"], ["结构化输出席位依据"])
        self.assertEqual(result["model"], model)
        print(
            "ASSERT exec.result output 外壳固定解包、模型与派工登记交叉核对、"
            "顶层伪造与身份不符被拒 -> ok"
        )

    def test_e2e_async_revalidation_single_formal_handback(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.write_governance_config(status="verified", mode="refuse")
        self.write_approval(
            "user-unit-request", "unit_request",
            self.unit_request_payload(wt_unit, "u1"),
        )
        proc = self.run_dispatch(["unit", "u1"], wt_unit)
        orch = json.loads(proc.stdout)["handle"]
        head = run(["git", "rev-parse", "HEAD"], wt_unit).stdout.strip()
        baseline = run(
            ["git", "merge-base", "refs/heads/u1", "refs/heads/main"], wt_unit
        ).stdout.strip()
        binding = self.approval_binding(wt_unit, "u1")
        seat = "Verifier-A (model-a)"
        self.write_approval("async-verify", "verify_attempt", {
            **binding,
            "object_kind": "unit",
            "object": "u1",
            "baseline": baseline,
            "candidate": head,
            "seats": [seat],
        })
        self.clear_logs()
        proc = self.run_dispatch(
            ["verify", "unit", "u1", "--session", orch], wt_unit,
        )
        verify_result = json.loads(proc.stdout)
        self.assertEqual(verify_result["attempts"][0]["席位"], seat)
        attempt = verify_result["attempts"][0]
        state = self.read_state(self.state_path(wt_unit))
        event = self.make_event(
            state, wt_unit, "u1", attempt["attempt_id"],
            evidence=["端到端复跑：python3 tools/test_orca_dispatch.py 通过"],
            blockers=[],
        )
        self.set_terminal_event(attempt["terminal_handle"], event)
        proc = self.run_dispatch(
            ["finalize", attempt["attempt_id"], "--session", orch], wt_unit,
        )
        finalize_result = json.loads(proc.stdout)
        self.assertEqual(finalize_result["candidate"], head)
        self.write_approval("async-handback", "formal_handback", {
            **binding,
            "object_kind": "unit",
            "object": "u1",
            "candidate": head,
            "round": 1,
        })
        proc = self.run_dispatch(
            ["backfill", "unit", "u1", "--session", orch], wt_unit,
        )
        handback = json.loads(proc.stdout)
        self.assertEqual(handback["candidate"], head)
        self.assertEqual(handback["conclusions"], {seat: "通过"})
        self.assertEqual(
            handback["evidence"],
            {seat: ["端到端复跑：python3 tools/test_orca_dispatch.py 通过"]},
        )
        self.assertEqual(len(handback["invocation_records"]), 1)
        record = handback["invocation_records"][0]
        self.assertEqual(record["attempt_id"], attempt["attempt_id"])
        self.assertEqual(record["run_id"], attempt["run_id"])
        self.assertEqual(record["turn_id"], event["turn_id"])
        self.assertEqual(handback["request_id"], "async-handback")
        calls = self.orca_calls()
        self.assertFalse(any(c[:2] == ["terminal", "read"] for c in calls))
        self.assertFalse(any(any("subscribe" in str(arg) for arg in c) for c in calls))
        self.assertFalse(self.sleep_log.exists())
        state = self.read_state(self.state_path(wt_unit))
        self.assertEqual(len(state["registry"]["handbacks"]), 1)
        unit_text = (wt_unit / "docs" / "units" / "u1.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("端到端复跑：python3 tools/test_orca_dispatch.py 通过", unit_text)
        print(
            "ASSERT User->Unit request->orchestrator->一次 formal_handback："
            "候选/结论/证据/调用记录齐备，等待期 terminal_read=0 sleep=0 subscribe=0 -> ok"
        )


    def test_print_harness_structured_real_terminal_collect_and_backfill(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        seat = "Verifier-A (model-a)"
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], wt_unit,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        attempt_id = attempt["attempt_id"]
        handle = attempt["terminal_handle"]
        state_path = self.state_path(wt_unit)
        model = orca_dispatch.schema.SEAT_MODEL[seat]
        wrapper = {
            "type": "result",
            "subtype": "success",
            "is_error": False,
            "result": "",
            "structured_output": {
                "verdict": "通过",
                "evidence": ["真实终端结构化输出依据"],
                "blockers": [],
            },
            "session_id": "cbc-internal-session",
            "uuid": "cbc-uuid",
        }
        terminal_output = "$ print-harness -p ...\n" + json.dumps(
            wrapper, ensure_ascii=False
        )
        self.update_terminal(
            handle,
            preview="只有 preview 文本，不应当作为最终输出",
            output=terminal_output,
            turns=_UNSET,
        )
        env = self.dispatch_env(FAKE_ORCA_REAL_TERMINAL_SHAPE="1")
        proc = self.run_dispatch(["collect", attempt_id], wt_unit, env=env)
        collected = json.loads(proc.stdout)
        self.assertEqual(collected["source"], "structured_output")
        self.assertEqual(collected["source_handle"], handle)
        self.assertEqual(collected["model"], model)
        self.assertEqual(collected["verdict"], "通过")
        state = self.read_state(state_path)
        stored = state["collected_events"][attempt_id]
        self.assertEqual(stored["event"]["model"], model)
        self.assertEqual(stored["event"]["turn_id"], stored["source_turn_id"])
        self.assertEqual(stored["event"]["candidate"], attempt["快照 HEAD"])
        self.assertNotIn(attempt_id, state["evidence_gaps"])
        self.assertTrue(any(
            call[:2] == ["terminal", "read"] for call in self.orca_calls()
        ))
        proc = self.run_dispatch(["finalize", attempt_id], wt_unit, env=env)
        result = json.loads(proc.stdout)
        self.assertEqual(result["verdict"], "通过")
        proc = self.run_dispatch(
            ["backfill", "task", "t1", "--decision", "合并（验证通过）"],
            wt_unit,
        )
        backfill = json.loads(proc.stdout)
        self.assertEqual(backfill["conclusions"], {seat: "通过"})
        self.assertEqual(
            backfill["evidence"], {seat: ["真实终端结构化输出依据"]}
        )
        text = (self.tmp / "wt-t1" / "docs" / "tasks" / "t1.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("真实终端结构化输出依据", text)
        print(
            "ASSERT 真实 Orca 终端形状（show 只有 metadata/preview，read 返回 tail）"
            "解析 PrintHarness -p JSON，collect/finalize/backfill 通过 -> ok"
        )

    def test_print_harness_collect_rejects_preview_missing_output_wrong_source_model_and_format(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        self.prepare_task(wt_unit, "t1")
        seat = "Verifier-A (model-a)"
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], wt_unit,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        attempt_id = attempt["attempt_id"]
        handle = attempt["terminal_handle"]
        state_path = self.state_path(wt_unit)
        env = self.dispatch_env(FAKE_ORCA_REAL_TERMINAL_SHAPE="1")

        self.update_terminal(
            handle,
            preview="只有 preview 文本，不能当最终输出",
            output=_UNSET,
            tail=[],
            turns=_UNSET,
        )
        proc = self.run_dispatch(
            ["collect", attempt_id], wt_unit, env=env, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("证据缺口", proc.stderr)
        self.assertIn("可用材料", proc.stderr)
        state = self.read_state(state_path)
        self.assertIn("最终事件 JSON", state["evidence_gaps"][attempt_id]["missing"])
        self.assertNotIn(attempt_id, state["collected_events"])
        print("ASSERT 只有 preview/无最终输出时拒绝并记录证据缺口 -> ok")

        self.update_terminal(handle, tail=_UNSET, read_error="read failed")
        proc = self.run_dispatch(
            ["collect", attempt_id], wt_unit, env=env, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("证据缺口", proc.stderr)
        state = self.read_state(state_path)
        self.assertIn("terminal_read_error", state["evidence_gaps"][attempt_id]["available"])
        print("ASSERT 缺失终端最终输出且读取失败时记录可用材料 -> ok")

        good_payload = {
            "verdict": "通过", "evidence": ["依据"], "blockers": [],
        }
        wrapper = {
            "type": "result", "subtype": "success", "is_error": False,
            "result": "", "structured_output": good_payload,
        }
        self.update_terminal(
            handle,
            read_error=_UNSET,
            read_handle="term-wrong-handle",
            output=json.dumps(wrapper, ensure_ascii=False),
        )
        proc = self.run_dispatch(
            ["collect", attempt_id], wt_unit, env=env, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("错误来源回填", proc.stderr)
        self.assertIn("handle", proc.stderr)
        print("ASSERT 收取输出回执 handle 不属于本尝试时拒绝 -> ok")

        self.update_terminal(handle, read_handle=_UNSET)
        wrong_wrapper = dict(wrapper)
        wrong_wrapper["model"] = "wrong-self-model"
        self.update_terminal(
            handle, output=json.dumps(wrong_wrapper, ensure_ascii=False)
        )
        proc = self.run_dispatch(
            ["collect", attempt_id], wt_unit, env=env, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("输出自报模型", proc.stderr)
        state = self.read_state(state_path)
        self.assertNotIn(attempt_id, state["collected_events"])
        print("ASSERT 输出 JSON 自报模型与派工登记不符被拒 -> ok")

        cases = [
            (
                {"candidate": "0" * 40},
                "候选提交",
            ),
            (
                {"attempt_id": "attempt-other"},
                "attempt_id",
            ),
            (
                {"run_id": "run-old-other"},
                "旧运行事件",
            ),
            (
                {"verdict": "maybe"},
                "结论格式非法",
            ),
        ]
        for overrides, needle in cases:
            payload = {**good_payload, **overrides}
            bad_wrapper = {**wrapper, "structured_output": payload}
            self.update_terminal(
                handle, output=json.dumps(bad_wrapper, ensure_ascii=False)
            )
            proc = self.run_dispatch(
                ["collect", attempt_id], wt_unit, env=env, check=False,
            )
            self.assertNotEqual(proc.returncode, 0, overrides)
            self.assertIn(needle, proc.stderr)
            state = self.read_state(state_path)
            self.assertNotIn(attempt_id, state["collected_events"])
        print(
            "ASSERT 结构化输出错误候选/来源/旧运行/结论格式均被拒且不登记终稿 -> ok"
        )

        self.update_terminal(handle, output=json.dumps(wrapper, ensure_ascii=False))
        proc = self.run_dispatch(["collect", attempt_id], wt_unit, env=env)
        collected = json.loads(proc.stdout)
        self.assertEqual(collected["verdict"], "通过")
        state = self.read_state(state_path)
        self.assertNotIn(attempt_id, state["evidence_gaps"])
        print("ASSERT 同终端恢复有效结构化最终输出后 collect 正常通过 -> ok")

    def test_print_harness_quota_and_startup_failure_are_seat_failures_and_replaced(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, "u1")
        seat = "Verifier-A (model-a)"
        quota_result = {
            "type": "result",
            "subtype": "error_during_execution",
            "is_error": True,
            "errors": ["quota exceeded for model-a"],
        }

        self.prepare_task(wt_unit, "t1")
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", seat], wt_unit,
        )
        attempt = json.loads(proc.stdout)["attempts"][0]
        attempt_id = attempt["attempt_id"]
        handle = attempt["terminal_handle"]
        state_path = self.state_path(wt_unit)
        self.update_terminal(
            handle,
            status="exited",
            exitCode=1,
            output=json.dumps(quota_result, ensure_ascii=False),
        )
        proc = self.run_dispatch(["reconcile"], wt_unit)
        rec = json.loads(proc.stdout)
        self.assertTrue(any(
            obs.get("类型") == "seat_failed" for obs in rec["observations"]
        ))
        state = self.read_state(state_path)
        stored = self.find_attempt_in_state(state, attempt_id)[2]
        self.assertEqual(stored["状态"], "席位不可用")
        self.assertEqual(stored["是否生效"], "否")
        self.assertIn("额度不足", stored["席位失败原因"])
        self.assertFalse(state["launch_reservations"][attempt["request_id"]]["占用"])
        self.assertNotIn(attempt_id, state.get("evidence_gaps", {}))
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--same-round",
                "--replace", seat,
                "--replace-reason", "额度耗尽",
            ],
            wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["derived_target_seat"], "Verifier-B (model-b)")
        self.assertEqual(result["effective_seats"], ["Verifier-B (model-b)"])
        state = self.read_state(state_path)
        self.assertNotIn(attempt_id, state.get("evidence_gaps", {}))
        print(
            "ASSERT PrintHarness -p 额度耗尽经 reconcile 记为席位失败（含原因）"
            "并进入下一席补位，不归证据缺口 -> ok"
        )

        self.prepare_task(wt_unit, "t2")
        proc = self.run_dispatch(
            ["verify", "task", "t2", "--seat", seat], wt_unit,
        )
        attempt2 = json.loads(proc.stdout)["attempts"][0]
        self.update_terminal(
            attempt2["terminal_handle"],
            status="running",
            output=json.dumps(quota_result, ensure_ascii=False),
        )
        proc = self.run_dispatch(
            ["collect", attempt2["attempt_id"]], wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("额度不足", proc.stderr)
        self.assertNotIn("证据缺口", proc.stderr)
        state = self.read_state(state_path)
        stored2 = self.find_attempt_in_state(state, attempt2["attempt_id"])[2]
        self.assertEqual(stored2["状态"], "席位不可用")
        self.assertIn("额度不足", stored2["席位失败原因"])
        self.assertNotIn(attempt2["attempt_id"], state.get("evidence_gaps", {}))
        print(
            "ASSERT collect 收到 PrintHarness -p 额度错误时记为席位失败而非证据缺口 -> ok"
        )

        self.prepare_task(wt_unit, "t3")
        proc = self.run_dispatch(
            ["verify", "task", "t3", "--seat", seat], wt_unit,
        )
        attempt3 = json.loads(proc.stdout)["attempts"][0]
        self.update_terminal(
            attempt3["terminal_handle"],
            status="exited",
            exitCode=127,
            output="print_harness: command not found\n",
        )
        proc = self.run_dispatch(["reconcile"], wt_unit)
        state = self.read_state(state_path)
        stored3 = self.find_attempt_in_state(state, attempt3["attempt_id"])[2]
        self.assertEqual(stored3["状态"], "席位不可用")
        self.assertIn("启动失败", stored3["席位失败原因"])
        self.assertNotIn(attempt3["attempt_id"], state.get("evidence_gaps", {}))
        proc = self.run_dispatch(
            [
                "verify", "task", "t3",
                "--same-round",
                "--replace", seat,
                "--replace-reason", "启动失败",
            ],
            wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["derived_target_seat"], "Verifier-B (model-b)")
        self.assertEqual(result["effective_seats"], ["Verifier-B (model-b)"])
        print(
            "ASSERT PrintHarness -p 启动失败经 reconcile 记为席位失败并进入补位，"
            "不归证据缺口 -> ok"
        )

        repo4 = self.make_repo()
        wt_unit4 = self.add_unit_worktree(repo4, "u4")
        self.prepare_task(wt_unit4, "t4", unit="u4")
        env = self.dispatch_env(FAKE_ORCA_FAIL_TERMINAL_SEAT="model-a")
        proc = self.run_dispatch(["verify", "task", "t4"], wt_unit4, env=env)
        result = json.loads(proc.stdout)
        self.assertEqual(result["attempts"][0]["席位"], "Verifier-B (model-b)")
        state = self.read_state(self.state_path(wt_unit4))
        attempts = state["verify"]["task:t4"]["attempts"]
        self.assertEqual(attempts[0]["状态"], "席位不可用")
        self.assertIn("terminal create unavailable", attempts[0]["席位失败原因"])
        self.assertEqual(state.get("evidence_gaps", {}), {})
        print(
            "ASSERT PrintHarness 启动终端失败记为席位失败并按顺位自动补位，"
            "不产生证据缺口 -> ok"
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
