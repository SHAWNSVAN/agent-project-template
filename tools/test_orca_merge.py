#!/usr/bin/env python3
"""orca_merge.py 的端到端测试：临时 git 仓库 + state/doc 夹具。"""
import copy
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

import orca_merge

TOOLS_DIR = Path(__file__).resolve().parent
MERGE = TOOLS_DIR / "orca_merge.py"

DEFAULT_SEAT = "CodeBuddy (hy4flash-free)"
SECOND_SEAT = "Pi (group/Verifier)"


def run(cmd, cwd, env=None, check=True):
    proc = subprocess.run(
        [str(c) for c in cmd],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        env=env if env is not None else os.environ.copy(),
    )
    if check and proc.returncode != 0:
        raise AssertionError(
            f"command failed rc={proc.returncode}: {cmd}\n"
            f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        )
    return proc


def git(cwd, *args, check=True):
    return run(["git", "-C", str(cwd), *args], cwd, check=check)


def rev_parse(cwd, ref="HEAD"):
    return git(cwd, "rev-parse", ref).stdout.strip()


def set_status(text, new_status):
    lines = text.splitlines()
    for idx, line in enumerate(lines):
        if line.startswith("状态："):
            lines[idx] = f"状态：{new_status}"
            return "\n".join(lines) + "\n"
    raise AssertionError("document has no top-level 状态 line")


def set_section_body(text, section_num, body_lines):
    lines = text.splitlines()
    heading = re.compile(r"^##\s+§(\d+)(?:\s.*)?$")
    start = None
    end = len(lines)
    for idx, line in enumerate(lines):
        m = heading.match(line)
        if m and int(m.group(1)) == section_num and start is None:
            start = idx
            continue
        if start is not None and heading.match(line):
            end = idx
            break
    if start is None:
        raise AssertionError(f"no §{section_num} heading")
    new_lines = lines[:start + 1] + [""] + list(body_lines)
    if end < len(lines):
        new_lines += [""] + lines[end:]
    return "\n".join(new_lines) + "\n"


def task_doc_text(task, unit, *, status="进行中", complexity="否",
                  can=("src/**",), cannot=("无",), auth_paths=None,
                  approval_scope=None, s5="- 状态：ready",
                  s3_extra=None):
    lines = [
        f"# {task}",
        "",
        f"所属 Unit：{unit}",
        "",
        f"状态：{status}",
        "",
        f"复杂机制：{complexity}",
        "",
        "## §1 目标",
        "",
        "目标。",
        "",
        "## §2 范围",
        "",
        "可以改：",
    ]
    lines += [f"- {g}" for g in can]
    lines += ["", "不能动："]
    lines += [f"- {g}" for g in cannot]
    lines += [
        "",
        "## §3 验收标准",
        "",
        "1. 测试。",
    ]
    if s3_extra:
        lines += ["", s3_extra]
    if auth_paths is not None:
        lines += ["", "治理授权路径："] + [f"- {g}" for g in auth_paths]
    if approval_scope is not None:
        lines += [
            "",
            f"治理批准：范围：{approval_scope}；批准：用户已批准；时间：2026-01-01",
        ]
    lines += [
        "",
        "## §4 背景",
        "",
        "背景。",
        "",
        "## §5 交回（执行者填写）",
        "",
        s5,
        "",
        "## §6 验证（编排者记录验证者的结论）",
        "",
    ]
    return "\n".join(lines) + "\n"


def unit_doc_text(unit, *, status="进行中", complexity="否",
                  can=("src/**",), cannot=("无",), s5="- 状态：ready"):
    lines = [
        f"# {unit}",
        "",
        f"状态：{status}",
        "",
        f"复杂机制：{complexity}",
        "",
        "## §1 目标",
        "",
        "目标。",
        "",
        "## §2 范围",
        "",
        "可以改：",
    ]
    lines += [f"- {g}" for g in can]
    lines += ["", "不能动："]
    lines += [f"- {g}" for g in cannot]
    lines += [
        "",
        "## §3 验收标准",
        "",
        "1. 测试。",
        "",
        "## §4 背景",
        "",
        "背景。",
        "",
        "## §5 交回（编排者填写）",
        "",
        s5,
        "",
        "## §6 Unit验证（编排者记录验证者的结论）",
        "",
    ]
    return "\n".join(lines) + "\n"


def task_s6_body(round_no, seats, verdicts, commit, decision="合并",
                 basis="逐条通过。", issues="无"):
    lines = [f"验证轮次：{round_no}", "验证记录："]
    for idx, (seat, verdict) in enumerate(zip(seats, verdicts)):
        if idx:
            lines.append("")
        lines += [
            f"- 验证者：{seat}",
            f"- 已验证提交：{commit}",
            f"- 结论：{verdict}",
        ]
    lines += [f"逐条依据：{basis}", f"另外发现的问题：{issues}", f"决定：{decision}"]
    return lines


def unit_s6_body(round_no, seats, verdicts, commit,
                 evidence="逐条满足。", issues="无"):
    lines = [f"验证轮次：{round_no}", "验证记录："]
    for idx, (seat, verdict) in enumerate(zip(seats, verdicts)):
        if idx:
            lines.append("")
        lines += [
            f"- 验证者：{seat}",
            f"- 已验证提交：{commit}",
            f"- 结论：{verdict}",
        ]
    lines += [f"验收结论与证据：{evidence}", f"另外发现的问题：{issues}"]
    return lines


