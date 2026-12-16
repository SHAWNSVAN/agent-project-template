#!/usr/bin/env python3
"""orca_dispatch.py 的端到端测试：临时 git 仓库 + PATH 注入 fake orca。"""
import io
import json
import os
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
CHECK_DOCS = TOOLS_DIR / "check_docs.py"

FAKE_ORCA = r'''#!/usr/bin/env python3
import json, os, subprocess, sys
from pathlib import Path

args = sys.argv[1:]
log = os.environ.get("FAKE_ORCA_LOG")
if log:
    with open(log, "a", encoding="utf-8") as f:
        f.write(json.dumps(args, ensure_ascii=False) + "\n")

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
    out_branch = "wrong-branch" if flag("FAKE_ORCA_BAD_LAUNCH_BRANCH") else branch
    out_head = ("0" * 40) if flag("FAKE_ORCA_BAD_LAUNCH_HEAD") else head
    override = os.environ.get("FAKE_ORCA_LAUNCH_HEAD_OVERRIDE")
    if override is not None:
        out_head = override
    payload = {"handle": next_handle("agent-handle")}
    if not flag("FAKE_ORCA_OMIT_LAUNCH_BRANCH") and out_branch:
        payload["branch"] = out_branch
    if not flag("FAKE_ORCA_OMIT_LAUNCH_HEAD") and out_head:
        payload["head"] = out_head
    print(json.dumps(payload, ensure_ascii=False))
elif args[:2] == ["terminal", "create"]:
    if flag("FAKE_ORCA_FAIL_TERMINAL"):
        die("terminal create fail")
    if flag("FAKE_ORCA_FAIL_TERMINAL_SECOND"):
        counter = Path(os.environ["FAKE_ORCA_TERMINAL_COUNTER"])
        n = 1
        if counter.exists():
            n = int(counter.read_text(encoding="utf-8").strip()) + 1
        counter.write_text(str(n), encoding="utf-8")
        if n == 2:
            die("terminal create fail on second seat")
    print(json.dumps({
        "handle": next_handle("verify-handle"),
        "status": "running",
    }, ensure_ascii=False))
elif args[:2] == ["terminal", "read"]:
    if flag("FAKE_ORCA_FAIL_READ"):
        die("read fail")
    print(json.dumps({
        "terminal": opt("--terminal"),
        "output": "结论：通过",
    }, ensure_ascii=False))
elif args[:2] == ["terminal", "send"]:
    if flag("FAKE_ORCA_FAIL_SEND"):
        die("send fail")
    print(json.dumps({"sent": True, "text": opt("--text")}, ensure_ascii=False))
elif args[:2] == ["agent", "list"]:
    print(json.dumps({"agents": []}, ensure_ascii=False))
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
        self.env = os.environ.copy()
        self.env["PATH"] = str(self.bin_dir) + os.pathsep + self.env.get("PATH", "")
        self.env["FAKE_ORCA_LOG"] = str(self.orca_log)
        self.env["FAKE_ORCA_COUNTER"] = str(self.counter)
        self.env["FAKE_ORCA_TERMINAL_COUNTER"] = str(self.terminal_counter)
        self.env["FAKE_SLEEP_LOG"] = str(self.sleep_log)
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
        proc = self.run_dispatch(["verify", "task", "t2", "--seat", "CodeBuddy (hy4flash-free)"], wt_t2, check=False)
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
            ["verify", "task", "t0", "--seat", "CodeBuddy (hy4flash-free)"],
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
            ["verify", "task", "t1", "--seat", "CodeBuddy (hy4flash-free)"],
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
        self.assertIn("hy4flash-free", command)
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
            ["verify", "task", "t1", "--seat", "CodeBuddy (hy4flash-free)"],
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
            ["verify", "task", "t1", "--seat", "Pi (group/Verifier)"],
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
                "--seat", "CodeBuddy (hy4flash-free)",
                "--replace", "Pi (group/Verifier)",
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
                "--seat", "CodeBuddy (hy4flash-free)",
                "--same-round",
                "--replace", "Pi (group/Verifier)",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["verify_round"], 2)
        self.assertFalse(result["round_incremented"])
        self.assertTrue(result["same_round"])
        self.assertEqual(result["effective_seats"], ["CodeBuddy (hy4flash-free)"])
        self.assertEqual(len(self.orca_calls()), 1)
        state = self.read_state(self.state)
        entry = state["verify"]["task:t1"]
        round2 = entry["rounds"]["2"]
        self.assertEqual(len(round2["attempts"]), 2)
        old = [a for a in round2["attempts"] if a["席位"] == "Pi (group/Verifier)"][0]
        new = [a for a in round2["attempts"] if a["席位"] == "CodeBuddy (hy4flash-free)"][0]
        self.assertEqual(old["状态"], "作废")
        self.assertEqual(old["是否生效"], "否")
        self.assertEqual(new["状态"], "运行中")
        self.assertEqual(new["是否生效"], "是")
        new_handle = new["terminal_handle"]

        # read 作废尝试的 handle：拒绝
        self.clear_logs()
        proc = self.run_dispatch(["read", round2_pi_handle], self.wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("非生效", proc.stderr)
        self.assertEqual(self.orca_calls(), [])

        # 同轮补位时 HEAD 变化：快照失效拒绝，不递增
        (self.wt_task / "extra.txt").write_text("x", encoding="utf-8")
        run(["git", "add", "extra.txt"], self.wt_task)
        run(["git", "commit", "-m", "advance"], self.wt_task)
        self.clear_logs()
        proc = self.run_dispatch(
            [
                "verify", "task", "t1",
                "--seat", "Pi (group/Verifier)",
                "--same-round",
                "--replace", "CodeBuddy (hy4flash-free)",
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

        # 降级组合：Pi (group/Executor) 与执行者 DS 同家族
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "Pi (group/Executor)"],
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
            ["verify", "task", "t2", "--seat", "CodeBuddy (hy4flash-free)"],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("需要 2 个验证席位", proc.stderr)
        proc = self.run_dispatch(
            [
                "verify", "task", "t2",
                "--seat", "CodeBuddy (hy4flash-free)",
                "--seat", "mcode (M3.1-flash)",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(len(self.orca_calls()), 2)
        self.assertEqual(result["effective_seats"], ["CodeBuddy (hy4flash-free)", "mcode (M3.1-flash)"])

        # Unit 集成验证：要求 进行中，快照在 Unit 工作区，基线 merge-base unit main
        current_unit_head = run(["git", "rev-parse", "HEAD"], self.wt_unit).stdout.strip()
        proc = self.run_dispatch(
            ["verify", "unit", "u1", "--seat", "CodeBuddy (hy4flash-free)"],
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
                "--seat", "CodeBuddy (hy4flash-free)",
                "--seat", "mcode (M3.1-flash)",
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
        self.assertEqual(len(entry["attempts"]), 1)
        first = entry["attempts"][0]
        self.assertEqual(first["席位"], "CodeBuddy (hy4flash-free)")
        self.assertEqual(first["terminal_handle"], "verify-handle-1")
        self.assertEqual(first["状态"], "运行中")
        self.assertEqual(first["是否生效"], "是")
        self.assertEqual(first["快照 HEAD"], t2_head)

        # 保留的首席尝试可在同轮补位第二席，轮次不递增
        proc = self.run_dispatch(
            [
                "verify", "task", "t2",
                "--seat", "mcode (M3.1-flash)",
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
            ["CodeBuddy (hy4flash-free)", "mcode (M3.1-flash)"],
        )
        state = self.read_state(self.state)
        entry = state["verify"]["task:t2"]
        self.assertEqual(entry["verify_round"], 1)
        self.assertEqual(len(entry["attempts"]), 2)
        self.assertEqual(
            [a["席位"] for a in entry["attempts"]],
            ["CodeBuddy (hy4flash-free)", "mcode (M3.1-flash)"],
        )

    def test_backfill_task_rejects_manual_and_passes_check_docs(self):
        proc = self.run_dispatch(
            ["verify", "task", "t1", "--seat", "CodeBuddy (hy4flash-free)"],
            self.wt_unit,
        )
        verify_result = json.loads(proc.stdout)
        snapshot = verify_result["snapshot_head"]
        doc_path = self.wt_task / "docs" / "tasks" / "t1.md"
        before_head = run(["git", "rev-parse", "HEAD"], self.wt_task).stdout.strip()
        original_doc = doc_path.read_text(encoding="utf-8")

        # 拒绝手填 SHA 与手填轮次
        for extra, needle in (
            (["--commit", "deadbeef"], "拒绝手填"),
            (["--sha", "deadbeef"], "拒绝手填"),
            (["--已验证提交", "deadbeef"], "拒绝手填"),
            (["--round", "2"], "拒绝手填"),
        ):
            args = [
                "backfill", "task", "t1",
                "--verdict", "CodeBuddy (hy4flash-free)=通过",
                "--decision", "合并（验证通过）",
                *extra,
            ]
            proc = self.run_dispatch(args, self.wt_unit, check=False)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(needle, proc.stderr)
        self.assertEqual(doc_path.read_text(encoding="utf-8"), original_doc)

        # state 中快照不是完整 40 位 SHA：拒绝
        state_data = self.read_state(self.state)
        good_head = state_data["verify"]["task:t1"]["verify_snapshot"]["head"]
        state_data["verify"]["task:t1"]["verify_snapshot"]["head"] = "abc123"
        state_data["verify"]["task:t1"]["rounds"]["1"]["verify_snapshot"]["head"] = "abc123"
        self.state.write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")
        proc = self.run_dispatch(
            [
                "backfill", "task", "t1",
                "--verdict", "CodeBuddy (hy4flash-free)=通过",
                "--decision", "合并",
            ],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("40 位 SHA", proc.stderr)
        state_data["verify"]["task:t1"]["verify_snapshot"]["head"] = good_head
        state_data["verify"]["task:t1"]["rounds"]["1"]["verify_snapshot"]["head"] = good_head
        self.state.write_text(json.dumps(state_data, ensure_ascii=False), encoding="utf-8")

        # 正常回填
        proc = self.run_dispatch(
            [
                "backfill", "task", "t1",
                "--verdict", "CodeBuddy (hy4flash-free)=通过",
                "--decision", "合并（验证通过）",
                "--basis", "逐条满足",
                "--issues", "无",
            ],
            self.wt_unit,
        )
        result = json.loads(proc.stdout)
        self.assertEqual(result["commit"], snapshot)
        self.assertEqual(result["round"], 1)
        self.assertFalse(result["created_commit"])
        text = doc_path.read_text(encoding="utf-8")
        self.assertIn("验证轮次：1", text)
        self.assertIn("- 验证者：CodeBuddy (hy4flash-free)", text)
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
            ["verify", "unit", "u1", "--seat", "CodeBuddy (hy4flash-free)"],
            self.wt_unit,
        )
        snapshot = json.loads(proc.stdout)["snapshot_head"]
        doc_path = self.wt_unit / "docs" / "units" / "u1.md"
        # Unit 不接受决定字段
        proc = self.run_dispatch(
            [
                "backfill", "unit", "u1",
                "--verdict", "CodeBuddy (hy4flash-free)=通过",
                "--decision", "合并",
            ],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("没有 决定", proc.stderr)
        # 结论不匹配生效席位
        proc = self.run_dispatch(
            [
                "backfill", "unit", "u1",
                "--verdict", "Pi (group/Verifier)=通过",
            ],
            self.wt_unit, check=False,
        )
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("不一致", proc.stderr)
        # 编排者可先把 Unit 状态写成 待合并（与 §5/§6 同一提交），再调用回填
        doc_path.write_text(
            doc_path.read_text(encoding="utf-8").replace("状态：进行中", "状态：待合并", 1),
            encoding="utf-8",
        )
        proc = self.run_dispatch(
            [
                "backfill", "unit", "u1",
                "--verdict", "CodeBuddy (hy4flash-free)=通过",
                "--evidence", "验收证据齐全",
                "--issues", "无",
            ],
            self.wt_unit,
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