def make_verify_entry(round_no, seats, verdicts, head, porcelain=""):
    attempts = []
    for idx, (seat, verdict) in enumerate(zip(seats, verdicts), 1):
        attempts.append({
            "轮次": round_no,
            "席位": seat,
            "尝试序号": 1,
            "terminal_handle": f"handle-{idx}",
            "快照 HEAD": head,
            "状态": "有效",
            "结论": verdict,
            "是否生效": "是",
        })
    snapshot = {"head": head, "porcelain": porcelain}
    return {
        "verify_round": round_no,
        "verify_snapshot": copy.deepcopy(snapshot),
        "attempts": copy.deepcopy(attempts),
        "rounds": {
            str(round_no): {
                "verify_snapshot": copy.deepcopy(snapshot),
                "attempts": copy.deepcopy(attempts),
            }
        },
    }


class MergeTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="orca-merge-test-"))
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo_seq = 0
        self.wt_seq = 0

    def commit_file(self, wt, rel, content, message):
        path = Path(wt) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        git(wt, "add", rel)
        git(wt, "commit", "-m", message)

    def commit_text(self, wt, rel, text, message):
        self.commit_file(wt, rel, text, message)

    def make_repo(self, extra_files=None):
        self.repo_seq += 1
        repo = self.tmp / f"repo{self.repo_seq}"
        repo.mkdir()
        run(["git", "init", "-b", "main"], repo)
        git(repo, "config", "user.email", "test@example.com")
        git(repo, "config", "user.name", "Test")
        files = {
            ".gitignore": "/.orca-dispatch/\n",
            "README.md": "test repo\n",
            "src/base.txt": "base\n",
            "src/allowed/base.txt": "allowed base\n",
            "src/other/base.txt": "other base\n",
            "AGENTS.md": "# agents\n\n规则。\n",
            "docs/HANDOFF.md": "# handoff\n\n初始。\n",
            "docs/roles/rule.md": "# role rule\n\n规则。\n",
        }
        if extra_files:
            files.update(extra_files)
        for rel, content in files.items():
            path = repo / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content, encoding="utf-8")
        git(repo, "add", ".")
        git(repo, "commit", "-m", "init")
        return repo

    def add_worktree(self, repo, name, base_branch, base_wt=None):
        self.wt_seq += 1
        wt = self.tmp / f"wt-{self.wt_seq}-{name}"
        source = base_wt if base_wt is not None else repo
        git(source, "worktree", "add", "-b", name, str(wt), base_branch)
        return wt

    def add_unit_worktree(self, repo, unit="u1", *, status="进行中",
                          complexity="否", can=("src/**",), cannot=("无",)):
        wt_unit = self.add_worktree(repo, unit, "main")
        self.commit_text(
            wt_unit,
            f"docs/units/{unit}.md",
            unit_doc_text(unit, status=status, complexity=complexity,
                          can=can, cannot=cannot),
            f"add {unit} doc",
        )
        return wt_unit

    def porcelain_text(self, wt):
        out = git(wt, "status", "--porcelain=v1", "--untracked-files=all").stdout
        return "\n".join(line for line in out.splitlines() if line)

    def state_path(self, wt_unit):
        return Path(wt_unit) / ".orca-dispatch" / "state.json"

    def write_state(self, wt_unit, verify):
        path = self.state_path(wt_unit)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({"tasks": {}, "units": {}, "verify": verify},
                       ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        return path

    def read_state(self, wt_unit):
        return json.loads(self.state_path(wt_unit).read_text(encoding="utf-8"))

    def run_merge(self, args, cwd, env=None, check=True):
        return run([sys.executable, MERGE, *args], cwd, env=env, check=check)

    # ---- 任务夹具 -------------------------------------------------------

    def setup_task(self, task="t1", unit="u1", *, complexity="否",
                   can=("src/**",), cannot=("无",), auth_paths=None,
                   approval_scope=None, code_changes=None,
                   task_s5="- 状态：ready", s3_extra=None):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, unit)
        doc_rel = f"docs/tasks/{task}.md"
        self.commit_text(
            wt_unit, doc_rel,
            task_doc_text(task, unit, status="进行中", complexity=complexity,
                          can=can, cannot=cannot, auth_paths=auth_paths,
                          approval_scope=approval_scope, s5=task_s5,
                          s3_extra=s3_extra),
            f"add {task} doc",
        )
        base = rev_parse(wt_unit, unit)
        wt_task = self.add_worktree(repo, task, unit, base_wt=wt_unit)
        for rel, content in (code_changes or {}).items():
            self.commit_text(wt_task, rel, content, f"change {rel}")
        task_path = wt_task / doc_rel
        self.commit_text(
            wt_task, doc_rel,
            set_status(task_path.read_text(encoding="utf-8"), "待验证"),
            "status 待验证",
        )
        candidate = rev_parse(wt_task)
        return {
            "repo": repo,
            "unit": unit,
            "task": task,
            "wt_unit": wt_unit,
            "wt_task": wt_task,
            "doc_rel": doc_rel,
            "candidate": candidate,
            "base": base,
            "porcelain": self.porcelain_text(wt_task),
        }

    def finalize_task(self, env, *, seats=None, verdicts=None, round_no=1,
                      decision="合并", write_state=True, commit_s6=True):
        seats = list(seats or [DEFAULT_SEAT])
        verdicts = list(verdicts or ["通过"])
        if write_state:
            self.write_state(env["wt_unit"], {
                f"task:{env['task']}": make_verify_entry(
                    round_no, seats, verdicts, env["candidate"],
                    env["porcelain"],
                )
            })
        if commit_s6:
            path = env["wt_task"] / env["doc_rel"]
            body = task_s6_body(
                round_no, seats, verdicts, env["candidate"], decision=decision
            )
            self.commit_text(
                env["wt_task"], env["doc_rel"],
                set_section_body(path.read_text(encoding="utf-8"), 6, body),
                "backfill §6",
            )
        env["merge_head"] = rev_parse(env["wt_task"])
        env["seats"] = seats
        env["verdicts"] = verdicts
        return env

    # ---- Unit 夹具 ------------------------------------------------------

    def setup_unit_candidate(self, unit="u1", *, complexity="否"):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(repo, unit, can=("src/**", "AGENTS.md", "docs/roles/**"))
        base = rev_parse(repo, "main")
        self.commit_text(
            wt_unit, "src/allowed/unit-change.txt", "unit change\n",
            "unit feature change",
        )
        # Unit 候选允许的隐含路径：Unit 文档、归属本 Unit 的任务文件、HANDOFF。
        self.commit_text(
            wt_unit, f"docs/tasks/{unit}-task.md",
            task_doc_text(f"{unit}-task", unit, status="已合并",
                          s5="- 状态：ready"),
            "add merged task doc",
        )
        self.commit_text(
            wt_unit, "docs/HANDOFF.md", "# handoff\n\n更新。\n", "update handoff"
        )
        candidate = rev_parse(wt_unit)
        porcelain = self.porcelain_text(wt_unit)
        return {
            "repo": repo,
            "unit": unit,
            "wt_unit": wt_unit,
            "candidate": candidate,
            "base": base,
            "porcelain": porcelain,
        }

    def finalize_unit(self, env, *, seats=None, verdicts=None, round_no=1,
                      decision_status="待合并", commit_doc=True):
        seats = list(seats or [DEFAULT_SEAT])
        verdicts = list(verdicts or ["通过"])
        self.write_state(env["wt_unit"], {
            f"unit:{env['unit']}": make_verify_entry(
                round_no, seats, verdicts, env["candidate"], env["porcelain"]
            )
        })
        if commit_doc:
            path = env["wt_unit"] / f"docs/units/{env['unit']}.md"
            text = path.read_text(encoding="utf-8")
            text = set_section_body(
                text, 5, ["- 任务与验证结论：t1", "- 状态：ready"]
            )
            text = set_section_body(
                text, 6,
                unit_s6_body(round_no, seats, verdicts, env["candidate"]),
            )
            text = set_status(text, decision_status)
            self.commit_text(
                env["wt_unit"], f"docs/units/{env['unit']}.md", text,
                "backfill unit §5/§6 + status",
            )
        env["merge_head"] = rev_parse(env["wt_unit"])
        env["seats"] = seats
        env["verdicts"] = verdicts
        return env

    def create_merged_task(self, unit_wt, repo, task, unit, *,
                           changes=None, auth_paths=None,
                           approval_scope=None, decision="合并",
                           can=("AGENTS.md", "docs/roles/**", "src/**"),
                           complexity="否"):
        doc_rel = f"docs/tasks/{task}.md"
        self.commit_text(
            unit_wt, doc_rel,
            task_doc_text(task, unit, status="进行中", complexity=complexity,
                          can=can, cannot=("无",), auth_paths=auth_paths,
                          approval_scope=approval_scope),
            f"add {task} doc",
        )
        base = rev_parse(unit_wt, unit)
        wt_task = self.add_worktree(repo, task, unit, base_wt=unit_wt)
        for rel, content in (changes or {}).items():
            self.commit_text(wt_task, rel, content, f"{task} change {rel}")
        path = wt_task / doc_rel
        self.commit_text(
            wt_task, doc_rel,
            set_status(path.read_text(encoding="utf-8"), "待验证"),
            f"{task} status 待验证",
        )
        candidate = rev_parse(wt_task)
        body = task_s6_body(1, [DEFAULT_SEAT], ["通过"], candidate,
                            decision=decision)
        self.commit_text(
            wt_task, doc_rel,
            set_section_body(path.read_text(encoding="utf-8"), 6, body),
            f"{task} backfill §6",
        )
        git(unit_wt, "merge", "--ff-only", task)
        # 编排者在 Unit 工作区把任务状态改为 已合并
        path_unit = unit_wt / doc_rel
        self.commit_text(
            unit_wt, doc_rel,
            set_status(path_unit.read_text(encoding="utf-8"), "已合并"),
            f"{task} status 已合并",
        )
        return {
            "task": task,
            "base": base,
            "candidate": candidate,
            "task_head": rev_parse(wt_task),
            "wt_task": wt_task,
            "doc_rel": doc_rel,
        }


class TestTaskMergeSuccessAndSnapshot(MergeTestBase):
    def test_task_ff_merge_success_and_implicit_doc_lines(self):
        env = self.setup_task(
            code_changes={
                "src/allowed/feature.txt": "feature\n",
                "src/base.txt": "base changed\n",
            },
            task_s5="- 状态：ready\n- 改了什么：实现功能",
        )
        self.finalize_task(env)
        proc = self.run_merge(["task", "t1"], env["wt_task"])
        result = json.loads(proc.stdout)
        self.assertTrue(result["merged"])
        self.assertEqual(result["candidate"], env["candidate"])
        self.assertEqual(result["new_head"], env["merge_head"])
        self.assertEqual(result["governance_hits"], [])
        self.assertEqual(rev_parse(env["wt_unit"], "u1"), env["merge_head"])
        # 任务分支 HEAD 被 ff 进 Unit 分支，脚本不改写文档
        self.assertEqual(
            (env["wt_unit"] / "src/allowed/feature.txt").read_text(encoding="utf-8"),
            "feature\n",
        )
        unit_doc = (env["wt_unit"] / "docs/tasks/t1.md").read_text(encoding="utf-8")
        self.assertIn("状态：待验证", unit_doc)
        self.assertIn("决定：合并", unit_doc)

    def test_task_non_ff_rejected_without_mutation(self):
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env)
        self.commit_text(env["wt_unit"], "README.md", "unit advanced\n", "unit advance")
        unit_before = rev_parse(env["wt_unit"], "u1")
        task_before = rev_parse(env["wt_task"])
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("非 fast-forward", proc.stderr)
        self.assertIn("rebase", proc.stderr)
        self.assertEqual(rev_parse(env["wt_unit"], "u1"), unit_before)
        self.assertEqual(rev_parse(env["wt_task"]), task_before)

    def test_task_snapshot_porcelain_mismatch_rejected(self):
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env)
        (env["wt_task"] / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        unit_before = rev_parse(env["wt_unit"], "u1")
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("porcelain", proc.stderr)
        self.assertIn("dirty.txt", proc.stderr)
        self.assertEqual(rev_parse(env["wt_unit"], "u1"), unit_before)

    def test_task_snapshot_head_changed_and_verified_commit_mismatch(self):
        # 候选 SHA（快照 HEAD）不是合并时 HEAD 的祖先
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env)
        self.commit_text(env["repo"], "README.md", "main side\n", "main side commit")
        other = rev_parse(env["repo"], "main")
        state = self.read_state(env["wt_unit"])
        entry = state["verify"]["task:t1"]
        entry["rounds"]["1"]["verify_snapshot"]["head"] = other
        entry["verify_snapshot"]["head"] = other
        for container in (entry["rounds"]["1"]["attempts"], entry["attempts"]):
            container[0]["快照 HEAD"] = other
        self.state_path(env["wt_unit"]).write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )
        doc_path = env["wt_task"] / env["doc_rel"]
        text = doc_path.read_text(encoding="utf-8").replace(
            env["candidate"], other
        )
        self.commit_text(env["wt_task"], env["doc_rel"], text, "point s6 to other")
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("候选 SHA", proc.stderr)
        self.assertIn("不是合并时 HEAD", proc.stderr)

        # 快照 HEAD 正确，但 §6 已验证提交 != state 快照 HEAD
        env2 = self.setup_task(task="t2", code_changes={
            "src/allowed/f2.txt": "f2\n"})
        self.finalize_task(env2)
        doc_path = env2["wt_task"] / env2["doc_rel"]
        text = doc_path.read_text(encoding="utf-8")
        wrong = env2["base"]
        text = text.replace(env2["candidate"], wrong)
        self.commit_text(env2["wt_task"], env2["doc_rel"], text, "bad verified commit")
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("已验证提交", proc.stderr)
        self.assertIn("快照 HEAD", proc.stderr)

    def test_task_state_missing_or_unreadable_rejected(self):
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env)
        path = self.state_path(env["wt_unit"])
        path.unlink()
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("state 缺失", proc.stderr)

        path.write_text("{not json", encoding="utf-8")
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("state 不可读", proc.stderr)

    def test_task_post_verify_pure_doc_commit_legal_and_out_of_line_rejected(self):
        # 合法：§6 回填已由 finalize_task 提交（test_task_ff_merge_success 覆盖）。
        # 越界行：验证后再改 §3 验收标准。
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env)
        doc_path = env["wt_task"] / env["doc_rel"]
        text = doc_path.read_text(encoding="utf-8").replace(
            "1. 测试。", "1. 改了验收标准。"
        )
        self.commit_text(env["wt_task"], env["doc_rel"], text, "post verify §3")
        unit_before = rev_parse(env["wt_unit"], "u1")
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("验证后纯文档提交", proc.stderr)
        self.assertIn("越界", proc.stderr)
        self.assertEqual(rev_parse(env["wt_unit"], "u1"), unit_before)

        # 非允许路径：验证后改代码
        env2 = self.setup_task(task="t2", code_changes={
            "src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env2)
        self.commit_text(env2["wt_task"], "src/allowed/late.txt", "late\n", "late code")
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("非允许路径", proc.stderr)
        self.assertIn("src/allowed/late.txt", proc.stderr)

    def test_task_scope_cannot_touch_priority_and_can_modify_miss(self):
        env = self.setup_task(
            can=("src/**",), cannot=("src/allowed/**",),
            code_changes={"src/allowed/feature.txt": "feature\n"},
        )
        self.finalize_task(env)
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("不能动 命中", proc.stderr)
        self.assertIn("src/allowed/feature.txt", proc.stderr)

        env2 = self.setup_task(
            task="t2", can=("src/allowed/**",), cannot=("无",),
            code_changes={"src/other/feature.txt": "feature\n"},
        )
        self.finalize_task(env2)
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("范围外路径", proc.stderr)
        self.assertIn("src/other/feature.txt", proc.stderr)
        self.assertIn("交编排者/用户处理", proc.stderr)

    def test_task_candidate_implicit_doc_line_violation_rejected(self):
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        # 在任务分支候选里改 §1 目标（不属于 §5/§6 或状态行）
        doc_path = env["wt_task"] / env["doc_rel"]
        text = doc_path.read_text(encoding="utf-8").replace("目标。", "目标改。")
        self.commit_text(env["wt_task"], env["doc_rel"], text, "illegal §1 change")
        env["candidate"] = rev_parse(env["wt_task"])
        self.finalize_task(env, write_state=True, commit_s6=True)
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("任务候选隐含允许行", proc.stderr)
        self.assertIn("docs/tasks/t1.md", proc.stderr)

    def test_task_scope_doc_missing_or_bad_rejected(self):
        env = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(env)
        (env["wt_task"] / env["doc_rel"]).unlink()
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("文档不存在", proc.stderr)


class TestSection6StateConsistency(MergeTestBase):
    def setUp(self):
        super().setUp()
        self.env = self.setup_task(
            code_changes={"src/allowed/feature.txt": "feature\n"},
        )
        self.finalize_task(self.env)

    def _rewrite_state(self, mutator):
        state = self.read_state(self.env["wt_unit"])
        mutator(state["verify"]["task:t1"])
        self.state_path(self.env["wt_unit"]).write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )

    def test_round_mismatch_rejected(self):
        def mutate(entry):
            entry["verify_round"] = 2
            entry["rounds"]["2"] = entry["rounds"]["1"]
        self._rewrite_state(mutate)
        proc = self.run_merge(["task", "t1"], self.env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("验证轮次 文档=1", proc.stderr)
        self.assertIn("verify_round=2", proc.stderr)

    def test_seat_set_and_count_mismatch_rejected(self):
        # 文档记录 1 席，state 生效席位数仍为 1，但席位不同
        env2 = self.setup_task(task="t2", code_changes={
            "src/allowed/f2.txt": "f2\n"})
        self.finalize_task(env2)
        state = self.read_state(env2["wt_unit"])
        entry = state["verify"]["task:t2"]
        for container in (entry["rounds"]["1"]["attempts"], entry["attempts"]):
            container[0]["席位"] = SECOND_SEAT
        self.state_path(env2["wt_unit"]).write_text(
            json.dumps(state, ensure_ascii=False), encoding="utf-8"
        )
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("席位集合", proc.stderr)
        self.assertIn(SECOND_SEAT, proc.stderr)

        # 复杂机制=是（需 2 席），文档有 2 条合法记录，但 state 当前轮生效席位只有 1 个
        env3 = self.setup_task(task="t3", complexity="是", code_changes={
            "src/allowed/f3.txt": "f3\n"})
        self.finalize_task(env3, seats=[DEFAULT_SEAT, SECOND_SEAT],
                           verdicts=["通过", "通过"], commit_s6=True)
        state3 = self.read_state(env3["wt_unit"])
        entry3 = state3["verify"]["task:t3"]
        for container in (entry3["rounds"]["1"]["attempts"], entry3["attempts"]):
            container[1]["是否生效"] = "否"
        self.state_path(env3["wt_unit"]).write_text(
            json.dumps(state3, ensure_ascii=False), encoding="utf-8"
        )
        proc = self.run_merge(["task", "t3"], env3["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("生效席位 1 个", proc.stderr)
        self.assertIn("需要 2 个", proc.stderr)

    def test_conclusion_mismatch_rejected(self):
        def mutate(entry):
            for container in (entry["rounds"]["1"]["attempts"], entry["attempts"]):
                container[0]["结论"] = "不通过"
        self._rewrite_state(mutate)
        proc = self.run_merge(["task", "t1"], self.env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("结论 文档=通过", proc.stderr)
        self.assertIn("state='不通过'", proc.stderr)

    def test_dual_verify_same_family_or_duplicate_seat_rejected(self):
        env2 = self.setup_task(task="t2", complexity="是", code_changes={
            "src/allowed/f2.txt": "f2\n"})
        self.finalize_task(env2, seats=[DEFAULT_SEAT, DEFAULT_SEAT],
                           verdicts=["通过", "通过"])
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(
            "duplicate" in proc.stderr or "重复" in proc.stderr,
            proc.stderr,
        )

    def test_decision_first_word_illegal_or_return_rejected(self):
        env2 = self.setup_task(task="t2", code_changes={
            "src/allowed/f2.txt": "f2\n"})
        self.finalize_task(env2)
        doc_path = env2["wt_task"] / env2["doc_rel"]
        text = doc_path.read_text(encoding="utf-8").replace("决定：合并", "决定：通过")
        self.commit_text(env2["wt_task"], env2["doc_rel"], text, "bad decision")
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertTrue(
            "决定 首词必须为 合并 或 退回" in proc.stderr
            or "决定 first word must be 合并 or 退回" in proc.stderr,
            proc.stderr,
        )

        env3 = self.setup_task(task="t3", code_changes={
            "src/allowed/f3.txt": "f3\n"})
        self.finalize_task(env3, decision="退回")
        proc = self.run_merge(["task", "t3"], env3["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("仅 合并 放行", proc.stderr)

    def test_dual_verify_valid_seats_pass(self):
        env2 = self.setup_task(task="t2", complexity="是", code_changes={
            "src/allowed/f2.txt": "f2\n"})
        self.finalize_task(env2, seats=[DEFAULT_SEAT, SECOND_SEAT],
                           verdicts=["通过", "通过"])
        proc = self.run_merge(["task", "t2"], env2["wt_task"])
        self.assertTrue(json.loads(proc.stdout)["merged"])

    def test_doc_status_not_pending_verification_rejected(self):
        env2 = self.setup_task(task="t2", code_changes={
            "src/allowed/f2.txt": "f2\n"})
        self.finalize_task(env2)
        doc_path = env2["wt_task"] / env2["doc_rel"]
        text = doc_path.read_text(encoding="utf-8").replace(
            "状态：待验证", "状态：进行中"
        )
        self.commit_text(env2["wt_task"], env2["doc_rel"], text, "wrong status")
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("状态校验失败", proc.stderr)
        self.assertIn("待验证", proc.stderr)


class TestGovernanceChecks(MergeTestBase):
    def test_task_governance_missing_auth_and_uncovered_rejected(self):
        # 无治理字段 + 命中 AGENTS.md
        env = self.setup_task(
            task="t1", can=("AGENTS.md",), code_changes={
                "AGENTS.md": "# agents\n\n改了治理。\n"},
        )
        self.finalize_task(env)
        proc = self.run_merge(["task", "t1"], env["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("治理拦截", proc.stderr)
        self.assertIn("AGENTS.md", proc.stderr)
        self.assertIn("治理授权路径", proc.stderr)
        self.assertIn("治理批准", proc.stderr)

        # 有授权字段但未覆盖命中路径
        env2 = self.setup_task(
            task="t2", can=("AGENTS.md",),
            auth_paths=("docs/roles/**",),
            approval_scope="AGENTS.md",
            code_changes={"AGENTS.md": "# agents\n\n改了治理。\n"},
        )
        self.finalize_task(env2)
        proc = self.run_merge(["task", "t2"], env2["wt_task"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("未被 治理授权路径 覆盖", proc.stderr)
        self.assertIn("AGENTS.md", proc.stderr)

        # 授权路径与批准范围都覆盖时放行
        env3 = self.setup_task(
            task="t3", can=("AGENTS.md",),
            auth_paths=("AGENTS.md",),
            approval_scope="AGENTS.md",
            code_changes={"AGENTS.md": "# agents\n\n改了治理。\n"},
        )
        self.finalize_task(env3)
        proc = self.run_merge(["task", "t3"], env3["wt_task"])
        result = json.loads(proc.stdout)
        self.assertTrue(result["merged"])
        self.assertEqual(result["governance_hits"], ["AGENTS.md"])

    def test_unit_governance_merged_task_union_coverage_and_all_touching(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(
            repo, "u1",
            can=("AGENTS.md", "docs/roles/**", "src/**"),
        )
        base = rev_parse(repo, "main")
        t1 = self.create_merged_task(
            wt_unit, repo, "t1", "u1",
            changes={
                "AGENTS.md": "# agents\n\nt1 改治理\n",
                "docs/roles/rule.md": "# role rule\n\nt1 改角色规则\n",
            },
            auth_paths=("AGENTS.md", "docs/roles/**"),
            approval_scope="AGENTS.md、docs/roles/**",
        )
        t2 = self.create_merged_task(
            wt_unit, repo, "t2", "u1",
            changes={"AGENTS.md": "# agents\n\nt1 改治理\nt2 再改\n"},
            auth_paths=("AGENTS.md",),
            approval_scope="AGENTS.md",
        )
        candidate = rev_parse(wt_unit)
        env = {
            "repo": repo,
            "unit": "u1",
            "wt_unit": wt_unit,
            "candidate": candidate,
            "base": base,
            "porcelain": self.porcelain_text(wt_unit),
        }
        self.finalize_unit(env)
        proc = self.run_merge(["unit", "u1"], wt_unit)
        result = json.loads(proc.stdout)
        self.assertTrue(result["merged"])
        self.assertEqual(result["new_head"], env["merge_head"])
        self.assertEqual(result["governance_hits"], ["AGENTS.md", "docs/roles/rule.md"])
        self.assertEqual(rev_parse(repo, "main"), env["merge_head"])

        # 变体：t2 也改了 AGENTS.md 但未授权覆盖 -> 拦截，不能只靠 t1 的并集放行
        repo2 = self.make_repo()
        wt2 = self.add_unit_worktree(
            repo2, "u2", can=("AGENTS.md", "docs/roles/**", "src/**")
        )
        t1b = self.create_merged_task(
            wt2, repo2, "t1b", "u2",
            changes={"AGENTS.md": "# agents\n\nt1 改治理\n"},
            auth_paths=("AGENTS.md",),
            approval_scope="AGENTS.md",
        )
        t2b = self.create_merged_task(
            wt2, repo2, "t2b", "u2",
            changes={"AGENTS.md": "# agents\n\nt1 改治理\nt2 再改\n"},
            auth_paths=("src/**",),
            approval_scope="src/**",
        )
        cand2 = rev_parse(wt2)
        env2 = {
            "repo": repo2, "unit": "u2", "wt_unit": wt2,
            "candidate": cand2, "base": rev_parse(repo2, "main"),
            "porcelain": self.porcelain_text(wt2),
        }
        self.finalize_unit(env2)
        proc = self.run_merge(["unit", "u2"], wt2, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("治理拦截", proc.stderr)
        self.assertIn("t2b", proc.stderr)
        self.assertIn("AGENTS.md", proc.stderr)

    def test_unit_governance_hit_without_merged_task_diff_rejected(self):
        repo = self.make_repo()
        wt_unit = self.add_unit_worktree(
            repo, "u1", can=("AGENTS.md", "src/**")
        )
        # Unit 分支上直接改治理文件，不属于任何已合并任务候选 diff
        self.commit_text(wt_unit, "AGENTS.md", "# agents\n\n直接改\n", "direct gov edit")
        candidate = rev_parse(wt_unit)
        env = {
            "repo": repo, "unit": "u1", "wt_unit": wt_unit,
            "candidate": candidate, "base": rev_parse(repo, "main"),
            "porcelain": self.porcelain_text(wt_unit),
        }
        self.finalize_unit(env)
        proc = self.run_merge(["unit", "u1"], wt_unit, check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("治理拦截", proc.stderr)
        self.assertIn("AGENTS.md", proc.stderr)
        self.assertIn("没有任何", proc.stderr)


class TestUnitMerge(MergeTestBase):
    def test_unit_ff_merge_success_and_post_verify_status_transition(self):
        env = self.setup_unit_candidate("u1")
        self.finalize_unit(env)
        proc = self.run_merge(["unit", "u1"], env["wt_unit"])
        result = json.loads(proc.stdout)
        self.assertTrue(result["merged"])
        self.assertEqual(result["new_head"], env["merge_head"])
        self.assertEqual(rev_parse(env["repo"], "main"), env["merge_head"])
        self.assertTrue(
            (env["repo"] / "src/allowed/unit-change.txt").is_file()
        )
        unit_doc = (env["repo"] / "docs/units/u1.md").read_text(encoding="utf-8")
        self.assertIn("状态：待合并", unit_doc)
        self.assertEqual(result["governance_hits"], [])

    def test_unit_post_verify_out_of_line_rejected(self):
        env = self.setup_unit_candidate("u1")
        # 构造候选：改 Unit §2（不在 §5/§6 之外？§2 不允许验证后改）
        self.finalize_unit(env, commit_doc=False)
        path = env["wt_unit"] / "docs/units/u1.md"
        text = path.read_text(encoding="utf-8")
        text = set_section_body(
            text, 6, unit_s6_body(1, [DEFAULT_SEAT], ["通过"], env["candidate"])
        )
        text = set_status(text, "待合并")
        text = text.replace("- src/**", "- src/**\n- extra/**")
        self.commit_text(env["wt_unit"], "docs/units/u1.md", text, "post verify §2")
        main_before = rev_parse(env["repo"], "main")
        proc = self.run_merge(["unit", "u1"], env["wt_unit"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("验证后纯文档提交", proc.stderr)
        self.assertEqual(rev_parse(env["repo"], "main"), main_before)

    def test_unit_status_and_scope_and_non_ff_rejected(self):
        env = self.setup_unit_candidate("u1")
        self.finalize_unit(env, decision_status="进行中")
        proc = self.run_merge(["unit", "u1"], env["wt_unit"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("状态校验失败", proc.stderr)
        self.assertIn("待合并", proc.stderr)

        # 范围越界：候选改了非隐含的另一个 Unit 的任务文档
        env2 = self.setup_unit_candidate("u2")
        self.commit_text(
            env2["wt_unit"], "docs/tasks/other-unit-task.md",
            task_doc_text("other-unit-task", "other"),
            "other unit task doc",
        )
        env2["candidate"] = rev_parse(env2["wt_unit"])
        env2["porcelain"] = self.porcelain_text(env2["wt_unit"])
        self.finalize_unit(env2)
        proc = self.run_merge(["unit", "u2"], env2["wt_unit"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("范围外路径", proc.stderr)
        self.assertIn("docs/tasks/other-unit-task.md", proc.stderr)

        # 非 fast-forward：main 在 Unit 分支创建后前进
        env3 = self.setup_unit_candidate("u3")
        self.finalize_unit(env3)
        self.commit_text(env3["repo"], "README.md", "main advanced\n", "main advance")
        main_before = rev_parse(env3["repo"], "main")
        proc = self.run_merge(["unit", "u3"], env3["wt_unit"], check=False)
        self.assertNotEqual(proc.returncode, 0)
        self.assertIn("非 fast-forward", proc.stderr)
        self.assertIn("rebase", proc.stderr)
        self.assertEqual(rev_parse(env3["repo"], "main"), main_before)

    def test_merge_ff_only_called_only_after_all_checks_pass(self):
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        log = self.tmp / "git.log"
        wrapper = bin_dir / "git"
        wrapper.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys, json\n"
            "with open(os.environ['GIT_WRAPPER_LOG'], 'a', encoding='utf-8') as f:\n"
            "    f.write(json.dumps(sys.argv[1:], ensure_ascii=False) + '\\n')\n"
            f"os.execv({real_git!r}, [{real_git!r}] + sys.argv[1:])\n",
            encoding="utf-8",
        )
        wrapper.chmod(0o755)
        env = os.environ.copy()
        env["PATH"] = str(bin_dir) + os.pathsep + env.get("PATH", "")
        env["GIT_WRAPPER_LOG"] = str(log)

        # 失败路径：porcelain 不一致；不应出现 merge --ff-only 调用
        bad = self.setup_task(code_changes={"src/allowed/feature.txt": "feature\n"})
        self.finalize_task(bad)
        (bad["wt_task"] / "dirty.txt").write_text("dirty\n", encoding="utf-8")
        proc = self.run_merge(["task", "t1"], bad["wt_task"], env=env, check=False)
        self.assertNotEqual(proc.returncode, 0)
        calls = []
        if log.exists():
            calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        self.assertFalse(
            any("--ff-only" in call and "merge" in call for call in calls),
            f"failing merge must not call git merge --ff-only: {calls}",
        )
        log.unlink(missing_ok=True)

        # 通过路径：应有且仅有一次 merge --ff-only
        good = self.setup_task(task="t2", code_changes={
            "src/allowed/feature.txt": "feature\n"})
        self.finalize_task(good)
        proc = self.run_merge(["task", "t2"], good["wt_task"], env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]
        merge_calls = [c for c in calls if "merge" in c and "--ff-only" in c]
        self.assertEqual(len(merge_calls), 1, calls)
        self.assertIn("refs/heads/t2", merge_calls[0])


class TestGitProbeFailClosed(MergeTestBase):
    def test_missing_ref_and_path_are_not_found(self):
        repo = self.make_repo()
        head = rev_parse(repo)
        self.assertEqual(
            orca_merge.tree_lines(repo, head, "README.md"), ["test repo"]
        )
        self.assertIsNone(orca_merge.tree_lines(repo, head, "no/such/file.md"))
        self.assertIsNone(orca_merge.tree_lines(repo, "no-such-ref", "README.md"))
        self.assertEqual(
            orca_merge.list_tree_files(repo, head, "docs/tasks"), []
        )
        self.assertEqual(
            orca_merge.list_tree_files(repo, "no-such-ref", "docs/tasks"), []
        )
        self.assertIsNone(
            orca_merge.find_ff_merge_base(repo, "no-such-unit", head)
        )
        self.assertIsNone(
            orca_merge.find_doc_add_commit(
                repo, "no-such-unit", "docs/tasks/t1.md"
            )
        )

    def test_real_git_probe_error_raises_and_writes_stderr(self):
        not_repo = self.tmp / "not-a-repo"
        not_repo.mkdir()
        head = "0" * 40
        calls = [
            lambda: orca_merge.tree_lines(not_repo, head, "README.md"),
            lambda: orca_merge.list_tree_files(not_repo, head, "docs"),
            lambda: orca_merge.find_ff_merge_base(not_repo, "u1", head),
            lambda: orca_merge.find_doc_add_commit(
                not_repo, "u1", "docs/tasks/t1.md"
            ),
        ]
        for call in calls:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                with self.assertRaises(orca_merge.DispatchError):
                    call()
            self.assertIn("探针失败", stderr.getvalue())

    def test_git_command_failure_after_probe_is_not_swallowed(self):
        repo = self.make_repo()
        head = rev_parse(repo)
        git(repo, "branch", "u1", head)
        calls = [
            lambda: orca_merge.tree_lines(repo, head, "README.md"),
            lambda: orca_merge.list_tree_files(repo, head, "docs"),
            lambda: orca_merge.find_ff_merge_base(repo, "u1", head),
            lambda: orca_merge.find_doc_add_commit(
                repo, "u1", "docs/tasks/t1.md"
            ),
        ]
        with mock.patch(
            "orca_merge.dispatch.git",
            side_effect=orca_merge.DispatchError("git boom"),
        ):
            for call in calls:
                stderr = io.StringIO()
                with redirect_stderr(stderr):
                    with self.assertRaises(orca_merge.DispatchError):
                        call()
                self.assertIn("git boom", stderr.getvalue())


if __name__ == "__main__":
    unittest.main(verbosity=2)
