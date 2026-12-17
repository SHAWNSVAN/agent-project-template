#!/usr/bin/env python3
"""orca 工作流 dispatch 入口：P0 防事故、运行时 state、派工、收 handle 与 §6 回填。

所有主键、文档路径、分支名、工作区名、基线、prompt 指针均由脚本按主键派生，
不接受自由文本 prompt 或手填 SHA。state.json 读写统一走同目录 state.json.lock
的 fcntl.flock 排他锁与临时文件 os.replace 原子替换。

用法见 --help。退出码：0 成功；1 校验/运行失败；2 用法错误。
"""
import argparse
import copy
import fcntl
import hashlib
import hmac
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import check_docs
import workflow_schema as schema

EXECUTOR_FAMILY = "executor-family"
VALID_EXECUTOR_FAMILIES = tuple(sorted(set(schema.MODEL_FAMILY.values())))
VERDICT_SCHEMA = Path(__file__).resolve().with_name("_verifier-verdict.schema.json")
VERDICT_SCHEMA_INLINE = shlex.quote(json.dumps(
    json.loads(VERDICT_SCHEMA.read_text(encoding="utf-8")),
    ensure_ascii=False, separators=(",", ":"),
))
SEAT_COMMANDS = {
    "Verifier-A (model-a)": (
        "PrintHarness",
        "print-harness -p --permission-mode auto --model model-a "
        "--output-format json --json-schema {verdict_schema_inline} "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}；"
        "最终只输出一个 JSON 对象，不加 Markdown。"
        "结论写入 verdict，只能是「通过」或「不通过」。"
        "evidence 和 blockers 都是字符串数组，分别记录逐条验收依据与阻塞项。"
        '格式示例：{{"verdict":"通过","evidence":["验收项 1：命令、输出和路径"],"blockers":[]}}。'
        "按实际复核结果填写。'",
    ),
    "Verifier-C (model-c)": (
        "Pi Verifier",
        "pi --model model-c "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}。'",
    ),
    "Verifier-B (model-b)": (
        "ExecHarness",
        "exec-harness exec --effort high --model model-b "
        "--output-format json --output-schema {verdict_schema} "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}；"
        "最终只输出一个 JSON 对象，不加 Markdown。"
        "结论写入 verdict，只能是「通过」或「不通过」。"
        "evidence 和 blockers 都是字符串数组，分别记录逐条验收依据与阻塞项。"
        '格式示例：{{"verdict":"通过","evidence":["验收项 1：命令、输出和路径"],"blockers":[]}}。'
        "按实际复核结果填写。'",
    ),
    "Verifier-D (executor-model)": (
        "PrintHarness",
        "print-harness -p --permission-mode auto --model executor-model "
        "--output-format json --json-schema {verdict_schema_inline} "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}；"
        "最终只输出一个 JSON 对象，不加 Markdown。"
        "结论写入 verdict，只能是「通过」或「不通过」。"
        "evidence 和 blockers 都是字符串数组，分别记录逐条验收依据与阻塞项。"
        '格式示例：{{"verdict":"通过","evidence":["验收项 1：命令、输出和路径"],"blockers":[]}}。'
        "按实际复核结果填写。'",
    ),
    "Executor (executor-model)": (
        "Pi Verifier",
        "pi --model executor-model "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}。'",
    ),
}
if set(SEAT_COMMANDS) != set(schema.SEATS):
    raise RuntimeError("SEAT_COMMANDS 必须覆盖 schema.SEATS")

SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")
SECTION6 = re.compile(r"^##\s+§6(?:\s.*)?$")
SECTION_ANY = re.compile(r"^##\s+§\d+(?:\s.*)?$")
RECORD_FIELD = re.compile(r"^(?:- )?(?:验证轮次|验证记录)：")


class DispatchError(Exception):
    pass


def fail(message):
    raise DispatchError(message)


def warn(message):
    print(f"orca_dispatch: 警告：{message}", file=sys.stderr)


def git(cwd, *args):
    proc = subprocess.run(
        ["git", "-C", str(cwd), *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        raise DispatchError(f"git {' '.join(args)} 失败：{detail}")
    return proc.stdout


def git_root(cwd=None):
    cwd = Path(cwd or os.getcwd())
    try:
        out = git(cwd, "rev-parse", "--show-toplevel").strip()
    except DispatchError as exc:
        raise DispatchError(f"不在 git 仓库内：{exc}")
    return Path(out)


def current_branch(cwd):
    proc = subprocess.run(
        ["git", "-C", str(cwd), "rev-parse", "--abbrev-ref", "HEAD"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def is_detached(cwd):
    return current_branch(cwd) in (None, "", "HEAD")


def porcelain_lines(cwd, exclude_state_dir=False):
    out = git(cwd, "status", "--porcelain=v1", "--untracked-files=all")
    lines = []
    for line in out.splitlines():
        if not line:
            continue
        if exclude_state_dir:
            path = line[3:] if len(line) > 3 else line
            if path == ".orca-dispatch" or path.startswith(".orca-dispatch/"):
                continue
        lines.append(line)
    return lines


def ensure_clean_dispatch(cwd):
    branch = current_branch(cwd)
    if branch in (None, "", "HEAD"):
        fail("拒绝：detached HEAD，不能建工作区或派工。")
    if branch == "main":
        fail("拒绝：当前分支为 main，不能建工作区或派工。")
    dirty = porcelain_lines(cwd, exclude_state_dir=True)
    if dirty:
        listing = "\n".join(f"  {line}" for line in dirty)
        fail(f"拒绝：工作区有未提交改动或未跟踪文件（已排除 .orca-dispatch/）：\n{listing}")
    return branch


def verify_worktree_branch(cwd, expected_branch, label):
    branch = current_branch(cwd)
    if branch in (None, "", "HEAD"):
        fail(f"拒绝：{label} 处于 detached HEAD。")
    if branch == "main":
        fail(f"拒绝：{label} 在 main 分支。")
    if branch != expected_branch:
        fail(f"{label} 分支不符：当前 {branch}，应为 {expected_branch}。")
    return branch


def list_worktrees(cwd):
    out = git(cwd, "worktree", "list", "--porcelain")
    worktrees = []
    cur = {}
    for line in out.splitlines():
        if line.strip() == "":
            if cur:
                worktrees.append(cur)
                cur = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            cur["path"] = Path(value)
        elif key == "HEAD":
            cur["head"] = value.strip()
        elif key == "branch":
            ref = value.strip()
            prefix = "refs/heads/"
            cur["branch"] = ref[len(prefix):] if ref.startswith(prefix) else ref
    if cur:
        worktrees.append(cur)
    return worktrees


def find_worktree(cwd, branch):
    matches = [w for w in list_worktrees(cwd) if w.get("branch") == branch]
    if not matches:
        fail(f"找不到分支 {branch} 的 worktree。")
    if len(matches) > 1:
        paths = ", ".join(str(w["path"]) for w in matches)
        fail(f"分支 {branch} 匹配到多个 worktree：{paths}。")
    return matches[0]["path"]


def branch_head(cwd, branch):
    out = git(cwd, "rev-parse", "--verify", f"refs/heads/{branch}^{{commit}}").strip()
    if not SHA40.fullmatch(out):
        fail(f"分支 {branch} 的 HEAD 不是 40 位 SHA：{out}")
    return out


def worktree_head(root):
    out = git(root, "rev-parse", "--verify", "HEAD^{commit}").strip()
    if not SHA40.fullmatch(out):
        fail(f"worktree HEAD 不是 40 位 SHA：{out}")
    return out


def merge_base(cwd, left, right):
    out = git(cwd, "merge-base", left, right).strip()
    if not SHA40.fullmatch(out):
        fail(f"merge-base {left} {right} 不是 40 位 SHA：{out}")
    return out


def ensure_ancestor(cwd, ancestor, descendant):
    proc = subprocess.run(
        ["git", "-C", str(cwd), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        fail(f"基线 {ancestor} 不是候选 {descendant} 的祖先。")


def run_orca(args, *, parse_json=False, cwd=None):
    proc = subprocess.run(
        ["orca", *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        fail(f"orca {' '.join(args[:3])} 失败：{detail}")
    if not parse_json:
        return proc.stdout
    text = proc.stdout.strip()
    if not text:
        fail(f"orca {' '.join(args[:3])} 没有返回 JSON 回执。")
    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        fail(f"orca {' '.join(args[:3])} 返回的不是合法 JSON：{exc}: {text!r}")


def _flatten_objects(obj):
    if isinstance(obj, dict):
        yield obj
        for value in obj.values():
            yield from _flatten_objects(value)
    elif isinstance(obj, list):
        for item in obj:
            yield from _flatten_objects(item)


def receipt_field(receipt, aliases):
    alias_lower = {a.lower() for a in aliases}
    for mapping in _flatten_objects(receipt):
        for key, value in mapping.items():
            if str(key).lower() in alias_lower and value not in (None, ""):
                if isinstance(value, (dict, list)):
                    continue
                return str(value)
    return None


def receipt_handle(receipt):
    handle = receipt_field(
        receipt,
        ("handle", "terminal_handle", "terminalHandle", "session_handle",
         "agent_handle", "terminal"),
    )
    if not handle:
        fail(f"orca 回执缺少 handle：{receipt!r}")
    return handle


def normalize_branch(value):
    if value is None:
        return None
    text = str(value).strip()
    if text.startswith("refs/heads/"):
        text = text[len("refs/heads/"):]
    return text


def parse_worktree_receipt(
    receipt, expected_branch, expected_head, expected_base, expected_name=None
):
    if expected_name is None:
        expected_name = expected_branch
    branch = normalize_branch(receipt_field(
        receipt, ("branch", "branch_name", "branchName", "ref")
    ))
    head = receipt_field(receipt, ("head", "head_sha", "headSha", "commit", "sha"))
    base = receipt_field(receipt, (
        "base_branch", "baseBranch", "base_sha", "baseSha", "base", "base_commit",
        "baseRef", "base_ref",
    ))
    name = receipt_field(receipt, (
        "name", "worktree", "worktree_name", "worktreeName", "displayName",
        "display_name",
    ))
    if not branch:
        fail(f"orca worktree create 回执缺少分支：{receipt!r}")
    if branch != expected_branch:
        fail(f"orca 回执分支不符：回执 {branch}，派生应为 {expected_branch}。")
    if not head:
        fail(f"orca worktree create 回执缺少 HEAD：{receipt!r}")
    if head != expected_head:
        fail(f"orca 回执 HEAD 不符：回执 {head}，基线应为 {expected_head}。")
    if not base:
        fail(f"orca worktree create 回执缺少基线（base）：{receipt!r}")
    if base != expected_base:
        fail(f"orca 回执基线不符：回执 {base}，应为 {expected_base}。")
    if not name:
        fail(f"orca worktree create 回执缺少 worktree 名（name）：{receipt!r}")
    if name != expected_name:
        fail(f"orca 回执 worktree 名不符：回执 {name}，派生应为 {expected_name}。")
    return {
        "branch": branch,
        "head": head,
        "base": base,
        "path": receipt_field(receipt, ("path", "worktree_path", "worktreePath")),
        "name": name,
    }


def launch_run_id(receipt, handle):
    run_id = receipt_field(receipt, (
        "runId", "run_id", "sessionId", "session_id", "orcaSessionId",
        "orca_session_id", "turnId", "turn_id",
    ))
    return run_id or f"run:{handle}"


def parse_launch_receipt(receipt, expected_branch, expected_head, *, root):
    handle = receipt_handle(receipt)
    worktree_id = receipt_field(receipt, ("worktreeId",))
    if worktree_id:
        lookup = run_orca([
            "worktree", "show", "--worktree", f"id:{worktree_id}", "--json",
        ], parse_json=True, cwd=root)
        worktree = lookup.get("result", {}).get("worktree")
        if not isinstance(worktree, dict) or worktree.get("id") != worktree_id:
            fail(f"orca worktree show 回执与启动工作区 ID 不符：{worktree_id}")
    else:
        worktree = receipt
    branch = normalize_branch(receipt_field(
        worktree, ("branch", "branch_name", "branchName", "ref")
    ))
    if not branch:
        fail(f"orca agent launch 回执缺少分支：{receipt!r}")
    if branch != expected_branch:
        fail(f"orca agent launch 回执分支不符：回执 {branch}，应为 {expected_branch}。")
    head = receipt_field(worktree, ("head", "head_sha", "headSha", "commit", "sha"))
    if not head:
        fail(f"orca agent launch 回执缺少 HEAD：{receipt!r}")
    if head != expected_head:
        fail(f"orca agent launch 回执 HEAD 不符：回执 {head}，应为 {expected_head}。")
    return handle


# ---------------------------------------------------------------------------
# state.json：定位、加锁、原子读写

def default_state():
    return {
        "tasks": {},
        "units": {},
        "verify": {},
        "sessions": {},
        "registry": {},
        "consumed_approvals": {},
        "map_approval_usage": {},
        "pending_approval_requests": {},
        "launch_reservations": {},
        "collected_events": {},
        "evidence_gaps": {},
        "final_drafts": {},
        "accepted_results": {},
        "cancel_requests": {},
        "stop_receipts": {},
        "observations": [],
    }


@contextmanager
def state_lock(path):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.parent / "state.json.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield fd
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def load_state(path):
    path = Path(path)
    if not path.exists():
        return default_state()
    if path.is_dir():
        fail(f"state 路径是目录：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"无法读取 state {path}：{exc}")
    if not isinstance(data, dict):
        fail(f"state 顶层必须是 JSON object：{path}")
    data.setdefault("tasks", {})
    data.setdefault("units", {})
    data.setdefault("verify", {})
    data.setdefault("sessions", {})
    data.setdefault("registry", {})
    data.setdefault("consumed_approvals", {})
    data.setdefault("map_approval_usage", {})
    data.setdefault("pending_approval_requests", {})
    data.setdefault("launch_reservations", {})
    data.setdefault("collected_events", {})
    data.setdefault("evidence_gaps", {})
    data.setdefault("final_drafts", {})
    data.setdefault("accepted_results", {})
    data.setdefault("cancel_requests", {})
    data.setdefault("stop_receipts", {})
    data.setdefault("observations", [])
    return data


def save_state_atomic(path, state):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=2, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as cleanup_exc:
            print(
                f"orca_dispatch: 清理临时文件失败：{tmp_name}：{cleanup_exc}",
                file=sys.stderr,
            )
        raise


def update_state(path, mutator):
    with state_lock(path):
        state = load_state(path)
        result = mutator(state)
        save_state_atomic(path, state)
        return result


def resolve_state_path(explicit, *, unit_name=None, cwd=None):
    if explicit:
        path = Path(explicit).expanduser()
        if path.is_dir():
            fail(f"--state 指向目录：{path}")
        return path.resolve()
    env_value = os.environ.get("ORCA_STATE_FILE")
    if env_value:
        path = Path(env_value).expanduser()
        if path.is_dir():
            fail(f"ORCA_STATE_FILE 指向目录：{path}")
        return path.resolve()
    root = git_root(cwd)
    if unit_name:
        branch = current_branch(root)
        if branch == unit_name:
            return (root / schema.STATE_FILE).resolve()
        unit_root = find_worktree(root, unit_name)
        return (unit_root / schema.STATE_FILE).resolve()
    branch = current_branch(root)
    if branch in (None, "", "HEAD", "main"):
        fail("无法定位 state：当前没有 Unit 分支；请用 --state 或 ORCA_STATE_FILE。")
    unit_doc = root / "docs" / "units" / f"{branch}.md"
    if unit_doc.is_file():
        return (root / schema.STATE_FILE).resolve()
    task_doc = root / "docs" / "tasks" / f"{branch}.md"
    if task_doc.is_file():
        info = parse_doc_basic(root, "task", branch)
        unit_root = find_worktree(root, info["unit"])
        return (unit_root / schema.STATE_FILE).resolve()
    fail(f"无法定位 state：当前分支 {branch} 既不是 Unit 也不是任务文档对应分支。")


# ---------------------------------------------------------------------------
# 批准渠道、task map、角色与输入白名单

def canonical_json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_json(value):
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def repo_identity(root):
    out = git(root, "rev-parse", "--git-common-dir").strip()
    path = Path(out)
    if not path.is_absolute():
        path = Path(root) / path
    return str(path.resolve())


def _section_content(lines, number, label):
    _, spans = check_docs.split_sections(lines)
    entries = spans.get(number)
    if not entries:
        fail(f"{label}缺少 §{number}，无法计算语义摘要。")
    start, end = entries[0]
    return lines[start + 1:end]


def _parse_scope(lines, label):
    can_change = []
    must_not_change = []
    current = None
    for raw in lines:
        line = raw.strip()
        if not line:
            continue
        if line == "可以改：":
            current = can_change
            continue
        if line == "不能动：":
            current = must_not_change
            continue
        if current is None:
            continue
        if line.startswith("- "):
            item = line[2:].strip()
            if item != "无":
                current.append(item)
        else:
            fail(f"{label} §2 范围格式非法：{line!r}")
    return {"can_change": can_change, "must_not_change": must_not_change}


def doc_semantics(lines, label):
    target_lines = [
        line.strip()
        for line in _section_content(lines, 1, label)
        if line.strip()
    ]
    acceptance_lines = [
        line.strip()
        for line in _section_content(lines, 3, label)
        if line.strip()
    ]
    return {
        "target": "\n".join(target_lines),
        "scope": _parse_scope(_section_content(lines, 2, label), label),
        "acceptance": acceptance_lines,
    }


def unit_scope_digest(root, unit):
    doc = parse_doc_basic(root, "unit", unit)
    return sha256_json({
        "unit": unit,
        "semantics": doc_semantics(doc["lines"], f"Unit {unit} "),
    })


def _normalize_map_scope(scope, label):
    if not isinstance(scope, dict) or set(scope) != {"can_change", "must_not_change"}:
        fail(f"{label}的 scope 必须含 can_change/must_not_change。")
    normalized = {}
    for key in ("can_change", "must_not_change"):
        items = scope.get(key)
        if not isinstance(items, list) or any(
            not isinstance(item, str) or not item for item in items
        ):
            fail(f"{label}的 scope.{key} 必须是字符串数组。")
        if len(set(items)) != len(items):
            fail(f"{label}的 scope.{key} 重复。")
        for item in items:
            why = check_docs.glob_error(item)
            if why:
                fail(f"{label}的 scope.{key} 非法 glob {item!r}：{why}")
        normalized[key] = list(items)
    return normalized


def _normalize_map_seats(seats, label):
    if not isinstance(seats, list) or not seats:
        fail(f"{label}的 seats 必须是非空数组。")
    if any(not isinstance(seat, str) or seat not in schema.SEATS for seat in seats):
        fail(f"{label}的 seats 含未知席位：{seats!r}。")
    if len(set(seats)) != len(seats):
        fail(f"{label}的 seats 重复。")
    if len(seats) not in (1, 2):
        fail(f"{label}的 seats 必须是 1 或 2 席。")
    if len(seats) == 2:
        families = [schema.MODEL_FAMILY[seat] for seat in seats]
        if families[0] == families[1]:
            fail(f"{label}的 seats 双席模型家族必须不同：{seats!r}。")
    return list(seats)


def _normalize_map_entry(entry, label, *, with_depends=False):
    if not isinstance(entry, dict):
        fail(f"{label} 必须是 object。")
    normalized = {}
    if with_depends:
        depends_on = entry.get("depends_on")
        if not isinstance(depends_on, list) or any(
            not isinstance(dep, str) or not dep for dep in depends_on
        ):
            fail(f"{label} 的 depends_on 必须是字符串数组。")
        if len(set(depends_on)) != len(depends_on):
            fail(f"{label} 的 depends_on 重复。")
        normalized["depends_on"] = list(depends_on)
    target = entry.get("target")
    if not isinstance(target, str):
        fail(f"{label} 缺少字符串 target。")
    normalized["target"] = target
    normalized["scope"] = _normalize_map_scope(entry.get("scope"), label)
    acceptance = entry.get("acceptance")
    if not isinstance(acceptance, list) or any(
        not isinstance(item, str) for item in acceptance
    ):
        fail(f"{label} 的 acceptance 必须是字符串数组。")
    normalized["acceptance"] = list(acceptance)
    normalized["seats"] = _normalize_map_seats(entry.get("seats"), label)
    if "round" in entry:
        round_no = entry.get("round")
        if not isinstance(round_no, int) or isinstance(round_no, bool) or round_no < 1:
            fail(f"{label} 的 round 必须是正整数。")
        normalized["round"] = round_no
    return normalized


def load_task_map(root, unit):
    path = Path(root) / schema.TASK_MAP_FILE.format(unit=unit)
    if not path.is_file():
        fail(f"缺少 task map：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"无法读取 task map {path}：{exc}")
    if not isinstance(data, dict):
        fail(f"task map 顶层必须是 JSON object：{path}")
    if data.get("version") != 1:
        fail(f"task map version 必须为 1：{path}")
    if data.get("unit") != unit:
        fail(f"task map 的 unit 与当前 Unit 不符：{data.get('unit')!r} != {unit!r}")
    raw_tasks = data.get("tasks")
    if not isinstance(raw_tasks, dict) or not raw_tasks:
        fail(f"task map 的 tasks 必须是非空 object：{path}")
    tasks = {}
    for task_id, entry in raw_tasks.items():
        validate_primary_key(task_id)
        tasks[task_id] = _normalize_map_entry(
            entry, f"task map 任务 {task_id} ", with_depends=True
        )
    raw_integration = data.get("unit_integration")
    if (not isinstance(raw_integration, dict)
            or set(raw_integration) != {"verify", "handback"}):
        fail(f"task map 的 unit_integration 必须含 verify/handback：{path}")
    unit_integration = {
        key: _normalize_map_entry(
            raw_integration.get(key), f"task map unit_integration.{key} "
        )
        for key in ("verify", "handback")
    }
    normalized = {
        "version": 1,
        "unit": unit,
        "tasks": tasks,
        "unit_integration": unit_integration,
    }
    return {"path": path, "data": normalized, "digest": sha256_json(normalized)}


def task_map_for_dispatch(root, unit, required):
    path = Path(root) / schema.TASK_MAP_FILE.format(unit=unit)
    if not path.is_file():
        if required:
            fail(f"拒绝派工：缺少已批准的 task map：{path}")
        return None
    return load_task_map(root, unit)


def _glob_regex(pattern):
    pat = pattern + "/**" if pattern.endswith("/") else pattern
    out = []
    idx = 0
    while idx < len(pat):
        if pat.startswith("**/", idx):
            out.append("(?:.*/)?")
            idx += 3
        elif pat.startswith("**", idx):
            out.append(".*")
            idx += 2
        elif pat[idx] == "*":
            out.append("[^/]*")
            idx += 1
        elif pat[idx] == "?":
            out.append("[^/]")
            idx += 1
        else:
            out.append(re.escape(pat[idx]))
            idx += 1
    return re.compile("^" + "".join(out) + "$")


def _glob_has_wildcard(pattern):
    return any(ch in pattern for ch in "*?[")


def _glob_literal_prefix(pattern):
    for idx, ch in enumerate(pattern):
        if ch in "*?[":
            return pattern[:idx]
    return pattern


def _glob_matches(pattern, path):
    return bool(_glob_regex(pattern).match(path))


def _glob_covers(outer, inner):
    outer = outer + "/**" if outer.endswith("/") else outer
    inner = inner + "/**" if inner.endswith("/") else inner
    if outer == inner or outer in ("**", "**/*"):
        return True
    if outer.endswith("/**"):
        prefix = outer[:-3]
        return inner == prefix or inner.startswith(prefix + "/")
    if outer.endswith("**"):
        return inner.startswith(outer[:-2])
    if not _glob_has_wildcard(inner):
        return _glob_matches(outer, inner)
    return False


def _glob_overlaps(left, right):
    if left == right or _glob_covers(left, right) or _glob_covers(right, left):
        return True
    prefix_left = _glob_literal_prefix(left)
    prefix_right = _glob_literal_prefix(right)
    return bool(
        prefix_left and prefix_right
        and (prefix_left.startswith(prefix_right)
             or prefix_right.startswith(prefix_left))
    )


def map_entry_issues(actual, entry, label):
    issues = []
    if actual["target"] != entry["target"]:
        issues.append(f"{label}目标与 task map 不一致")
    if actual["acceptance"] != entry["acceptance"]:
        issues.append(f"{label}验收与 task map 不一致")
    for item in actual["scope"]["can_change"]:
        if not any(
            _glob_covers(allowed, item)
            for allowed in entry["scope"]["can_change"]
        ):
            issues.append(f"{label}写入路径 {item} 超出 task map 范围")
        for forbidden in entry["scope"]["must_not_change"]:
            if _glob_overlaps(item, forbidden):
                issues.append(
                    f"{label}写入路径 {item} 命中 task map 不能动路径 {forbidden}"
                )
    return issues


def validate_task_against_map(root, unit, task, task_lines, task_map):
    if task_map is None:
        warn(f"缺少 task map，跳过 {task} 的 map/依赖核对。")
        return []
    entry = task_map["data"]["tasks"].get(task)
    if entry is None:
        return [f"任务 {task} 不在 task map 中"]
    actual = doc_semantics(task_lines, f"任务 {task} ")
    issues = map_entry_issues(actual, entry, f"任务 {task} ")
    for dep in entry["depends_on"]:
        dep_doc = root / "docs" / "tasks" / f"{dep}.md"
        if not dep_doc.is_file():
            fail(f"拒绝派工：依赖未满足，任务 {task} 依赖的 {dep} 文档不存在。")
        dep_info = parse_doc_basic(root, "task", dep)
        if dep_info["status"] != "已合并":
            fail(
                f"拒绝派工：依赖未满足，任务 {task} 依赖的 {dep} 状态为 "
                f"{dep_info['status']}，应为 已合并。"
            )
    return issues


def map_entry_for_object(task_map, kind, name, *, handback=False):
    if task_map is None:
        return None
    if kind == "task":
        return task_map["data"]["tasks"].get(name)
    key = "handback" if handback else "verify"
    return task_map["data"]["unit_integration"].get(key)


def document_map_issues(task_lines, label, entry):
    if entry is None:
        return [f"{label}不在 task map 中"]
    actual = doc_semantics(task_lines, label)
    return map_entry_issues(actual, entry, label)


def verify_map_coverage(unit_map, kind, name, doc_issues, seats, round_no):
    entry = map_entry_for_object(unit_map, kind, name)
    if doc_issues or entry is None:
        reason = "；".join(doc_issues) if doc_issues else f"{name} 不在 task map 中"
        return False, reason
    if sorted(seats) != sorted(entry["seats"]):
        return False, (
            f"席位组合偏离 task map 计划：请求 {sorted(seats)}，"
            f"计划 {sorted(entry['seats'])}"
        )
    if round_no > schema.MAX_VERIFY_ROUNDS:
        return False, (
            f"验证轮次 {round_no} 超过上限 {schema.MAX_VERIFY_ROUNDS}，图批准不覆盖"
        )
    return True, None


def handback_map_coverage(unit_map, kind, name, doc_issues, round_no):
    entry = map_entry_for_object(unit_map, kind, name, handback=True)
    if doc_issues or entry is None:
        reason = "；".join(doc_issues) if doc_issues else f"{name} 不在 task map 中"
        return False, reason
    if round_no > schema.MAX_VERIFY_ROUNDS:
        return False, (
            f"验证轮次 {round_no} 超过上限 {schema.MAX_VERIFY_ROUNDS}，图批准不覆盖"
        )
    return True, None


def load_approval_channel():
    path = Path.home() / schema.APPROVAL_CONFIG
    if not path.is_file():
        return {
            "path": path,
            "configured": False,
            "status": "unverified",
            "mode": "warn",
            "effective_mode": "warn",
            "reason": "未配置部署批准签名渠道",
            "user": None,
            "trust_anchor": None,
            "approvals_dir": path.parent / "approvals",
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"无法读取部署批准渠道配置 {path}：{exc}")
    if not isinstance(data, dict):
        fail(f"部署批准渠道配置顶层必须是 JSON object：{path}")
    channel = data.get("channel")
    if not isinstance(channel, dict):
        channel = {}
    status = channel.get("status", "unverified")
    mode = channel.get("mode", "refuse")
    if mode not in ("warn", "refuse"):
        fail(f"部署批准渠道 mode 非法：{mode!r}")
    effective = mode if status == "verified" else "warn"
    approvals_dir = data.get("approvals_dir")
    if approvals_dir:
        approvals_path = Path(str(approvals_dir)).expanduser()
    else:
        approvals_path = path.parent / "approvals"
    return {
        "path": path,
        "configured": True,
        "status": status,
        "mode": mode,
        "effective_mode": effective,
        "reason": "" if status == "verified" else "签名渠道未验证",
        "user": data.get("user"),
        "trust_anchor": data.get("trust_anchor"),
        "approvals_dir": approvals_path,
    }


def approval_signature(trust_anchor, document):
    signed = {
        key: document.get(key)
        for key in ("id", "operation", "user", "payload")
    }
    message = canonical_json(signed).encode("utf-8")
    return hmac.new(
        str(trust_anchor).encode("utf-8"), message, hashlib.sha256
    ).hexdigest()


def load_approval_docs(channel):
    directory = Path(channel["approvals_dir"])
    if not directory.is_dir():
        return []
    docs = []
    for path in sorted(directory.glob("*.json")):
        try:
            document = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            warn(f"跳过无法解析的批准文件 {path}：{exc}")
            continue
        if not isinstance(document, dict):
            warn(f"跳过非 object 批准文件 {path}。")
            continue
        docs.append((path, document))
    return docs


def find_matching_approval(channel, state, operation, payload):
    anchor = channel.get("trust_anchor")
    user = channel.get("user")
    if not isinstance(anchor, str) or not anchor:
        return None, None, "部署配置缺少 trust_anchor"
    if not isinstance(user, str) or not user:
        return None, None, "部署配置缺少 user"
    consumed = state.get("consumed_approvals", {})
    invalid_reason = None
    replay_id = None
    for path, document in load_approval_docs(channel):
        if document.get("operation") != operation or document.get("payload") != payload:
            continue
        if document.get("user") != user:
            invalid_reason = invalid_reason or "批准用户身份不符"
            continue
        signature = document.get("signature")
        if not isinstance(signature, str) or not signature:
            invalid_reason = invalid_reason or "批准缺少签名"
            continue
        if not hmac.compare_digest(signature, approval_signature(anchor, document)):
            invalid_reason = invalid_reason or "批准签名无效"
            continue
        approval_id = document.get("id")
        if not isinstance(approval_id, str) or not approval_id:
            invalid_reason = invalid_reason or "批准缺少 id"
            continue
        if approval_id in consumed:
            replay_id = approval_id
            continue
        return path, document, None
    if replay_id is not None:
        return None, None, f"批准重放：{replay_id}"
    return None, None, invalid_reason


def map_approval_payload(root, unit, task_map):
    data = task_map["data"]
    return {
        "repo": repo_identity(root),
        "unit": unit,
        "unit_scope_digest": unit_scope_digest(root, unit),
        "task_map_version": data["version"],
        "task_map_digest": task_map["digest"],
        "tasks": copy.deepcopy(data["tasks"]),
        "unit_integration": copy.deepcopy(data["unit_integration"]),
        "limits": {
            "max_dispatches": schema.MAX_EXECUTOR_DISPATCHES,
            "max_verify_rounds": schema.MAX_VERIFY_ROUNDS,
        },
    }


def find_matching_map_approval(channel, state, map_payload):
    anchor = channel.get("trust_anchor")
    user = channel.get("user")
    if not isinstance(anchor, str) or not anchor:
        return None, None, "部署配置缺少 trust_anchor"
    if not isinstance(user, str) or not user:
        return None, None, "部署配置缺少 user"
    consumed = state.get("consumed_approvals", {})
    usage_table = state.get("map_approval_usage", {})
    binding = sha256_json(map_payload)
    invalid_reason = None
    stale_reason = None
    for path, document in load_approval_docs(channel):
        if document.get("operation") != schema.MAP_APPROVAL_OPERATION:
            continue
        same_payload = document.get("payload") == map_payload
        if document.get("user") != user:
            if same_payload:
                invalid_reason = invalid_reason or "批准用户身份不符"
            continue
        signature = document.get("signature")
        if not isinstance(signature, str) or not signature:
            if same_payload:
                invalid_reason = invalid_reason or "批准缺少签名"
            continue
        if not hmac.compare_digest(signature, approval_signature(anchor, document)):
            if same_payload:
                invalid_reason = invalid_reason or "批准签名无效"
            continue
        approval_id = document.get("id")
        if not isinstance(approval_id, str) or not approval_id:
            if same_payload:
                invalid_reason = invalid_reason or "批准缺少 id"
            continue
        if not same_payload:
            stale_reason = stale_reason or "图批准已失效：范围或 map 摘要变化"
            continue
        if approval_id in consumed:
            invalid_reason = invalid_reason or f"批准 ID 复用：{approval_id}"
            continue
        usage = usage_table.get(approval_id)
        if isinstance(usage, dict) and usage.get("binding") != binding:
            invalid_reason = invalid_reason or f"批准 ID 复用：{approval_id}"
            continue
        return path, document, None
    if invalid_reason:
        return None, None, invalid_reason
    if stale_reason:
        return None, None, stale_reason
    return None, None, None


def record_map_approval_use(state, document, path, map_payload, request, context):
    approval_id = document["id"]
    if approval_id in state.get("consumed_approvals", {}):
        fail(f"批准 ID 复用：{approval_id}")
    usage_table = state.setdefault("map_approval_usage", {})
    binding = sha256_json(map_payload)
    usage = usage_table.get(approval_id)
    if usage is None:
        usage = {
            "approval_id": approval_id,
            "operation": schema.MAP_APPROVAL_OPERATION,
            "binding": binding,
            "repo": map_payload["repo"],
            "unit": map_payload["unit"],
            "unit_scope_digest": map_payload["unit_scope_digest"],
            "task_map_version": map_payload["task_map_version"],
            "task_map_digest": map_payload["task_map_digest"],
            "limits": copy.deepcopy(map_payload["limits"]),
            "source": str(path),
            "total_count": 0,
            "operations": {},
            "uses": [],
        }
        usage_table[approval_id] = usage
    elif usage.get("binding") != binding:
        fail(f"批准 ID 复用：{approval_id}")
    operation = request["operation"]
    usage["total_count"] = usage.get("total_count", 0) + 1
    counts = usage.setdefault("operations", {})
    counts[operation] = counts.get(operation, 0) + 1
    usage.setdefault("uses", []).append({
        "operation": operation,
        "context": context,
        "count": usage["total_count"],
        "operation_count": counts[operation],
        "at": now_ts(),
        "payload": copy.deepcopy(request["payload"]),
    })
    return approval_id, counts[operation]


def approval_request_seed(state, approval_ids):
    consumed = state.get("consumed_approvals", {})
    for approval_id in approval_ids or []:
        if approval_id in consumed:
            return approval_id
    return None


def pending_request_id(operation, payload):
    return f"pending-{operation}-{sha256_json(payload)[:12]}"


def record_pending_approval(state, request, context, reason):
    operation = request["operation"]
    payload = request["payload"]
    pending = state.setdefault("pending_approval_requests", {})
    pending_id = pending_request_id(operation, payload)
    record = pending.get(pending_id)
    if not isinstance(record, dict):
        record = {
            "pending_id": pending_id,
            "operation": operation,
            "payload": copy.deepcopy(payload),
            "context": context,
            "status": "待批准",
            "created_at": now_ts(),
            "last_reason": reason,
            "related_attempt_id": request.get("related_attempt_id"),
        }
        pending[pending_id] = record
    else:
        record["context"] = context
        record["last_reason"] = reason
        record["last_seen"] = now_ts()
        if request.get("related_attempt_id"):
            record["related_attempt_id"] = request["related_attempt_id"]
    return record


def invalidate_pending_requests(state, *, reason, related_attempt_id=None, operations=None):
    changed = []
    for pending_id, record in state.get("pending_approval_requests", {}).items():
        if not isinstance(record, dict) or record.get("status") != "待批准":
            continue
        if operations and record.get("operation") not in operations:
            continue
        if (related_attempt_id is not None
                and record.get("related_attempt_id") != related_attempt_id):
            continue
        record["status"] = "已失效"
        record["invalidated_reason"] = reason
        record["invalidated_at"] = now_ts()
        changed.append(pending_id)
    return changed


def bind_consumed_approvals_to_request(state, approval_ids, request_id):
    consumed = state.setdefault("consumed_approvals", {})
    usage_table = state.get("map_approval_usage", {})
    for approval_id in approval_ids or []:
        if approval_id in consumed:
            consumed[approval_id]["request_id"] = request_id
        usage = usage_table.get(approval_id)
        if isinstance(usage, dict):
            uses = usage.get("uses", [])
            if uses and "request_id" not in uses[-1]:
                uses[-1]["request_id"] = request_id


def authorize_operations(state, channel, requests, context, *, persist_path=None,
                         map_payload=None):
    if channel["effective_mode"] == "refuse":
        selected = []
        pending_ids = []
        missing_details = []
        for request in requests:
            operation = request["operation"]
            payload = request["payload"]
            path, document, reason = find_matching_approval(
                channel, state, operation, payload
            )
            if document is not None:
                selected.append(("operation", request, path, document))
                continue
            if not reason and request.get("map_block_reason"):
                reason = request["map_block_reason"]
            if request.get("map_coverable") and map_payload is not None:
                map_path, map_doc, map_reason = find_matching_map_approval(
                    channel, state, map_payload
                )
                if map_doc is not None:
                    selected.append(("map", request, map_path, map_doc))
                    continue
                if map_reason:
                    reason = f"{reason}；{map_reason}" if reason else map_reason
            if not (reason or "").startswith("批准重放"):
                record = record_pending_approval(
                    state, request, context, reason or "缺少匹配批准"
                )
                pending_ids.append(record["pending_id"])
            detail = f"：{reason}" if reason else ""
            missing_details.append(f"{operation}{detail}")
        if missing_details:
            if persist_path is not None:
                save_state_atomic(persist_path, state)
            pending_text = (
                f"；待批请求：{', '.join(pending_ids)}" if pending_ids else ""
            )
            fail(
                f"拒绝 {context}：缺少匹配的已签名批准（操作 "
                f"{'、'.join(missing_details)}）{pending_text}"
            )
        consumed = state.setdefault("consumed_approvals", {})
        usage_table = state.setdefault("map_approval_usage", {})
        approval_ids = []
        for kind, request, path, document in selected:
            operation = request["operation"]
            payload = request["payload"]
            if kind == "operation":
                approval_id = document["id"]
                if approval_id in consumed:
                    if persist_path is not None:
                        save_state_atomic(persist_path, state)
                    fail(f"批准重放：{approval_id}")
                if approval_id in usage_table:
                    if persist_path is not None:
                        save_state_atomic(persist_path, state)
                    fail(f"批准 ID 复用：{approval_id}")
                consumed[approval_id] = {
                    "operation": operation,
                    "context": context,
                    "payload": payload,
                    "source": str(path),
                }
            else:
                try:
                    approval_id, _ = record_map_approval_use(
                        state, document, path, map_payload, request, context
                    )
                except DispatchError:
                    if persist_path is not None:
                        save_state_atomic(persist_path, state)
                    raise
            approval_ids.append(approval_id)
            pending_id = pending_request_id(operation, payload)
            pending = state.get("pending_approval_requests", {}).get(pending_id)
            if isinstance(pending, dict) and pending.get("status") == "待批准":
                pending["status"] = "已批准"
                pending["approval_id"] = approval_id
                pending["approved_at"] = now_ts()
        return approval_ids
    missing = []
    for request in requests:
        try:
            _, document, _ = find_matching_approval(
                channel, state, request["operation"], request["payload"]
            )
        except DispatchError:
            document = None
        if document is None and request.get("map_coverable") and map_payload is not None:
            try:
                _, document, _ = find_matching_map_approval(
                    channel, state, map_payload
                )
            except DispatchError:
                document = None
        if document is None:
            missing.append(request["operation"])
    if missing:
        reason = channel.get("reason") or "warn"
        warn(
            f"批准渠道未启用拒绝（{reason}），{context} 未取得签名批准：{missing}；"
            "本次仅告警并继续合法派工。"
        )
    return []


def require_registered_session(state, handle, role, unit, operation):
    session = state.get("sessions", {}).get(handle)
    if not isinstance(session, dict):
        fail(f"调用方会话未登记：{handle}")
    if session.get("role") != role:
        fail(
            f"拒绝错角色：会话 {handle} 登记角色为 {session.get('role')}，"
            f"{operation} 要求 {role}。"
        )
    if session.get("unit") != unit:
        fail(
            f"拒绝错 Unit：会话 {handle} 属于 {session.get('unit')}，"
            f"不能操作 {unit}。"
        )
    return session


def authorize_session(state, args, operation, unit, channel, context):
    expected_role = schema.ROLE_OPERATIONS[operation]
    requested = getattr(args, "session", None)
    if requested:
        return require_registered_session(state, requested, expected_role, unit, operation)
    if operation == "unit_request":
        return None
    unit_entry = state.get("units", {}).get(unit)
    handle = unit_entry.get("terminal_handle") if isinstance(unit_entry, dict) else None
    if handle and handle in state.get("sessions", {}):
        return require_registered_session(state, handle, expected_role, unit, operation)
    if channel["effective_mode"] == "refuse":
        fail(
            f"拒绝 {context}：未登记调用方会话（需要已登记的 {expected_role} 会话）。"
        )
    return None


def authorize_handle_access(state, args, handle, operation, channel=None, root=None):
    requested = getattr(args, "session", None)
    if not requested:
        if channel is None or channel["effective_mode"] != "refuse":
            return None
        branch = current_branch(root) if root is not None else None
        unit_entry = state.get("units", {}).get(branch)
        candidate = (
            unit_entry.get("terminal_handle")
            if isinstance(unit_entry, dict) else None
        )
        if not candidate or candidate not in state.get("sessions", {}):
            fail(
                f"拒绝 {operation}：未登记调用方会话（需要已登记的 orchestrator 会话）。"
            )
        requested = candidate
    caller = state.get("sessions", {}).get(requested)
    if not isinstance(caller, dict):
        fail(f"调用方会话未登记：{requested}")
    if caller.get("role") != "orchestrator":
        fail(
            f"拒绝错角色：会话 {requested} 登记角色为 {caller.get('role')}，"
            f"{operation} 要求 orchestrator。"
        )
    target = state.get("sessions", {}).get(handle)
    if isinstance(target, dict) and target.get("unit") != caller.get("unit"):
        fail(
            f"拒绝错 Unit：调用方 {requested} 属于 {caller.get('unit')}，"
            f"不能操作 {target.get('unit')} 的 handle {handle}。"
        )
    return caller


def register_session(state, handle, role, unit, kind, name):
    state.setdefault("sessions", {})[handle] = {
        "role": role,
        "unit": unit,
        "kind": kind,
        "name": name,
    }


def registry_store(state, section):
    registry = state.setdefault("registry", {})
    return registry.setdefault(section, {})


def registry_request_id(state, section, prefix, preferred=None):
    store = registry_store(state, section)
    if preferred and preferred not in store:
        return preferred
    index = len(store) + 1
    while f"{prefix}-{index}" in store:
        index += 1
    return f"{prefix}-{index}"


def now_ts():
    override = os.environ.get("ORCA_DISPATCH_NOW")
    if override not in (None, ""):
        try:
            return float(override)
        except ValueError:
            fail(f"ORCA_DISPATCH_NOW 非法：{override!r}")
    return time.time()


def reservation_is_active(record):
    if not isinstance(record, dict):
        return False
    status = record.get("status")
    if status not in ("预留", "回执丢失", "待对账", "已兑现"):
        return False
    return record.get("占用", True) is not False


def release_reservation_locked(state, request_id, reason, *, at=None):
    record = state.get("launch_reservations", {}).get(request_id)
    if not isinstance(record, dict):
        fail(f"state 中没有启动预留 {request_id}。")
    if record.get("占用", True) is False:
        return record
    record["占用"] = False
    record["释放原因"] = reason
    record["释放时间"] = at if at is not None else now_ts()
    if record.get("status") != "已兑现":
        record["status"] = "已释放"
    return record


def _supersede_reservations_locked(
    state, *, unit, operation_kind, task, object_kind, object_name, round_no
):
    store = state.setdefault("launch_reservations", {})
    for request_id, record in list(store.items()):
        if not reservation_is_active(record) or record.get("unit") != unit:
            continue
        reason = None
        if (operation_kind in ("verify", "replacement")
                and record.get("operation_kind") in ("verify", "replacement")
                and record.get("object_kind") == object_kind
                and record.get("object_name") == object_name
                and record.get("round") is not None
                and record.get("round") != round_no):
            reason = "同一对象新开验证轮替代旧轮"
        elif (operation_kind in ("task", "rebase")
              and record.get("operation_kind") in ("task", "rebase")
              and record.get("task") == task):
            reason = "同一任务重新派工"
        elif (operation_kind == "unit"
              and record.get("operation_kind") == "unit"):
            reason = "同一 Unit 重新派编排者"
        if reason:
            release_reservation_locked(state, request_id, reason)


def _unit_active_counts(state, unit):
    verifiers = 0
    executors = 0
    for record in state.get("launch_reservations", {}).values():
        if not reservation_is_active(record) or record.get("unit") != unit:
            continue
        role = record.get("role")
        if role == "verifier":
            verifiers += 1
        elif role == "executor":
            executors += 1
    return verifiers, executors


def unique_reservation_id(state, base):
    store = state.get("launch_reservations", {})
    if base not in store:
        return base
    index = 2
    while f"{base}#{index}" in store:
        index += 1
    return f"{base}#{index}"


def create_reservation_locked(
    state, *, request_id, unit, role, operation_kind, launch_kind, launch_args,
    approval_ids=None, object_kind=None, object_name=None, task=None,
    round_no=None, seat=None, attempt_id=None, attempt_seq=None,
    competition_group=None, expected_branch=None, expected_head=None,
    baseline=None, registry_section=None, registry_key=None,
    supersede=True, created_at=None, metadata=None,
):
    store = state.setdefault("launch_reservations", {})
    if request_id in store:
        fail(f"请求 ID 已存在：{request_id}")
    if supersede:
        _supersede_reservations_locked(
            state, unit=unit, operation_kind=operation_kind, task=task,
            object_kind=object_kind, object_name=object_name, round_no=round_no,
        )
    verifiers, executors = _unit_active_counts(state, unit)
    total = verifiers + executors
    if role == "verifier":
        if verifiers >= schema.MAX_VERIFIERS_PER_UNIT:
            fail(
                f"并发上限：Unit {unit} 已有 {verifiers} 名验证者在占位，"
                f"上限 {schema.MAX_VERIFIERS_PER_UNIT} 名。"
            )
        if total >= schema.MAX_ONLINE_AGENTS_PER_UNIT:
            fail(
                f"并发上限：Unit {unit} 在线执行者与验证者合计 {total} 名，"
                f"上限 {schema.MAX_ONLINE_AGENTS_PER_UNIT} 名。"
            )
    elif role == "executor":
        if total >= schema.MAX_ONLINE_AGENTS_PER_UNIT:
            fail(
                f"并发上限：Unit {unit} 在线执行者与验证者合计 {total} 名，"
                f"上限 {schema.MAX_ONLINE_AGENTS_PER_UNIT} 名。"
            )
    created = created_at if created_at is not None else now_ts()
    deadline = None
    time_limit = None
    if role == "verifier":
        time_limit = schema.SEAT_TIME_LIMIT_SECONDS[object_kind]
        deadline = created + time_limit
    record = {
        "request_id": request_id,
        "unit": unit,
        "role": role,
        "operation_kind": operation_kind,
        "launch_kind": launch_kind,
        "launch_args": list(launch_args),
        "approval_ids": list(approval_ids or []),
        "object_kind": object_kind,
        "object_name": object_name,
        "task": task,
        "round": round_no,
        "seat": seat,
        "attempt_id": attempt_id,
        "attempt_seq": attempt_seq,
        "competition_group": competition_group,
        "expected_branch": expected_branch,
        "expected_head": expected_head,
        "baseline": baseline,
        "registry_section": registry_section,
        "registry_key": registry_key,
        "status": "预留",
        "占用": True,
        "entity_bound": False,
        "owner_pid": os.getpid(),
        "created_at": created,
        "time_limit_seconds": time_limit,
        "deadline_at": deadline,
        "handle": None,
        "run_id": None,
        "operation_id": None,
        "兑现时间": None,
        "last_error": None,
    }
    if metadata:
        record.update(metadata)
    store[request_id] = record
    return record


def _operation_id_from_text(text):
    if not text:
        return None
    match = re.search(
        r'"(?:operationId|operation_id|retryLaunch|retry_launch)"\s*:\s*"([^"]+)"',
        text,
    )
    return match.group(1) if match else None


def run_orca_launch(args, root):
    proc = subprocess.run(
        ["orca", *args], cwd=str(root), capture_output=True, text=True,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    if proc.returncode != 0:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
        op_id = _operation_id_from_text(combined)
        if op_id:
            return {"outcome": "lost", "operation_id": op_id, "detail": detail}
        return {"outcome": "failed", "detail": detail}
    text = (proc.stdout or "").strip()
    if not text:
        op_id = _operation_id_from_text(combined)
        return {"outcome": "lost", "operation_id": op_id, "detail": "orca 未返回回执"}
    try:
        receipt = json.loads(text)
    except json.JSONDecodeError as exc:
        op_id = _operation_id_from_text(combined)
        return {
            "outcome": "lost", "operation_id": op_id,
            "detail": f"orca 回执不是合法 JSON：{exc}: {text!r}",
        }
    return {"outcome": "ok", "receipt": receipt}


def _receipt_entries(receipt):
    entries = []
    if isinstance(receipt, dict):
        for key in ("agents", "terminals", "items", "sessions"):
            value = receipt.get(key)
            if isinstance(value, list):
                entries.extend(v for v in value if isinstance(v, dict))
        result = receipt.get("result")
        if isinstance(result, dict):
            entries.extend(_receipt_entries(result))
        elif isinstance(result, list):
            entries.extend(v for v in result if isinstance(v, dict))
    return entries


def _entry_has_marker(entry, markers):
    for mapping in _flatten_objects(entry):
        for value in mapping.values():
            if isinstance(value, str):
                for marker in markers:
                    if marker and (value == marker or marker in value):
                        return True
    return False


def find_orca_existing_launch(root, record):
    request_id = record.get("request_id")
    op_id = record.get("operation_id")
    markers = [m for m in (request_id, op_id) if m]
    if not markers:
        return None, None
    if record.get("launch_kind") == "agent":
        args = ["agent", "list", "--json"]
    else:
        args = ["terminal", "list", "--json"]
    try:
        receipt = run_orca(args, parse_json=True, cwd=root)
    except DispatchError:
        return None, None
    for entry in _receipt_entries(receipt):
        if not _entry_has_marker(entry, markers):
            continue
        handle = receipt_field(entry, (
            "handle", "terminal_handle", "terminalHandle", "session_handle",
            "agent_handle", "orca_session_id", "orcaSessionId", "terminal",
        ))
        if handle:
            return handle, entry
    return None, None


def _with_retry_launch(args, op_id):
    if "--json" in args:
        idx = args.index("--json")
        return args[:idx] + ["--retry-launch", op_id] + args[idx:]
    return list(args) + ["--retry-launch", op_id]


def _parse_launch_success(record, receipt, root):
    if record.get("launch_kind") == "agent":
        handle = parse_launch_receipt(
            receipt, record.get("expected_branch"), record.get("expected_head"), root=root,
        )
    else:
        handle = receipt_handle(receipt)
    return handle, launch_run_id(receipt, handle)


def bind_reservation_locked(state, request_id, handle, run_id, receipt=None, *, now=None):
    record = state.get("launch_reservations", {}).get(request_id)
    if not isinstance(record, dict):
        fail(f"state 中没有启动预留 {request_id}。")
    confirmed_at = now if now is not None else now_ts()
    record.update({
        "status": "已兑现",
        "占用": True,
        "handle": handle,
        "run_id": run_id,
        "兑现时间": confirmed_at,
        "last_error": None,
    })
    if record.get("entity_bound"):
        return record
    unit = record["unit"]
    operation_kind = record["operation_kind"]
    if operation_kind == "unit":
        unit_entry = state.setdefault("units", {}).setdefault(unit, {})
        unit_entry["terminal_handle"] = handle
        register_session(state, handle, "orchestrator", unit, "unit", unit)
    elif operation_kind in ("task", "rebase"):
        task = record["task"]
        entry = state.setdefault("tasks", {}).setdefault(task, {})
        if operation_kind == "task":
            count = entry.get("executor_dispatch_count", 0)
            entry["executor_dispatch_count"] = count + 1
        else:
            entry["rebase_baseline"] = record.get("baseline")
        entry["terminal_handle"] = handle
        register_session(state, handle, "executor", unit, "task", task)
    elif operation_kind in ("verify", "replacement"):
        kind = record["object_kind"]
        name = record["object_name"]
        key = verify_key(kind, name)
        entry = verify_entry(state, key)
        verify_round = record["round"]
        data = round_data(entry, verify_round)
        existing = next(
            (a for a in data.get("attempts", [])
             if a.get("attempt_id") == record.get("attempt_id")),
            None,
        )
        if existing is None:
            attempt = {
                "attempt_id": record["attempt_id"],
                "轮次": verify_round,
                "席位": record["seat"],
                "尝试序号": record.get("attempt_seq") or 1,
                "terminal_handle": handle,
                "run_id": run_id,
                "request_id": request_id,
                "快照 HEAD": record.get("expected_head"),
                "状态": "运行中",
                "结论": "",
                "是否生效": "是",
                "竞争组": record.get("competition_group") or record["attempt_id"],
                "started_at": record.get("created_at"),
                "deadline_at": record.get("deadline_at"),
                "time_limit_seconds": record.get("time_limit_seconds"),
                "取消请求ID": "",
                "停止状态": "未请求",
                "终稿ID": "",
                "采信结果ID": "",
            }
            data.setdefault("attempts", []).append(attempt)
        else:
            existing["terminal_handle"] = handle
            existing["run_id"] = run_id
        registry_store(state, "verify_attempts")[record["attempt_id"]] = {
            "kind": kind,
            "object": name,
            "unit": unit,
            "round": verify_round,
            "seat": record["seat"],
            "role": "orchestrator",
            "target_role": "verifier",
            "terminal_handle": handle,
            "run_id": run_id,
            "request_id": request_id,
            "status": "运行中",
        }
        register_session(state, handle, "verifier", unit, "verify", f"{kind}:{name}")
        sync_current_verify(entry)
    record["entity_bound"] = True
    return record


def _attempt_launch_locked(state, state_path, root, request_id, *, reconcile_only=False):
    record = state["launch_reservations"][request_id]
    if record.get("entity_bound"):
        return None
    if reconcile_only or record.get("status") in ("回执丢失", "待对账"):
        handle, entry = find_orca_existing_launch(root, record)
        if handle:
            run_id = receipt_field(entry, ("runId", "run_id", "sessionId", "orca_session_id")) or f"run:{handle}"
            bind_reservation_locked(state, request_id, handle, run_id)
            return None
        op_id = record.get("operation_id")
        if record.get("launch_kind") == "agent" and op_id:
            args = _with_retry_launch(record["launch_args"], op_id)
        elif record.get("status") == "待对账" or reconcile_only:
            args = list(record["launch_args"])
        else:
            args = None
        if args is None:
            return f"启动 {request_id} 回执丢失，Orca 未列出对应运行，尚无可用 ID 重试对账。"
        outcome = run_orca_launch(args, root)
        if outcome["outcome"] == "ok":
            try:
                handle, run_id = _parse_launch_success(record, outcome["receipt"], root)
            except DispatchError as exc:
                record["last_error"] = str(exc)
                return str(exc)
            bind_reservation_locked(state, request_id, handle, run_id, outcome["receipt"])
            return None
        if outcome["outcome"] == "lost":
            record["status"] = "回执丢失"
            if outcome.get("operation_id"):
                record["operation_id"] = outcome["operation_id"]
            record["last_error"] = outcome.get("detail")
            return (
                f"启动 {request_id} 回执丢失，已先与 Orca 对账仍未定位；"
                f"保留占位待同一 ID 重试：{outcome.get('detail')}"
            )
        detail = outcome.get("detail")
        record["status"] = "待对账"
        record["last_error"] = detail
        return (
            f"启动 {request_id} 对账重试失败，保留占位待同一 ID 重试：{detail}"
        )

    outcome = run_orca_launch(record["launch_args"], root)
    if outcome["outcome"] == "failed":
        reason = f"启动失败：{outcome.get('detail')}"
        release_reservation_locked(state, request_id, reason)
        record_attempt_launch_failure_locked(state, record, reason)
        return f"orca {' '.join(record['launch_args'][:3])} 失败：{outcome.get('detail')}"
    if outcome["outcome"] == "lost":
        record["status"] = "回执丢失"
        if outcome.get("operation_id"):
            record["operation_id"] = outcome["operation_id"]
        record["last_error"] = outcome.get("detail")
        return _attempt_launch_locked(state, state_path, root, request_id, reconcile_only=True)
    try:
        handle, run_id = _parse_launch_success(record, outcome["receipt"], root)
    except DispatchError as exc:
        reason = f"启动回执无效：{exc}"
        release_reservation_locked(state, request_id, reason)
        record_attempt_launch_failure_locked(state, record, reason)
        return str(exc)
    bind_reservation_locked(state, request_id, handle, run_id, outcome["receipt"])
    return None


def role_launch_config(role, *, unit, doc_rel, worktree):
    policy = schema.ROLE_POLICIES.get(role)
    if policy is None:
        fail(f"未知角色或 agent 类型：{role!r}")
    if policy.get("launchable") is False or not policy.get("agent"):
        fail(f"角色 {role} 不启动代理，不能生成 agent 配置。")
    prompt = f"按 docs/roles/{role}.md 和 {doc_rel} 工作"
    return {
        "role": role,
        "agent": policy["agent"],
        "model": policy["model"],
        "effort": policy["effort"],
        "worktree": f"name:{worktree}",
        "surface": "terminal",
        "prompt": prompt,
    }


def launch_args_from_config(config):
    return [
        "agent", "launch",
        "--agent", config["agent"],
        "--model", config["model"],
        "--effort", config["effort"],
        "--worktree", config["worktree"],
        "--surface", config["surface"],
        "--prompt", config["prompt"],
        "--json",
    ]


# ---------------------------------------------------------------------------
# 文档解析与写入

def doc_path_for(root, kind, name):
    sub = "units" if kind == "unit" else "tasks"
    return root / "docs" / sub / f"{name}.md"


def parse_doc_basic(root, kind, name):
    path = doc_path_for(root, kind, name)
    if not path.is_file():
        fail(f"文档不存在：{path}")
    lines = path.read_text(encoding="utf-8").splitlines()
    if not lines:
        fail(f"文档为空：{path}")
    h1 = re.match(r"^#\s+(.+?)\s*$", lines[0])
    if not h1 or h1.group(1).strip() != name:
        fail(f"文档 H1 与主键不符：{path}")
    status_occ = check_docs.top_level_field_lines(lines, "状态")
    if not status_occ:
        fail(f"文档缺少 状态 行：{path}")
    if len(status_occ) > 1:
        fail(f"文档出现多个 状态 行：{path}")
    status = check_docs.parse_status_main(status_occ[0][1])
    allowed_status = schema.UNIT_STATUS if kind == "unit" else schema.TASK_STATUS
    if status not in allowed_status:
        fail(f"文档状态非法：{status!r}（{path}）")
    complex_occ = check_docs.top_level_field_lines(lines, "复杂机制")
    complexity = None
    if len(complex_occ) == 1:
        value = complex_occ[0][1].strip()
        if value in schema.COMPLEXITY:
            complexity = value
    if complexity is None:
        fail(f"文档缺少或含非法 复杂机制：{path}")
    header_end, _ = check_docs.split_sections(lines)
    if status_occ[0][0] >= header_end:
        fail(f"状态 行必须在头部 §1 之前：{path}")
    if complex_occ[0][0] >= header_end:
        fail(f"复杂机制 必须在头部 §1 之前：{path}")
    unit = None
    if kind == "task":
        unit_occ = check_docs.top_level_field_lines(lines, "所属 Unit")
        if len(unit_occ) != 1:
            fail(f"任务文档必须有且只有一个 所属 Unit：{path}")
        unit = unit_occ[0][1].strip()
        if (not unit or unit == "main" or "/" in unit or ".md" in unit
                or any(ch.isspace() for ch in unit)):
            fail(f"所属 Unit 必须是纯 Unit 名：{unit!r}（{path}）")
        target = root / "docs" / "units" / f"{unit}.md"
        if not target.is_file():
            fail(f"所属 Unit 目标不存在：{target}")
        if unit_occ[0][0] >= header_end:
            fail(f"所属 Unit 必须在头部 §1 之前：{path}")
    return {
        "path": path,
        "lines": lines,
        "status": status,
        "complexity": complexity,
        "unit": unit,
    }


def validate_doc_full(root, kind, name):
    info = parse_doc_basic(root, kind, name)
    errors = []
    rel = info["path"].relative_to(root).as_posix()
    check_docs.validate_in_progress_doc(
        root, kind, info["path"], rel, info["lines"], errors
    )
    if errors:
        fail("文档字段校验失败：\n" + "\n".join(f"  {e}" for e in errors))
    return info


def has_record_fields(lines):
    return any(RECORD_FIELD.match(line) for line in lines)


def atomic_write_text(path, text):
    path = Path(path)
    fd, tmp_name = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=str(path.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError as cleanup_exc:
            print(
                f"orca_dispatch: 清理临时文件失败：{tmp_name}：{cleanup_exc}",
                file=sys.stderr,
            )
        raise


def replace_section6(lines, body_lines):
    start = None
    end = len(lines)
    for idx, line in enumerate(lines):
        if start is None and SECTION6.match(line):
            start = idx
            continue
        if start is not None and idx > start and SECTION_ANY.match(line):
            end = idx
            break
    if start is None:
        fail("文档缺少 ## §6 标题，无法回填。")
    new_lines = lines[:start + 1] + body_lines
    if end < len(lines):
        new_lines.append("")
        new_lines.extend(lines[end:])
    return "\n".join(new_lines) + "\n"


# ---------------------------------------------------------------------------
# verify state 结构辅助

def verify_key(kind, name):
    return f"{kind}:{name}"


def verify_entry(state, key, create=False):
    store = state.setdefault("verify", {})
    if key not in store:
        if not create:
            fail(f"state 中没有验证对象 {key} 的记录，请先派验证。")
        store[key] = {}
    return store[key]


def round_data(entry, verify_round=None):
    if verify_round is None:
        verify_round = entry.get("verify_round")
    if not isinstance(verify_round, int) or verify_round < 1:
        fail("state 当前没有有效 verify_round。")
    rounds = entry.setdefault("rounds", {})
    data = rounds.get(str(verify_round))
    if data is None:
        top = entry.get("verify_snapshot")
        attempts = entry.get("attempts")
        if verify_round == entry.get("verify_round") and top and attempts is not None:
            data = {"verify_snapshot": copy.deepcopy(top),
                    "attempts": copy.deepcopy(attempts)}
            rounds[str(verify_round)] = data
        else:
            fail(f"state 缺少第 {verify_round} 轮记录。")
    data.setdefault("attempts", [])
    return data


def sync_current_verify(entry):
    verify_round = entry.get("verify_round")
    if verify_round is None:
        return
    data = round_data(entry, verify_round)
    entry["verify_snapshot"] = copy.deepcopy(data["verify_snapshot"])
    entry["attempts"] = copy.deepcopy(data["attempts"])


def effective_attempts(data):
    return [a for a in data.get("attempts", []) if a.get("是否生效") == "是"]


def expected_seats(complexity):
    return 2 if complexity == "是" else 1


def validate_seat_strings(seats, complexity, *, require_count=True):
    seats = list(seats)
    if not seats:
        fail("至少需要一个 --seat。")
    unknown = [s for s in seats if s not in schema.SEATS]
    if unknown:
        fail(
            "非法席位："
            + ", ".join(unknown)
            + "；允许的规范席位列："
            + " | ".join(schema.SEATS)
        )
    if len(set(seats)) != len(seats):
        fail("同一轮席位不能重复。")
    if require_count:
        want = expected_seats(complexity)
        if len(seats) != want:
            fail(f"复杂机制={complexity} 需要 {want} 个验证席位，实际传入 {len(seats)} 个。")
    families = [schema.MODEL_FAMILY[s] for s in seats]
    if len(seats) == 2 and families[0] == families[1]:
        fail(f"双验两席模型家族必须不同：{seats[0]}={families[0]}, {seats[1]}={families[1]}。")
    return seats


def degradation_info(seats, executor_family):
    if executor_family not in VALID_EXECUTOR_FAMILIES:
        fail(
            "非法执行者家族："
            + executor_family
            + "；允许："
            + ", ".join(VALID_EXECUTOR_FAMILIES)
        )
    details = []
    degraded = False
    for seat in seats:
        family = schema.MODEL_FAMILY.get(seat)
        if family is None:
            fail(f"未知模型家族映射：{seat}")
        if family == executor_family:
            degraded = True
        details.append(f"{seat}={family}")
    text = (
        f"{'是' if degraded else '否'}（执行者家族 {executor_family}；"
        + "；".join(details)
        + "）"
    )
    return degraded, text


def _round_attempt_seats(data):
    return {a.get("席位") for a in data.get("attempts", []) if a.get("席位")}


def derive_initial_seats(complexity, same_round_seats=None):
    count = expected_seats(complexity)
    excluded = set(same_round_seats or [])
    chosen = []
    for seat in schema.SEATS:
        if seat in excluded:
            continue
        if any(schema.MODEL_FAMILY[seat] == schema.MODEL_FAMILY[s] for s in chosen):
            continue
        chosen.append(seat)
        if len(chosen) == count:
            return chosen
    fail(f"按 SEATS 顺位找不到满足家族约束的 {count} 个合法席位（已排除 {sorted(excluded)}）。")


def derive_next_replacement_seat(data, replaced_seat, other_effective, complexity):
    attempted = _round_attempt_seats(data)
    start = schema.SEATS.index(replaced_seat)
    other_families = [
        schema.MODEL_FAMILY[a["席位"]] for a in other_effective
    ]
    for offset in range(1, len(schema.SEATS) + 1):
        seat = schema.SEATS[(start + offset) % len(schema.SEATS)]
        if seat in attempted:
            continue
        family = schema.MODEL_FAMILY[seat]
        if expected_seats(complexity) == 2 and family in other_families:
            continue
        return seat
    fail(f"席位 {replaced_seat} 之后没有可用的下一合法补位席。")


def record_attempt_launch_failure_locked(state, record, reason):
    if record.get("role") != "verifier":
        return None
    kind = record.get("object_kind")
    name = record.get("object_name")
    if not kind or not name:
        return None
    key = verify_key(kind, name)
    entry = state.get("verify", {}).get(key)
    if not isinstance(entry, dict):
        return None
    data = round_data(entry, record.get("round"))
    attempt_id = record.get("attempt_id")
    existing = next(
        (a for a in data.get("attempts", []) if a.get("attempt_id") == attempt_id),
        None,
    )
    if existing is None:
        attempt = {
            "attempt_id": attempt_id,
            "轮次": record.get("round"),
            "席位": record.get("seat"),
            "尝试序号": record.get("attempt_seq") or 1,
            "terminal_handle": None,
            "run_id": None,
            "request_id": record.get("request_id"),
            "快照 HEAD": record.get("expected_head"),
            "状态": "席位不可用",
            "结论": "",
            "是否生效": "否",
            "资格撤销原因": reason,
            "席位失败原因": reason,
            "竞争组": record.get("competition_group") or attempt_id,
            "started_at": record.get("created_at"),
            "deadline_at": record.get("deadline_at"),
            "time_limit_seconds": record.get("time_limit_seconds"),
            "取消请求ID": "",
            "停止状态": "未请求",
            "终稿ID": "",
            "采信结果ID": "",
        }
        data.setdefault("attempts", []).append(attempt)
    else:
        existing["状态"] = "席位不可用"
        existing["是否生效"] = "否"
        existing["资格撤销原因"] = reason
        existing["席位失败原因"] = reason
    sync_current_verify(entry)
    return attempt_id


def seat_command(seat, doc_rel, baseline, candidate):
    title, template = SEAT_COMMANDS[seat]
    return title, template.format(
        doc=doc_rel, base=baseline, cand=candidate,
        verdict_schema=shlex.quote(str(VERDICT_SCHEMA)),
        verdict_schema_inline=VERDICT_SCHEMA_INLINE,
    )


# ---------------------------------------------------------------------------
# 子命令

def dispatch_unit(args):
    root = git_root()
    branch = ensure_clean_dispatch(root)
    unit = args.name
    validate_primary_key(unit)
    if branch != unit:
        fail(f"unit 子命令必须在 Unit 工作区执行：当前分支 {branch}，应为 {unit}。")
    info = parse_doc_basic(root, "unit", unit)
    doc_rel = f"docs/units/{unit}.md"
    baseline = merge_base(root, f"refs/heads/{unit}", "refs/heads/main")
    head = worktree_head(root)
    ensure_ancestor(root, baseline, head)
    channel = load_approval_channel()
    task_map_path = root / schema.TASK_MAP_FILE.format(unit=unit)
    map_digest = load_task_map(root, unit)["digest"] if task_map_path.is_file() else None
    payload = {
        "repo": repo_identity(root),
        "unit": unit,
        "unit_scope_digest": unit_scope_digest(root, unit),
        "task_map_digest": map_digest,
    }
    config = role_launch_config(
        "orchestrator", unit=unit, doc_rel=doc_rel, worktree=unit
    )
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    requested_id = getattr(args, "request_id", None)
    reconcile_stale_launches_if_needed(root, state_path)
    with state_lock(state_path):
        state = load_state(state_path)
        if requested_id and requested_id in state.get("launch_reservations", {}):
            record = state["launch_reservations"][requested_id]
            if record.get("unit") != unit or record.get("operation_kind") != "unit":
                fail(f"请求 ID {requested_id} 不属于当前 Unit 请求 {unit}。")
            error = _attempt_launch_locked(state, state_path, root, requested_id)
            save_state_atomic(state_path, state)
            if error:
                fail(error)
            handle = record.get("handle")
            request_id = requested_id
        else:
            authorize_session(state, args, "unit_request", unit, channel, f"Unit 请求 {unit}")
            approval_ids = authorize_operations(
                state, channel,
                [{"operation": "unit_request", "payload": payload}],
                f"Unit 请求 {unit}",
                persist_path=state_path,
            )
            request_id = requested_id or registry_request_id(
                state, "unit_requests", f"unit-{unit}",
                approval_ids[0] if approval_ids else None,
            )
            bind_consumed_approvals_to_request(state, approval_ids, request_id)
            launch_args = launch_args_from_config(config)
            create_reservation_locked(
                state, request_id=request_id, unit=unit, role="orchestrator",
                operation_kind="unit", launch_kind="agent",
                launch_args=launch_args, approval_ids=approval_ids,
                expected_branch=unit, expected_head=head, baseline=baseline,
                registry_section="unit_requests", registry_key=request_id,
            )
            store = registry_store(state, "unit_requests")
            store[request_id] = {
                "unit": unit,
                "role": "coordinator",
                "target_role": "orchestrator",
                "agent_config": config,
                "approval_ids": approval_ids,
                "request_id": request_id,
                "status": "启动中",
            }
            save_state_atomic(state_path, state)
            error = _attempt_launch_locked(state, state_path, root, request_id)
            record = state["launch_reservations"][request_id]
            if record.get("entity_bound"):
                store[request_id].update({
                    "status": "已启动", "handle": record.get("handle"),
                })
            else:
                store[request_id]["status"] = record.get("status")
            save_state_atomic(state_path, state)
            if error:
                fail(error)
            handle = record["handle"]
    return {
        "command": "unit",
        "unit": unit,
        "branch": unit,
        "worktree": unit,
        "doc": doc_rel,
        "head": head,
        "baseline": baseline,
        "handle": handle,
        "request_id": request_id,
        "state": str(state_path),
        "status": info["status"],
    }


def validate_primary_key(name):
    if (not name or name == "main" or "/" in name
            or any(ch.isspace() for ch in name)):
        fail(f"非法主键名：{name!r}（非空、不含 / 与空白、不得为 main）。")


def dispatch_task(args):
    root = git_root()
    branch = ensure_clean_dispatch(root)
    task = args.name
    validate_primary_key(task)
    task_worktrees = [w for w in list_worktrees(root) if w.get("branch") == task]
    if len(task_worktrees) > 1:
        paths = ", ".join(str(w["path"]) for w in task_worktrees)
        fail(f"分支 {task} 匹配到多个 worktree：{paths}。")
    task_wt = task_worktrees[0]["path"] if task_worktrees else None
    if task_wt is not None:
        verify_worktree_branch(task_wt, task, f"任务工作区 {task}")
        info = parse_doc_basic(task_wt, "task", task)
    else:
        info = parse_doc_basic(root, "task", task)
    if info["status"] != "进行中":
        fail(f"派执行者要求任务状态为 进行中，当前为 {info['status']}。")
    unit = info["unit"]
    if branch != unit:
        fail(f"task 子命令必须在所属 Unit 工作区执行：当前分支 {branch}，所属 Unit {unit}。")
    unit_doc = doc_path_for(root, "unit", unit)
    if not unit_doc.is_file():
        fail(f"Unit 文档不存在：{unit_doc}")
    baseline = branch_head(root, unit)
    channel = load_approval_channel()
    task_map = task_map_for_dispatch(
        root, unit, required=channel["effective_mode"] == "refuse"
    )
    map_issues = validate_task_against_map(
        root, unit, task, info["lines"], task_map
    )
    map_payload = map_approval_payload(root, unit, task_map) if task_map else None
    if map_issues and channel["effective_mode"] != "refuse":
        warn(
            f"任务 {task} 未匹配 task map（{'；'.join(map_issues)}）；"
            "图批准不可用，本次仅告警并继续合法派工。"
        )
    payload = {
        "repo": repo_identity(root),
        "unit": unit,
        "task": task,
        "unit_scope_digest": unit_scope_digest(root, unit),
        "task_map_digest": task_map["digest"] if task_map else None,
    }
    config = role_launch_config(
        "executor", unit=unit, doc_rel=f"docs/tasks/{task}.md", worktree=task
    )
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    requested_id = getattr(args, "request_id", None)
    reconcile_stale_launches_if_needed(root, state_path)
    approval_ids = []
    with state_lock(state_path):
        state = load_state(state_path)
        if requested_id and requested_id in state.get("launch_reservations", {}):
            record = state["launch_reservations"][requested_id]
            if (record.get("unit") != unit
                    or record.get("operation_kind") != "task"
                    or record.get("task") != task):
                fail(f"请求 ID {requested_id} 不属于当前任务派发 {task}。")
            if record.get("status") == "已释放":
                fail(f"请求 {requested_id} 已释放，不能复用。")
            error = _attempt_launch_locked(state, state_path, root, requested_id)
            if error:
                save_state_atomic(state_path, state)
                fail(error)
            store = registry_store(state, "task_dispatches")
            if requested_id in store:
                store[requested_id].update({
                    "status": "已启动", "handle": record.get("handle"),
                })
            save_state_atomic(state_path, state)
            request_id = requested_id
            handle = record.get("handle")
            baseline = record.get("baseline") or baseline
            approval_ids = list(record.get("approval_ids", []))
            count = state.setdefault("tasks", {}).get(task, {}).get(
                "executor_dispatch_count", 0
            ) - 1
        else:
            authorize_session(state, args, "task_dispatch", unit, channel, f"任务派发 {task}")
            task_entry = state.setdefault("tasks", {}).get(task, {})
            count = task_entry.get("executor_dispatch_count", 0)
            if not isinstance(count, int) or count < 0:
                fail(f"state 中 {task} 的派工计数非法：{count!r}")
            limit = schema.MAX_EXECUTOR_DISPATCHES
            if count >= limit and channel["effective_mode"] != "refuse":
                fail(
                    f"任务 {task} 已派执行者 {count} 次（达到 {limit} 次上限），"
                    "拒绝再派，请上报用户。"
                )
            request = {
                "operation": "task_dispatch",
                "payload": payload,
                "map_coverable": not map_issues and count < limit,
            }
            if map_issues:
                request["map_block_reason"] = (
                    "任务不满足 task map：" + "；".join(map_issues)
                )
            elif count >= limit:
                request["map_block_reason"] = f"达到 {limit} 次派工上限，图批准不覆盖"
            approval_ids = authorize_operations(
                state, channel,
                [request],
                f"任务派发 {task}",
                persist_path=state_path,
                map_payload=map_payload,
            )
            request_id = requested_id or registry_request_id(
                state, "task_dispatches", f"task-{task}",
                approval_request_seed(state, approval_ids),
            )
            bind_consumed_approvals_to_request(state, approval_ids, request_id)
            if task_wt is not None:
                expected_launch_head = branch_head(root, task)
            else:
                expected_launch_head = baseline
            launch_args = launch_args_from_config(config)
            create_reservation_locked(
                state, request_id=request_id, unit=unit, role="executor",
                operation_kind="task", launch_kind="agent", launch_args=launch_args,
                approval_ids=approval_ids, task=task, object_kind="task",
                object_name=task, expected_branch=task,
                expected_head=expected_launch_head, baseline=baseline,
                registry_section="task_dispatches", registry_key=request_id,
            )
            store = registry_store(state, "task_dispatches")
            store[request_id] = {
                "unit": unit,
                "task": task,
                "role": "orchestrator",
                "target_role": "executor",
                "agent_config": config,
                "approval_ids": approval_ids,
                "request_id": request_id,
                "status": "启动中",
            }
            save_state_atomic(state_path, state)
            try:
                if task_wt is None:
                    receipt = run_orca([
                        "worktree", "create",
                        "--name", task,
                        "--branch", task,
                        "--base-branch", baseline,
                        "--parent-worktree", f"branch:{unit}",
                        "--json",
                    ], parse_json=True, cwd=root)
                    created = parse_worktree_receipt(
                        receipt, task, baseline, baseline, expected_name=task
                    )
                    worktree_name = created["name"]
                else:
                    worktree_name = task
            except DispatchError:
                release_reservation_locked(state, request_id, "工作区创建失败")
                store[request_id]["status"] = "已释放"
                save_state_atomic(state_path, state)
                raise
            record = state["launch_reservations"][request_id]
            record["expected_head"] = expected_launch_head
            record["launch_args"] = launch_args
            error = _attempt_launch_locked(state, state_path, root, request_id)
            if record.get("entity_bound"):
                store[request_id].update({
                    "status": "已启动", "handle": record.get("handle"),
                })
            else:
                store[request_id]["status"] = record.get("status")
            save_state_atomic(state_path, state)
            if error:
                fail(error)
            handle = record["handle"]
            count = state["tasks"][task]["executor_dispatch_count"] - 1
    return {
        "command": "task",
        "task": task,
        "unit": unit,
        "branch": task,
        "worktree": task,
        "doc": f"docs/tasks/{task}.md",
        "baseline": baseline,
        "handle": handle,
        "request_id": request_id,
        "dispatch_count": count + 1,
        "approval_ids": approval_ids,
        "state": str(state_path),
    }


def dispatch_rebase(args):
    root = git_root()
    branch = ensure_clean_dispatch(root)
    raw_name = args.name
    validate_primary_key(raw_name)
    if raw_name.endswith("-rebase"):
        unit = raw_name[:-len("-rebase")]
        validate_primary_key(unit)
    else:
        unit = raw_name
    task = f"{unit}-rebase"
    if branch != unit:
        fail(f"rebase 子命令必须在 Unit 工作区执行：当前分支 {branch}，应为 {unit}。")
    info = parse_doc_basic(root, "task", task)
    if info["status"] != "进行中":
        fail(f"rebase 任务状态必须为 进行中，当前为 {info['status']}。")
    if info["unit"] != unit:
        fail(f"rebase 任务所属 Unit 不符：文档写 {info['unit']}，应为 {unit}。")
    baseline = worktree_head(root)
    channel = load_approval_channel()
    task_map = task_map_for_dispatch(
        root, unit, required=channel["effective_mode"] == "refuse"
    )
    map_issues = validate_task_against_map(
        root, unit, task, info["lines"], task_map
    )
    map_payload = map_approval_payload(root, unit, task_map) if task_map else None
    if map_issues and channel["effective_mode"] != "refuse":
        warn(
            f"任务 {task} 未匹配 task map（{'；'.join(map_issues)}）；"
            "图批准不可用，本次仅告警并继续合法派工。"
        )
    payload = {
        "repo": repo_identity(root),
        "unit": unit,
        "task": task,
        "unit_scope_digest": unit_scope_digest(root, unit),
        "task_map_digest": task_map["digest"] if task_map else None,
    }
    config = role_launch_config(
        "executor", unit=unit, doc_rel=f"docs/tasks/{task}.md", worktree=unit
    )
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    requested_id = getattr(args, "request_id", None)
    reconcile_stale_launches_if_needed(root, state_path)
    with state_lock(state_path):
        state = load_state(state_path)
        if requested_id and requested_id in state.get("launch_reservations", {}):
            record = state["launch_reservations"][requested_id]
            if (record.get("unit") != unit
                    or record.get("operation_kind") != "rebase"
                    or record.get("task") != task):
                fail(f"请求 ID {requested_id} 不属于当前 rebase 派发 {task}。")
            if record.get("status") == "已释放":
                fail(f"请求 {requested_id} 已释放，不能复用。")
            error = _attempt_launch_locked(state, state_path, root, requested_id)
            if error:
                save_state_atomic(state_path, state)
                fail(error)
            store = registry_store(state, "task_dispatches")
            if requested_id in store:
                store[requested_id].update({
                    "status": "已启动", "handle": record.get("handle"),
                })
            save_state_atomic(state_path, state)
            request_id = requested_id
            handle = record.get("handle")
            baseline = record.get("baseline") or baseline
        else:
            authorize_session(state, args, "task_dispatch", unit, channel, f"任务派发 {task}")
            request = {
                "operation": "task_dispatch",
                "payload": payload,
                "map_coverable": not map_issues,
            }
            if map_issues:
                request["map_block_reason"] = (
                    "任务不满足 task map：" + "；".join(map_issues)
                )
            approval_ids = authorize_operations(
                state, channel,
                [request],
                f"任务派发 {task}",
                persist_path=state_path,
                map_payload=map_payload,
            )
            request_id = requested_id or registry_request_id(
                state, "task_dispatches", f"task-{task}",
                approval_request_seed(state, approval_ids),
            )
            bind_consumed_approvals_to_request(state, approval_ids, request_id)
            launch_args = launch_args_from_config(config)
            create_reservation_locked(
                state, request_id=request_id, unit=unit, role="executor",
                operation_kind="rebase", launch_kind="agent", launch_args=launch_args,
                approval_ids=approval_ids, task=task, object_kind="task",
                object_name=task, expected_branch=unit, expected_head=baseline,
                baseline=baseline, registry_section="task_dispatches",
                registry_key=request_id,
            )
            store = registry_store(state, "task_dispatches")
            store[request_id] = {
                "unit": unit,
                "task": task,
                "role": "orchestrator",
                "target_role": "executor",
                "agent_config": config,
                "approval_ids": approval_ids,
                "request_id": request_id,
                "status": "启动中",
            }
            save_state_atomic(state_path, state)
            record = state["launch_reservations"][request_id]
            error = _attempt_launch_locked(state, state_path, root, request_id)
            if record.get("entity_bound"):
                store[request_id].update({
                    "status": "已启动", "handle": record.get("handle"),
                })
            else:
                store[request_id]["status"] = record.get("status")
            save_state_atomic(state_path, state)
            if error:
                fail(error)
            handle = record["handle"]
    return {
        "command": "rebase",
        "unit": unit,
        "task": task,
        "branch": unit,
        "worktree": unit,
        "doc": f"docs/tasks/{task}.md",
        "baseline": baseline,
        "handle": handle,
        "request_id": request_id,
        "dispatch_count_written": False,
        "state": str(state_path),
    }


def verify_object_context(args):
    root = git_root()
    kind = args.kind
    name = args.name
    validate_primary_key(name)
    if kind == "task":
        object_root = find_worktree(root, name)
        verify_worktree_branch(object_root, name, f"任务工作区 {name}")
        doc = validate_doc_full(object_root, "task", name)
        unit = doc["unit"]
        unit_root = find_worktree(object_root, unit)
        unit_doc = doc_path_for(unit_root, "unit", unit)
        if not unit_doc.is_file():
            fail(f"所属 Unit 文档不存在：{unit_doc}")
        branch = name
    else:
        object_root = find_worktree(root, name)
        verify_worktree_branch(object_root, name, f"Unit 工作区 {name}")
        doc = validate_doc_full(object_root, "unit", name)
        unit = name
        unit_root = object_root
        branch = name
    return {
        "root": root,
        "kind": kind,
        "name": name,
        "object_root": object_root,
        "unit": unit,
        "unit_root": unit_root,
        "doc": doc,
        "doc_rel": f"docs/{'units' if kind == 'unit' else 'tasks'}/{name}.md",
        "branch": branch,
    }


def verifier_terminal_args(worktree_name, seat, doc_rel, baseline, head, request_id):
    title, command = seat_command(seat, doc_rel, baseline, head)
    return [
        "terminal", "create",
        "--worktree", f"name:{worktree_name}",
        "--title", f"{title} [req:{request_id}]",
        "--command", command,
        "--keep-open",
        "--json",
    ]


def next_attempt_meta(attempts, verify_round, seat):
    same_seat = [a for a in attempts if a.get("席位") == seat]
    attempt_seq = len(same_seat) + 1
    attempt_id = f"attempt-r{verify_round}-{len(attempts) + 1}-{attempt_seq}"
    return attempt_id, attempt_seq


def _attempt_result(state, request_id):
    record = state.get("launch_reservations", {}).get(request_id, {})
    key = verify_key(record.get("object_kind"), record.get("object_name"))
    entry = state.get("verify", {}).get(key, {})
    data = entry.get("rounds", {}).get(str(record.get("round")), {})
    attempt = next(
        (a for a in data.get("attempts", [])
         if a.get("attempt_id") == record.get("attempt_id")),
        None,
    )
    return copy.deepcopy(attempt) if attempt is not None else None


def dispatch_verify(args):
    if args.replace and not args.same_round:
        fail("使用 --replace 补位必须显式同时传入 --same-round，不允许静默新开整轮。")
    root = git_root()
    ensure_clean_dispatch(root)
    ctx = verify_object_context(args)
    kind, name = ctx["kind"], ctx["name"]
    doc = ctx["doc"]
    expected_status = "待验证" if kind == "task" else "进行中"
    if doc["status"] != expected_status:
        fail(
            f"{'任务' if kind == 'task' else 'Unit'} 验证要求状态为 {expected_status}，"
            f"当前为 {doc['status']}。"
        )
    if has_record_fields(doc["lines"]):
        fail("文档 §6 仍有旧轮 验证轮次/验证记录；派新轮前必须先清空旧轮 §6 并提交。")
    object_root = ctx["object_root"]
    head = worktree_head(object_root)
    porcelain = "\n".join(porcelain_lines(object_root, exclude_state_dir=False))
    if porcelain.strip():
        dirty = porcelain.splitlines()
        listing = "\n".join(f"  {line}" for line in dirty)
        fail(f"拒绝派验证：对象工作区 {name} 不干净（porcelain 必须为空）：\n{listing}")
    if kind == "task":
        baseline = merge_base(object_root, f"refs/heads/{name}", f"refs/heads/{ctx['unit']}")
    else:
        baseline = merge_base(object_root, f"refs/heads/{name}", "refs/heads/main")
    ensure_ancestor(object_root, baseline, head)
    complexity = doc["complexity"]
    seat_count = expected_seats(complexity)
    executor_family = args.executor_family or EXECUTOR_FAMILY
    channel = load_approval_channel()
    unit_map = task_map_for_dispatch(ctx["unit_root"], ctx["unit"], required=False)
    binding_base = {
        "repo": repo_identity(root),
        "unit": ctx["unit"],
        "unit_scope_digest": unit_scope_digest(ctx["unit_root"], ctx["unit"]),
        "task_map_digest": unit_map["digest"] if unit_map else None,
    }
    map_payload = (
        map_approval_payload(ctx["unit_root"], ctx["unit"], unit_map)
        if unit_map else None
    )
    map_label = f"任务 {name} " if kind == "task" else f"Unit {name} "
    doc_map_issues = document_map_issues(
        doc["lines"], map_label, map_entry_for_object(unit_map, kind, name)
    )
    state_path = resolve_state_path(args.state, unit_name=ctx["unit"], cwd=root)
    requested_id = getattr(args, "request_id", None)
    explicit_seats = list(args.seat or [])

    reconcile_stale_launches_if_needed(root, state_path)
    with state_lock(state_path):
        state = load_state(state_path)
        key = verify_key(kind, name)
        if requested_id and requested_id in state.get("launch_reservations", {}):
            record = state["launch_reservations"][requested_id]
            if (record.get("unit") != ctx["unit"]
                    or record.get("object_kind") != kind
                    or record.get("object_name") != name):
                fail(f"请求 ID {requested_id} 不属于当前验证 {kind}:{name}。")
            if record.get("status") == "已释放":
                fail(f"请求 {requested_id} 已释放，不能复用。")
            error = _attempt_launch_locked(state, state_path, root, requested_id)
            if error:
                save_state_atomic(state_path, state)
                fail(error)
            save_state_atomic(state_path, state)
            verify_round = record.get("round")
            entry = verify_entry(state, key)
            data = round_data(entry, verify_round)
            snapshot = data.get("verify_snapshot", {})
            attempt = _attempt_result(state, requested_id)
            effective = effective_attempts(data)
            return {
                "command": "verify",
                "kind": kind,
                "object": name,
                "unit": ctx["unit"],
                "doc": ctx["doc_rel"],
                "worktree": name if kind == "task" else ctx["unit"],
                "baseline": record.get("baseline"),
                "snapshot_head": snapshot.get("head"),
                "porcelain": snapshot.get("porcelain", ""),
                "verify_round": verify_round,
                "round_incremented": False,
                "same_round": True,
                "attempts": [attempt] if attempt else [],
                "effective_seats": [a["席位"] for a in effective],
                "degradation_combo": False,
                "降级组合": "否（复用同一请求）",
                "approval_ids": record.get("approval_ids", []),
                "request_id": requested_id,
                "state": str(state_path),
            }

        authorize_session(
            state, args, "verify_attempt", ctx["unit"], channel,
            f"验证 {kind}:{name}",
        )

        if args.same_round:
            entry = verify_entry(state, key)
            if not isinstance(entry.get("verify_round"), int):
                fail("state 当前没有有效 verify_round，不能同轮补位。")
            data = round_data(entry)
            old_snapshot = data["verify_snapshot"]
            if old_snapshot.get("head") != head:
                fail(
                    "快照失效：对象工作区当前 HEAD 与当前轮验证快照 HEAD 不一致，"
                    f"当前 {head}，快照 {old_snapshot.get('head')}；补位必须同轮同快照。"
                )
            current_porcelain = "\n".join(porcelain_lines(object_root, exclude_state_dir=False))
            if current_porcelain != old_snapshot.get("porcelain", ""):
                fail(
                    "快照失效：对象工作区当前 porcelain 与当前轮验证快照不一致；"
                    "补位必须同轮同快照。"
                )
            eff_before = effective_attempts(data)
            verify_round = entry["verify_round"]
            payload_base = {
                **binding_base,
                "object_kind": kind,
                "object": name,
                "baseline": baseline,
                "candidate": head,
                "round": verify_round,
            }
            if args.replace:
                if args.replace not in schema.SEATS:
                    fail(f"非法被补位席位：{args.replace}")
                seat_attempts = [
                    a for a in data.get("attempts", [])
                    if a.get("席位") == args.replace
                ]
                if not seat_attempts:
                    fail(f"当前轮没有席位 {args.replace} 的尝试，无需补位。")
                original = seat_attempts[-1]
                original_id = original.get("attempt_id") or (
                    f"legacy-r{original.get('轮次')}-{original.get('席位')}"
                )
                group = original.get("竞争组") or original.get("attempt_id")
                accepted_group = [
                    r for r in state.get("accepted_results", {}).values()
                    if isinstance(r, dict)
                    and r.get("object_kind") == kind
                    and r.get("object") == name
                    and r.get("round") == verify_round
                    and r.get("competition_group") == group
                ]
                valid_drafts = [
                    d for d in state.get("final_drafts", {}).values()
                    if isinstance(d, dict) and d.get("valid")
                    and any(
                        a.get("attempt_id") == d.get("attempt_id")
                        and (a.get("竞争组") or a.get("attempt_id")) == group
                        for a in data.get("attempts", [])
                    )
                ]
                if accepted_group or valid_drafts or original.get("终稿ID"):
                    invalidate_pending_requests(
                        state,
                        reason="补位前已收到合格原席终稿，旧请求失效",
                        related_attempt_id=original_id,
                        operations=("replacement", "degradation"),
                    )
                    save_state_atomic(state_path, state)
                    fail(
                        f"补位前已收到合格原席终稿（尝试 {original_id}），"
                        "旧补位请求失效，拒绝再启动补位。"
                    )
                replaced_targets = [
                    a for a in eff_before if a.get("席位") == args.replace
                ]
                other_effective = [
                    a for a in eff_before if a.get("席位") != args.replace
                ]
                target_seat = derive_next_replacement_seat(
                    data, args.replace, other_effective, complexity
                )
                if explicit_seats:
                    requested = validate_seat_strings(
                        explicit_seats, complexity, require_count=False
                    )
                    if len(requested) != 1:
                        fail("补位一次只允许指定一个新目标席位。")
                    if requested[0] != target_seat:
                        fail(
                            f"补位目标席位由脚本按 SEATS 顺位推导为 {target_seat}，"
                            f"拒绝指定 {requested[0]}。"
                        )
                seats = [target_seat]
                final_seats = [a["席位"] for a in other_effective] + seats
                if len(final_seats) != seat_count:
                    fail(
                        f"补位后生效席位为 {len(final_seats)} 个，"
                        f"复杂机制={complexity} 需要 {seat_count} 个。"
                    )
                validate_seat_strings(final_seats, complexity, require_count=True)
                _, degraded_text = degradation_info(final_seats, executor_family)
                reason_text = (args.replace_reason or "").strip()
                if not reason_text:
                    if channel["effective_mode"] == "refuse":
                        fail("补位必须提供 --replace-reason，作为批准绑定的补位原因。")
                    reason_text = "未提供"
                requests = [{
                    "operation": "replacement",
                    "payload": {
                        **payload_base,
                        "original_attempt_id": original_id,
                        "reason": reason_text,
                        "target_seat": target_seat,
                    },
                    "related_attempt_id": original_id,
                }]
                degraded_new = [
                    s for s in seats
                    if schema.MODEL_FAMILY[s] == executor_family
                ]
                if degraded_new:
                    deg_payload = {
                        **payload_base,
                        "seats": sorted(degraded_new),
                    }
                    if len(degraded_new) == 1:
                        deg_payload["target_seat"] = degraded_new[0]
                    requests.append({
                        "operation": "degradation",
                        "payload": deg_payload,
                        "related_attempt_id": original_id,
                    })
                approval_ids = authorize_operations(
                    state, channel, requests, f"同轮验证 {kind}:{name}",
                    persist_path=state_path,
                    map_payload=map_payload,
                )
                target_group = group
                fill_worktree = name if kind == "task" else ctx["unit"]
                attempts = data["attempts"]
                same_seat = [a for a in attempts if a.get("席位") == target_seat]
                attempt_seq = len(same_seat) + 1
                attempt_id = (
                    f"attempt-{kind}-{name}-r{verify_round}-"
                    f"{len(attempts) + 1}-{attempt_seq}"
                )
                request_id = (
                    requested_id or (
                        approval_request_seed(state, approval_ids)
                    ) or unique_reservation_id(
                        state, f"{ctx['unit']}:{kind}:{name}:{attempt_id}"
                    )
                )
                if request_id in state.get("launch_reservations", {}):
                    request_id = unique_reservation_id(state, request_id)
                launch_args = verifier_terminal_args(
                    fill_worktree, target_seat, ctx["doc_rel"], baseline, head, request_id
                )
                create_reservation_locked(
                    state, request_id=request_id, unit=ctx["unit"], role="verifier",
                    operation_kind="replacement", launch_kind="terminal",
                    launch_args=launch_args, approval_ids=approval_ids,
                    object_kind=kind, object_name=name, round_no=verify_round,
                    seat=target_seat, attempt_id=attempt_id, attempt_seq=attempt_seq,
                    competition_group=target_group or attempt_id,
                    expected_head=head, baseline=baseline, supersede=False,
                )
                bind_consumed_approvals_to_request(state, approval_ids, request_id)
                save_state_atomic(state_path, state)
                error = _attempt_launch_locked(state, state_path, root, request_id)
                record = state["launch_reservations"][request_id]
                if record.get("entity_bound"):
                    attempt = _attempt_result(state, request_id)
                else:
                    attempt = None
                save_state_atomic(state_path, state)
                if error:
                    raise DispatchError(error)
                return {
                    "command": "verify",
                    "kind": kind,
                    "object": name,
                    "unit": ctx["unit"],
                    "doc": ctx["doc_rel"],
                    "worktree": fill_worktree,
                    "baseline": baseline,
                    "snapshot_head": old_snapshot["head"],
                    "porcelain": old_snapshot.get("porcelain", ""),
                    "verify_round": verify_round,
                    "round_incremented": False,
                    "same_round": True,
                    "attempts": [attempt] if attempt else [],
                    "effective_seats": final_seats,
                    "degradation_combo": any(
                        schema.MODEL_FAMILY[s] == executor_family for s in final_seats
                    ),
                    "降级组合": degraded_text,
                    "approval_ids": approval_ids,
                    "replaced_attempt_id": original_id,
                    "derived_target_seat": target_seat,
                    "request_id": request_id,
                    "state": str(state_path),
                }

            if len(eff_before) >= seat_count:
                fail(
                    f"当前轮已有 {len(eff_before)} 个生效席位；补位请用 --replace <失败席位> "
                    "明确同轮替换。"
                )
            if explicit_seats:
                seats = validate_seat_strings(
                    explicit_seats, complexity, require_count=False
                )
            else:
                attempted = _round_attempt_seats(data)
                other_families = {
                    schema.MODEL_FAMILY[a["席位"]] for a in eff_before
                }
                seats = []
                wanted = seat_count - len(eff_before)
                for seat in schema.SEATS:
                    if seat in attempted:
                        continue
                    family = schema.MODEL_FAMILY[seat]
                    if family in other_families:
                        continue
                    if any(schema.MODEL_FAMILY[s] == family for s in seats):
                        continue
                    seats.append(seat)
                    if len(seats) == wanted:
                        break
                if len(seats) != wanted:
                    fail("按 SEATS 顺位找不到满足家族约束的同轮合法席位。")
            for seat in seats:
                if any(a.get("席位") == seat for a in eff_before):
                    fail(f"席位 {seat} 已在当前轮生效，不能重复追加。")
            final_seats = [a["席位"] for a in eff_before] + seats
            if len(final_seats) > seat_count:
                fail(f"当前轮生效席位将超过 {seat_count} 个，拒绝补位。")
            validate_seat_strings(final_seats, complexity, require_count=True)
            _, degraded_text = degradation_info(final_seats, executor_family)
            requests = [{
                "operation": "verify_attempt",
                "payload": {**payload_base, "seats": sorted(seats)},
                "map_coverable": False,
            }]
            coverable, cover_reason = verify_map_coverage(
                unit_map, kind, name, doc_map_issues, seats, verify_round
            )
            requests[0]["map_coverable"] = coverable
            if not coverable and cover_reason:
                requests[0]["map_block_reason"] = cover_reason
            degraded_new = [
                s for s in seats
                if schema.MODEL_FAMILY[s] == executor_family
            ]
            if degraded_new:
                deg_payload = {
                    **payload_base,
                    "seats": sorted(degraded_new),
                }
                if len(degraded_new) == 1:
                    deg_payload["target_seat"] = degraded_new[0]
                requests.append({
                    "operation": "degradation",
                    "payload": deg_payload,
                })
            approval_ids = authorize_operations(
                state, channel, requests, f"同轮验证 {kind}:{name}",
                persist_path=state_path,
                map_payload=map_payload,
            )
            attempts = data["attempts"]
            fill_worktree = name if kind == "task" else ctx["unit"]
            planned = []
            for idx, seat in enumerate(seats):
                same_seat = [a for a in attempts if a.get("席位") == seat]
                attempt_seq = len(same_seat) + 1
                attempt_id = (
                    f"attempt-{kind}-{name}-r{verify_round}-"
                    f"{len(attempts) + idx + 1}-{attempt_seq}"
                )
                default_request_id = unique_reservation_id(
                    state,
                    (approval_request_seed(state, approval_ids) if idx == 0 else None)
                    or f"{ctx['unit']}:{kind}:{name}:{attempt_id}",
                )
                request_id = (
                    requested_id if (requested_id and len(seats) == 1)
                    else default_request_id
                )
                if request_id in state.get("launch_reservations", {}):
                    request_id = default_request_id
                launch_args = verifier_terminal_args(
                    fill_worktree, seat, ctx["doc_rel"], baseline, head, request_id
                )
                create_reservation_locked(
                    state, request_id=request_id, unit=ctx["unit"], role="verifier",
                    operation_kind="verify", launch_kind="terminal",
                    launch_args=launch_args, approval_ids=approval_ids,
                    object_kind=kind, object_name=name, round_no=verify_round,
                    seat=seat, attempt_id=attempt_id, attempt_seq=attempt_seq,
                    competition_group=attempt_id, expected_head=head,
                    baseline=baseline, supersede=False,
                )
                planned.append((request_id, seat, attempt_id))
            if planned:
                bind_consumed_approvals_to_request(
                    state, approval_ids, planned[0][0]
                )
            save_state_atomic(state_path, state)
            new_attempts = []
            for idx, (request_id, seat, attempt_id) in enumerate(planned):
                error = _attempt_launch_locked(state, state_path, root, request_id)
                record = state["launch_reservations"][request_id]
                if record.get("entity_bound"):
                    attempt = _attempt_result(state, request_id)
                    new_attempts.append(attempt)
                save_state_atomic(state_path, state)
                if error:
                    if new_attempts:
                        fail(
                            f"补位第 {idx + 1} 席 {seat} 创建验证终端失败：{error}；"
                            "此前已创建的尝试与 handle 已逐席落盘保留。"
                        )
                    raise DispatchError(error)
            effective = effective_attempts(round_data(entry, verify_round))
            return {
                "command": "verify",
                "kind": kind,
                "object": name,
                "unit": ctx["unit"],
                "doc": ctx["doc_rel"],
                "worktree": fill_worktree,
                "baseline": baseline,
                "snapshot_head": old_snapshot["head"],
                "porcelain": old_snapshot.get("porcelain", ""),
                "verify_round": verify_round,
                "round_incremented": False,
                "same_round": True,
                "attempts": new_attempts,
                "effective_seats": [a["席位"] for a in effective],
                "degradation_combo": any(
                    schema.MODEL_FAMILY[s] == executor_family for s in final_seats
                ),
                "降级组合": degraded_text,
                "approval_ids": approval_ids,
                "request_id": planned[0][0] if planned else None,
                "state": str(state_path),
            }

        auto_mode = not explicit_seats
        if explicit_seats:
            seats = validate_seat_strings(
                explicit_seats, complexity, require_count=True
            )
        else:
            seats = derive_initial_seats(complexity)
        old_round = state.get("verify", {}).get(key, {}).get("verify_round", 0)
        if not isinstance(old_round, int) or old_round < 0:
            fail(f"state 中 {key} 的 verify_round 非法：{old_round!r}")
        verify_round = old_round + 1
        worktree_name = name if kind == "task" else ctx["unit"]
        entry = None
        skipped_seats = []
        while True:
            _, degraded_text = degradation_info(seats, executor_family)
            payload_base = {
                **binding_base,
                "object_kind": kind,
                "object": name,
                "baseline": baseline,
                "candidate": head,
            }
            requests = [{
                "operation": "verify_attempt",
                "payload": {**payload_base, "seats": sorted(seats)},
                "map_coverable": False,
            }]
            coverable, cover_reason = verify_map_coverage(
                unit_map, kind, name, doc_map_issues, seats, verify_round
            )
            requests[0]["map_coverable"] = coverable
            if not coverable and cover_reason:
                requests[0]["map_block_reason"] = cover_reason
            degraded_new = [
                s for s in seats
                if schema.MODEL_FAMILY[s] == executor_family
            ]
            if degraded_new:
                deg_payload = {
                    **payload_base,
                    "seats": sorted(degraded_new),
                }
                if len(degraded_new) == 1:
                    deg_payload["target_seat"] = degraded_new[0]
                requests.append({
                    "operation": "degradation",
                    "payload": deg_payload,
                })
            approval_ids = authorize_operations(
                state, channel, requests, f"派验证 {kind}:{name}",
                persist_path=state_path,
                map_payload=map_payload,
            )
            if entry is None:
                entry = verify_entry(state, key, create=True)
                entry["verify_round"] = verify_round
                round_entry = {
                    "verify_snapshot": {"head": head, "porcelain": porcelain},
                    "attempts": [],
                }
                entry.setdefault("rounds", {})[str(verify_round)] = round_entry
            attempts = round_data(entry, verify_round)["attempts"]
            planned = []
            for idx, seat in enumerate(seats):
                same_seat = [a for a in attempts if a.get("席位") == seat]
                attempt_seq = len(same_seat) + 1
                attempt_id = (
                    f"attempt-{kind}-{name}-r{verify_round}-"
                    f"{len(attempts) + idx + 1}-{attempt_seq}"
                )
                default_request_id = unique_reservation_id(
                    state,
                    (approval_request_seed(state, approval_ids) if idx == 0 else None)
                    or f"{ctx['unit']}:{kind}:{name}:{attempt_id}",
                )
                request_id = (
                    requested_id if (requested_id and len(seats) == 1)
                    else default_request_id
                )
                if request_id in state.get("launch_reservations", {}):
                    request_id = default_request_id
                launch_args = verifier_terminal_args(
                    worktree_name, seat, ctx["doc_rel"], baseline, head, request_id
                )
                create_reservation_locked(
                    state, request_id=request_id, unit=ctx["unit"], role="verifier",
                    operation_kind="verify", launch_kind="terminal",
                    launch_args=launch_args, approval_ids=approval_ids,
                    object_kind=kind, object_name=name, round_no=verify_round,
                    seat=seat, attempt_id=attempt_id, attempt_seq=attempt_seq,
                    competition_group=attempt_id, expected_head=head,
                    baseline=baseline, supersede=True,
                )
                planned.append((request_id, seat, attempt_id))
            if planned:
                bind_consumed_approvals_to_request(
                    state, approval_ids, planned[0][0]
                )
            save_state_atomic(state_path, state)
            launched_attempts = []
            failed_launch = None
            error = None
            for idx, (request_id, seat, attempt_id) in enumerate(planned):
                error = _attempt_launch_locked(state, state_path, root, request_id)
                record = state["launch_reservations"][request_id]
                if record.get("entity_bound"):
                    attempt = _attempt_result(state, request_id)
                    launched_attempts.append(attempt)
                save_state_atomic(state_path, state)
                if error:
                    if record.get("status") == "已释放":
                        failed_launch = {
                            "seat": seat,
                            "attempt_id": attempt_id,
                            "reason": record.get("last_error") or error,
                        }
                    if launched_attempts:
                        fail(
                            f"派验证第 {idx + 1} 席 {seat} 创建验证终端失败：{error}；"
                            "此前已创建的尝试与 handle 已逐席落盘保留。"
                        )
                    break
            if error:
                if auto_mode and seat_count == 1 and not launched_attempts and failed_launch:
                    skipped_seats.append(failed_launch)
                    current_data = round_data(entry, verify_round)
                    try:
                        seats = derive_initial_seats(
                            complexity,
                            same_round_seats=_round_attempt_seats(current_data),
                        )
                    except DispatchError as exc:
                        save_state_atomic(state_path, state)
                        raise DispatchError(
                            f"{error}；且无下一合法席位：{exc}"
                        )
                    continue
                raise DispatchError(error)
            return {
                "command": "verify",
                "kind": kind,
                "object": name,
                "unit": ctx["unit"],
                "doc": ctx["doc_rel"],
                "worktree": worktree_name,
                "baseline": baseline,
                "snapshot_head": head,
                "porcelain": porcelain,
                "verify_round": verify_round,
                "round_incremented": True,
                "same_round": False,
                "attempts": launched_attempts,
                "effective_seats": seats,
                "degradation_combo": any(
                    schema.MODEL_FAMILY[s] == executor_family for s in seats
                ),
                "降级组合": degraded_text,
                "approval_ids": approval_ids,
                "request_id": planned[0][0] if planned else None,
                "skipped_seats": skipped_seats,
                "state": str(state_path),
            }


def _pid_alive(pid):
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:  # silent-ok: /proc probe proves process is gone
        return False
    except PermissionError:  # silent-ok: process exists but belongs to another UID
        return True


def iter_round_attempts(state):
    for key, entry in state.get("verify", {}).items():
        if not isinstance(entry, dict):
            continue
        verify_round = entry.get("verify_round")
        if not isinstance(verify_round, int) or verify_round < 1:
            continue
        data = entry.get("rounds", {}).get(str(verify_round))
        if not isinstance(data, dict):
            continue
        for attempt in data.get("attempts", []):
            if isinstance(attempt, dict):
                yield key, entry, data, attempt


def find_attempt_by_id(state, attempt_id):
    for key, entry in state.get("verify", {}).items():
        if not isinstance(entry, dict):
            continue
        current_round = entry.get("verify_round")
        for round_key, data in entry.get("rounds", {}).items():
            if not isinstance(data, dict):
                continue
            for attempt in data.get("attempts", []):
                if isinstance(attempt, dict) and attempt.get("attempt_id") == attempt_id:
                    try:
                        round_no = int(round_key)
                    except (TypeError, ValueError):
                        round_no = None
                    return {
                        "key": key,
                        "entry": entry,
                        "data": data,
                        "attempt": attempt,
                        "round": round_no,
                        "current": round_no == current_round,
                    }
    return None


def append_observation_locked(
    state, event_type, *, attempt_id=None, request_id=None, handle=None,
    details=None, at=None,
):
    observations = state.setdefault("observations", [])
    for existing in observations:
        if (existing.get("类型") == event_type
                and existing.get("attempt_id") == attempt_id
                and existing.get("request_id") == request_id
                and existing.get("handle") == handle):
            return None
    observation = {
        "id": f"obs-{len(observations) + 1}",
        "类型": event_type,
        "attempt_id": attempt_id,
        "request_id": request_id,
        "handle": handle,
        "at": at if at is not None else now_ts(),
    }
    if details is not None:
        observation["details"] = details
    observations.append(observation)
    return observation


def create_cancel_locked(
    state, attempt, reason, *, handle=None, request_id=None, at=None,
):
    cancels = state.setdefault("cancel_requests", {})
    existing_id = attempt.get("取消请求ID")
    if existing_id and existing_id in cancels:
        existing = cancels[existing_id]
        if existing.get("status") != "已确认":
            return existing
    seq = len(cancels) + 1
    while f"cancel-{attempt.get('attempt_id')}-{seq}" in cancels:
        seq += 1
    cancel_id = f"cancel-{attempt.get('attempt_id')}-{seq}"
    record = {
        "cancel_id": cancel_id,
        "attempt_id": attempt.get("attempt_id"),
        "request_id": request_id or attempt.get("request_id"),
        "handle": handle or attempt.get("terminal_handle"),
        "run_id": attempt.get("run_id"),
        "reason": reason,
        "status": "待发送",
        "created_at": at if at is not None else now_ts(),
        "attempted_at": None,
        "last_error": None,
    }
    cancels[cancel_id] = record
    attempt["取消请求ID"] = cancel_id
    attempt["停止状态"] = "待确认"
    return record


def apply_deadlines_locked(state, now=None):
    now_value = now if now is not None else now_ts()
    expired = []
    touched = {}
    for key, entry, data, attempt in list(iter_round_attempts(state)):
        if attempt.get("是否生效") != "是":
            continue
        if attempt.get("状态") in (
            "作废", "失败", "已撤销", "超时", "已取消", "已完成", "有效",
        ):
            continue
        deadline = attempt.get("deadline_at")
        if not isinstance(deadline, (int, float)) or now_value < deadline:
            continue
        attempt["是否生效"] = "否"
        attempt["状态"] = "超时"
        attempt["资格撤销原因"] = "硬截止到期"
        attempt["席位失败原因"] = "硬截止到期"
        attempt["资格撤销时间"] = now_value
        cancel = create_cancel_locked(
            state, attempt, "timeout",
            handle=attempt.get("terminal_handle"),
            request_id=attempt.get("request_id"), at=now_value,
        )
        expired.append({
            "attempt_id": attempt.get("attempt_id"),
            "seat": attempt.get("席位"),
            "deadline_at": deadline,
            "cancel_id": cancel["cancel_id"],
        })
        touched[key] = entry
    for entry in touched.values():
        sync_current_verify(entry)
    return expired


def _looks_closed_only(entry):
    if not isinstance(entry, dict):
        return False
    for mapping in _flatten_objects(entry):
        for key, value in mapping.items():
            key_lower = str(key).lower()
            if key_lower in ("ptyclosed", "pty_closed", "pty_closed_at"):
                if value is True or (isinstance(value, str) and value.strip()):
                    return True
            if key_lower in ("state", "status") and isinstance(value, str):
                if value.lower() in ("pty_closed", "ptyclosed", "closed"):
                    return True
    return False


def _looks_exited_without_final(entry):
    if not isinstance(entry, dict):
        return False, None
    detail = {}
    for mapping in _flatten_objects(entry):
        for key, value in mapping.items():
            key_lower = str(key).lower()
            if key_lower in ("exitcode", "exit_code") and value is not None:
                detail["exit_code"] = value
            if key_lower in ("exited", "is_exited") and value is True:
                detail["exited"] = True
            if key_lower in ("state", "status") and isinstance(value, str):
                if value.lower() in ("exited", "terminated", "dead"):
                    detail["status"] = value
    return bool(detail), detail


def _stop_confirmation_from_receipt(receipt, handle):
    if not isinstance(receipt, dict):
        return False, "停止回执不是 JSON object"
    receipt_terminal = receipt_field(receipt, (
        "terminal", "handle", "terminal_handle", "terminalHandle",
    ))
    if receipt_terminal and receipt_terminal != handle:
        return False, f"停止回执 handle 不符：{receipt_terminal} != {handle}"
    confirmed = False
    for mapping in _flatten_objects(receipt):
        for key, value in mapping.items():
            key_lower = str(key).lower()
            if key_lower in (
                "stopped", "stopconfirmed", "stop_confirmed", "terminated", "exited",
            ) and value is True:
                confirmed = True
            if key_lower in ("exitcode", "exit_code") and isinstance(value, int):
                confirmed = True
            if key_lower in ("status", "state") and isinstance(value, str):
                if value.lower() in ("stopped", "exited", "terminated", "dead"):
                    confirmed = True
    if not confirmed:
        return False, "回执只显示关闭/PTY 状态，未包含具体运行停止确认"
    return True, None


def _process_cancel_id(state_path, root, cancel_id, *, allow_unconfirmed=True):
    with state_lock(state_path):
        state = load_state(state_path)
        cancel = state.get("cancel_requests", {}).get(cancel_id)
        if not isinstance(cancel, dict):
            return {"cancel_id": cancel_id, "status": "缺少记录"}
        if cancel.get("status") == "已确认":
            return {
                "cancel_id": cancel_id,
                "status": "已确认",
                "confirmed": True,
                "attempt_id": cancel.get("attempt_id"),
                "handle": cancel.get("handle"),
            }
        if cancel.get("status") == "未证实" and not allow_unconfirmed:
            return {
                "cancel_id": cancel_id,
                "status": "未证实",
                "confirmed": False,
                "attempt_id": cancel.get("attempt_id"),
                "handle": cancel.get("handle"),
                "last_error": cancel.get("last_error"),
            }
        cancel["status"] = "发送中"
        cancel["attempted_at"] = now_ts()
        handle = cancel.get("handle")
        save_state_atomic(state_path, state)
    receipt = None
    error = None
    confirmed = False
    try:
        receipt = run_orca([
            "terminal", "close", "--terminal", handle, "--json",
        ], parse_json=True, cwd=root)
        confirmed, reason = _stop_confirmation_from_receipt(receipt, handle)
        if not confirmed:
            error = reason
    except DispatchError as exc:
        error = str(exc)
    with state_lock(state_path):
        state = load_state(state_path)
        cancel = state.get("cancel_requests", {}).get(cancel_id)
        if not isinstance(cancel, dict):
            return {"cancel_id": cancel_id, "status": "缺少记录"}
        at = now_ts()
        attempt_ctx = find_attempt_by_id(state, cancel.get("attempt_id"))
        attempt = attempt_ctx["attempt"] if attempt_ctx else None
        if confirmed:
            cancel["status"] = "已确认"
            cancel["confirmed_at"] = at
            cancel["last_error"] = None
            state.setdefault("stop_receipts", {})[cancel_id] = {
                "cancel_id": cancel_id,
                "attempt_id": cancel.get("attempt_id"),
                "request_id": cancel.get("request_id"),
                "handle": handle,
                "run_id": cancel.get("run_id"),
                "confirmed": True,
                "receipt": receipt,
                "at": at,
            }
            if attempt is not None:
                attempt["停止状态"] = "已确认"
                if attempt.get("状态") in ("已请求取消", "停止未证实", "运行中"):
                    if attempt.get("是否生效") != "是":
                        attempt["状态"] = "已取消"
                if attempt.get("状态") == "已取消":
                    pass
            request_id = cancel.get("request_id")
            if request_id and request_id in state.get("launch_reservations", {}):
                release_reservation_locked(
                    state, request_id, "运行停止已确认", at=at,
                )
            append_observation_locked(
                state, "run_stopped", attempt_id=cancel.get("attempt_id"),
                request_id=cancel.get("request_id"), handle=handle,
                details={"cancel_id": cancel_id, "receipt": receipt}, at=at,
            )
            if attempt_ctx:
                sync_current_verify(attempt_ctx["entry"])
        else:
            cancel["status"] = "未证实"
            cancel["last_error"] = error
            state.setdefault("stop_receipts", {})[cancel_id] = {
                "cancel_id": cancel_id,
                "attempt_id": cancel.get("attempt_id"),
                "request_id": cancel.get("request_id"),
                "handle": handle,
                "run_id": cancel.get("run_id"),
                "confirmed": False,
                "error": error,
                "receipt": receipt,
                "at": at,
            }
            if attempt is not None:
                attempt["停止状态"] = "未证实"
                if attempt.get("是否生效") != "是" and attempt.get("状态") in (
                    "已请求取消", "运行中",
                ):
                    attempt["状态"] = "停止未证实"
            if attempt_ctx:
                sync_current_verify(attempt_ctx["entry"])
            warn(
                f"停止未证实：取消请求 {cancel_id}（attempt={cancel.get('attempt_id')}，"
                f"handle={handle}）未取得运行停止回执，继续占位并上报：{error}"
            )
        save_state_atomic(state_path, state)
    return {
        "cancel_id": cancel_id,
        "status": cancel.get("status"),
        "confirmed": confirmed,
        "attempt_id": cancel.get("attempt_id"),
        "handle": handle,
        "error": error,
        "receipt": receipt if confirmed else None,
    }


def process_pending_cancels(
    state_path, root, *, only=None, retry_unconfirmed=False,
):
    if only is not None:
        target_ids = list(only)
    else:
        with state_lock(state_path):
            state = load_state(state_path)
            target_ids = []
            for cancel_id, cancel in state.get("cancel_requests", {}).items():
                if cancel.get("status") in ("待发送", "发送中"):
                    target_ids.append(cancel_id)
                elif retry_unconfirmed and cancel.get("status") == "未证实":
                    target_ids.append(cancel_id)
    results = []
    for cancel_id in target_ids:
        results.append(_process_cancel_id(state_path, root, cancel_id))
    return results


def enforce_deadlines(state_path, root, *, now=None):
    with state_lock(state_path):
        state = load_state(state_path)
        expired = apply_deadlines_locked(state, now)
        if expired:
            save_state_atomic(state_path, state)
    results = []
    if expired:
        results = process_pending_cancels(
            state_path, root, only=[e["cancel_id"] for e in expired],
        )
    return expired, results


def _collect_orca_handles(root):
    handles = {}
    for args, key in (
        (["agent", "list", "--json"], "agents"),
        (["terminal", "list", "--json"], "terminals"),
    ):
        try:
            receipt = run_orca(args, parse_json=True, cwd=root)
        except DispatchError:  # silent-ok: optional list query; absence handled as missing handle
            continue
        for entry in _receipt_entries(receipt):
            handle = receipt_field(entry, (
                "handle", "terminal_handle", "terminalHandle", "session_handle",
                "agent_handle", "orca_session_id", "orcaSessionId", "terminal",
            ))
            if handle:
                handles[handle] = entry
    return handles


def reconcile_state(root, state_path, *, request_id=None, retry_unconfirmed=True):
    now_value = now_ts()
    launch_results = []
    with state_lock(state_path):
        state = load_state(state_path)
        expired = apply_deadlines_locked(state, now_value)
        pending = []
        if request_id:
            record = state.get("launch_reservations", {}).get(request_id)
            if not isinstance(record, dict):
                fail(f"state 中没有启动预留 {request_id}。")
            if not record.get("entity_bound"):
                if record.get("status") == "已释放":
                    fail(f"请求 {request_id} 已释放，不能对账重试。")
                if record.get("status") == "预留":
                    record["status"] = "待对账"
                pending.append(request_id)
        else:
            for rid, record in state.get("launch_reservations", {}).items():
                if not isinstance(record, dict) or record.get("entity_bound"):
                    continue
                status = record.get("status")
                if status in ("回执丢失", "待对账"):
                    pending.append(rid)
                elif status == "预留" and not _pid_alive(record.get("owner_pid")):
                    record["status"] = "待对账"
                    pending.append(rid)
        if expired or pending:
            save_state_atomic(state_path, state)
    for rid in pending:
        with state_lock(state_path):
            state = load_state(state_path)
            if not state.get("launch_reservations", {}).get(rid):
                continue
            record = state["launch_reservations"][rid]
            if record.get("entity_bound"):
                continue
            if record.get("status") == "预留":
                record["status"] = "待对账"
            error = _attempt_launch_locked(
                state, state_path, root, rid, reconcile_only=True,
            )
            save_state_atomic(state_path, state)
            launch_results.append({
                "request_id": rid,
                "status": record.get("status"),
                "entity_bound": record.get("entity_bound"),
                "handle": record.get("handle"),
                "error": error,
            })
    cancel_results = process_pending_cancels(
        state_path, root, retry_unconfirmed=retry_unconfirmed,
    )
    added_observations = []
    if not request_id:
        handles = _collect_orca_handles(root)
        with state_lock(state_path):
            state = load_state(state_path)
            for rid, record in state.get("launch_reservations", {}).items():
                if not isinstance(record, dict) or not record.get("handle"):
                    continue
                if not reservation_is_active(record):
                    continue
                handle = record["handle"]
                entry = handles.get(handle)
                if entry is None:
                    obs = append_observation_locked(
                        state, "handle_missing", attempt_id=record.get("attempt_id"),
                        request_id=rid, handle=handle,
                        details={"说明": "老 handle 在 Orca 终端列表中消失"},
                        at=now_value,
                    )
                    if obs:
                        added_observations.append(obs)
                elif _looks_closed_only(entry):
                    obs = append_observation_locked(
                        state, "pty_closed", attempt_id=record.get("attempt_id"),
                        request_id=rid, handle=handle,
                        details={"说明": "PTY 已关闭，但未取得具体运行停止回执"},
                        at=now_value,
                    )
                    if obs:
                        added_observations.append(obs)
                else:
                    exited, exit_detail = _looks_exited_without_final(entry)
                    if exited:
                        attempt_id = record.get("attempt_id")
                        accepted = any(
                            isinstance(r, dict)
                            and r.get("attempt_id") == attempt_id
                            for r in state.get("accepted_results", {}).values()
                        )
                        draft = state.get("final_drafts", {}).get(
                            f"draft-{attempt_id}"
                        )
                        try:
                            attempt_ctx = find_attempt_by_id(state, attempt_id)
                        except DispatchError:
                            attempt_ctx = None
                        if (attempt_ctx and attempt_ctx["current"] and not accepted
                                and not (isinstance(draft, dict) and draft.get("valid"))):
                            attempt = attempt_ctx["attempt"]
                            handled = False
                            if str(attempt.get("席位") or "") in PRINT_MODE_SEATS:
                                output_text = None
                                try:
                                    read_receipt = run_orca(
                                        ["terminal", "read", "--terminal", handle,
                                         "--limit", "1000", "--json"],
                                        parse_json=True, cwd=root,
                                    )
                                    output_text = _terminal_text(
                                        _terminal_payload(read_receipt)
                                    ) or _terminal_text(read_receipt)
                                except DispatchError:
                                    output_text = None
                                if _terminal_output_has_final_result(output_text):
                                    handled = True
                                else:
                                    reason = _print_harness_terminal_failure_reason(
                                        output_text, exit_detail,
                                    )
                                    if reason:
                                        obs = _mark_attempt_seat_failure(
                                            state, attempt, reason,
                                            entry=attempt_ctx["entry"],
                                            event_type="seat_failed",
                                            at=now_value,
                                        )
                                        if obs:
                                            added_observations.append(obs)
                                        handled = True
                            if not handled:
                                if attempt.get("状态") not in (
                                    "已完成", "已撤销", "已取消", "超时", "退出无终稿"
                                ):
                                    reason = "进程退出但未收取最终事件"
                                    attempt["状态"] = "退出无终稿"
                                    attempt["是否生效"] = "否"
                                    attempt["资格撤销原因"] = reason
                                    attempt["席位失败原因"] = reason
                                    sync_current_verify(attempt_ctx["entry"])
                                release_reservation_locked(
                                    state, rid, "退出无终稿", at=now_value
                                )
                                obs = append_observation_locked(
                                    state, "exited_without_final", attempt_id=attempt_id,
                                    request_id=rid, handle=handle,
                                    details={
                                        "说明": reason,
                                        **exit_detail,
                                    },
                                    at=now_value,
                                )
                                if obs:
                                    added_observations.append(obs)
            if added_observations:
                save_state_atomic(state_path, state)
    with state_lock(state_path):
        state = load_state(state_path)
        unconfirmed = [
            c for c in state.get("cancel_requests", {}).values()
            if isinstance(c, dict) and c.get("status") != "已确认"
        ]
        pending_launches = [
            rid for rid, r in state.get("launch_reservations", {}).items()
            if isinstance(r, dict) and not r.get("entity_bound")
            and r.get("status") in ("预留", "回执丢失", "待对账")
        ]
        result = {
            "command": "reconcile",
            "state": str(state_path),
            "now": now_value,
            "expired": expired,
            "reconciled_launches": launch_results,
            "cancel_results": cancel_results,
            "observations": added_observations,
            "unconfirmed_stops": unconfirmed,
            "pending_launch_reservations": pending_launches,
            "final_drafts": len(state.get("final_drafts", {})),
            "accepted_results": len(state.get("accepted_results", {})),
        }
        return result


def reconcile_stale_launches_if_needed(root, state_path):
    if not Path(state_path).exists():
        return
    with state_lock(state_path):
        state = load_state(state_path)
        pending = []
        for rid, record in state.get("launch_reservations", {}).items():
            if not isinstance(record, dict) or record.get("entity_bound"):
                continue
            status = record.get("status")
            if status in ("回执丢失", "待对账"):
                pending.append(rid)
            elif status == "预留" and not _pid_alive(record.get("owner_pid")):
                record["status"] = "待对账"
                pending.append(rid)
        if not pending:
            return
        for rid in pending:
            record = state["launch_reservations"][rid]
            error = _attempt_launch_locked(
                state, state_path, root, rid, reconcile_only=True,
            )
            if error:
                warn(f"重启对账未完成请求 {rid}：{error}")
        save_state_atomic(state_path, state)


def cmd_reconcile(args):
    root = git_root()
    state_path = resolve_state_path(args.state, cwd=root)
    return reconcile_state(
        root, state_path, request_id=getattr(args, "request_id", None),
    )


def cmd_cancel(args):
    root = git_root()
    state_path = resolve_state_path(args.state, cwd=root)
    with state_lock(state_path):
        state = load_state(state_path)
        ctx = find_attempt_by_id(state, args.attempt_id)
        if not ctx:
            fail(f"state 中没有验证尝试 {args.attempt_id}。")
        if not ctx["current"]:
            fail(f"验证尝试 {args.attempt_id} 属于旧轮，拒绝取消当前记录。")
        attempt = ctx["attempt"]
        if attempt.get("状态") in ("已完成", "有效", "已取消"):
            fail(f"验证尝试 {args.attempt_id} 已结束（{attempt.get('状态')}），无需取消。")
        reason = (args.reason or "manual").strip() or "manual"
        if attempt.get("是否生效") == "是":
            attempt["是否生效"] = "否"
            attempt["资格撤销原因"] = reason
            attempt["资格撤销时间"] = now_ts()
        attempt["状态"] = "已请求取消"
        cancel = create_cancel_locked(
            state, attempt, reason,
            handle=attempt.get("terminal_handle"),
            request_id=attempt.get("request_id"),
        )
        sync_current_verify(ctx["entry"])
        save_state_atomic(state_path, state)
        cancel_id = cancel["cancel_id"]
    results = process_pending_cancels(
        state_path, root, only=[cancel_id], retry_unconfirmed=True,
    )
    with state_lock(state_path):
        state = load_state(state_path)
        cancel = state.get("cancel_requests", {}).get(cancel_id, {})
        attempt_ctx = find_attempt_by_id(state, args.attempt_id)
        attempt = attempt_ctx["attempt"] if attempt_ctx else {}
        record = state.get("launch_reservations", {}).get(
            attempt.get("request_id") or "", {}
        )
        return {
            "command": "cancel",
            "attempt_id": args.attempt_id,
            "cancel_id": cancel_id,
            "cancel": copy.deepcopy(cancel),
            "stop_status": attempt.get("停止状态"),
            "attempt_status": attempt.get("状态"),
            "occupies": bool(record.get("占用", False)),
            "stop_receipt": copy.deepcopy(
                state.get("stop_receipts", {}).get(cancel_id)
            ),
            "state": str(state_path),
            "result": results[0] if results else None,
        }


class EvidenceGapError(Exception):
    def __init__(self, message, *, missing=None, available=None):
        super().__init__(message)
        self.missing = list(missing or [])
        self.available = available or {}


class SeatFailureError(Exception):
    def __init__(self, message, *, available=None):
        super().__init__(message)
        self.reason = message
        self.available = available or {}


STRUCTURED_OUTPUT_SEATS = {
    "Verifier-B (model-b)",
    "Verifier-A (model-a)",
    "Verifier-D (executor-model)",
}
NON_INTERACTIVE_SEATS = STRUCTURED_OUTPUT_SEATS
# 占位示例：打印模式结构化输出席位（落地时按本机 harness 改 SEAT_COMMANDS）
PRINT_MODE_SEATS = {"Verifier-A (model-a)", "Verifier-D (executor-model)"}
PRINT_HARNESS_QUOTA_MARKERS = (
    "quota", "额度", "余额", "insufficient", "rate limit", "rate_limit",
    "ratelimit", "too many requests", " 429", "429 ", "usage limit",
    "limit reached", "credit", "exceeded",
)
PRINT_HARNESS_STARTUP_MARKERS = (
    "command not found", "no such file", "permission denied", "not installed",
    "failed to start", "cannot execute", "eacces", "enoent", "启动失败",
    "login required", "not logged in", "unauthorized", "authentication",
    "invalid api key", "api key",
)


def _gap_failure_message(gap):
    base = str(gap)
    if not base.startswith("证据缺口"):
        base = "证据缺口：" + base
    rendered = json.dumps(gap.available or {}, ensure_ascii=False, sort_keys=True)
    if len(rendered) > 1200:
        rendered = rendered[:1200] + "…"
    return (
        f"{base}；缺口字段={gap.missing}；可用材料={rendered}"
    )


def _parse_json_object(text):
    if not isinstance(text, str):
        return None
    stripped = text.strip()
    if not stripped:
        return None
    candidates = [stripped]
    lines = [line.strip() for line in stripped.splitlines() if line.strip()]
    if lines:
        candidates.append(lines[-1])
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            parsed = None
        if isinstance(parsed, dict):
            return parsed
    objects = _parse_json_objects(stripped)
    return objects[-1] if objects else None


def _parse_json_objects(text):
    if not isinstance(text, str):
        return []
    decoder = json.JSONDecoder()
    objects = []
    index = 0
    while index < len(text):
        start = text.find("{", index)
        if start < 0:
            break
        try:
            parsed, end = decoder.raw_decode(text, start)
        except json.JSONDecodeError:
            index = start + 1
            continue
        if isinstance(parsed, dict):
            objects.append(parsed)
        index = end
    return objects


def _clip_text(value, limit=300):
    text = " ".join(str(value).split())
    if len(text) > limit:
        text = text[:limit] + "…"
    return text


def _collect_strings(value, out=None):
    if out is None:
        out = []
    if isinstance(value, str):
        if value.strip():
            out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            _collect_strings(item, out)
    elif isinstance(value, list):
        for item in value:
            _collect_strings(item, out)
    return out


def _seat_failure_reason_from_text(text):
    if not isinstance(text, str) or not text.strip():
        return None
    lower = text.lower()
    if any(marker in lower for marker in PRINT_HARNESS_QUOTA_MARKERS):
        return f"打印模式席位额度不足：{_clip_text(text)}"
    if any(marker in lower for marker in PRINT_HARNESS_STARTUP_MARKERS):
        return f"打印模式席位启动失败：{_clip_text(text)}"
    return None


def _print_harness_result_failure_reason(payload):
    pieces = []
    if isinstance(payload, dict):
        for key in ("result", "error", "errors", "errors_info", "message", "terminal_reason"):
            if key in payload:
                _collect_strings(payload[key], pieces)
    text = "；".join(pieces) or json.dumps(payload, ensure_ascii=False) if isinstance(payload, dict) else str(payload)
    lower = text.lower()
    if any(marker in lower for marker in PRINT_HARNESS_QUOTA_MARKERS):
        return f"打印模式席位额度不足：{_clip_text(text)}"
    if any(marker in lower for marker in PRINT_HARNESS_STARTUP_MARKERS):
        return f"打印模式席位启动失败：{_clip_text(text)}"
    return f"打印模式席位执行失败：{_clip_text(text)}"


def _terminal_text(payload):
    if not isinstance(payload, dict):
        return None
    for key in ("output", "text", "stdout"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    for key in ("tail", "lines"):
        value = payload.get(key)
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return "\n".join(value)
    return None


def _registered_launch_expectation(record, attempt):
    seat = attempt.get("席位")
    expected_model = schema.SEAT_MODEL.get(seat)
    if not expected_model:
        raise EvidenceGapError(
            f"席位 {seat!r} 没有规范模型映射。",
            missing=["actual_model"],
            available={"seat": seat},
        )
    if record.get("seat") and record.get("seat") != seat:
        raise EvidenceGapError(
            "错误来源回填：尝试席位与派工登记席位不符。",
            missing=[],
            available={"attempt_seat": seat, "record_seat": record.get("seat")},
        )
    expected_handle = attempt.get("terminal_handle")
    if not expected_handle:
        raise EvidenceGapError(
            "证据缺口：本尝试尚未绑定真实终端 handle，无法收取最终事件。",
            missing=["terminal_handle", "final_event"],
            available={"seat": seat},
        )
    if record.get("handle") and record.get("handle") != expected_handle:
        raise EvidenceGapError(
            "错误来源回填：派工登记终端 handle 与尝试终端 handle 不符。",
            missing=[],
            available={
                "attempt_handle": expected_handle,
                "record_handle": record.get("handle"),
            },
        )
    launch_args = record.get("launch_args") if isinstance(record.get("launch_args"), list) else []
    command = None
    title = None
    for index, item in enumerate(launch_args):
        if item == "--command" and index + 1 < len(launch_args):
            command = launch_args[index + 1]
        elif item == "--title" and index + 1 < len(launch_args):
            title = launch_args[index + 1]
    if not isinstance(command, str) or not command.strip():
        raise EvidenceGapError(
            "派工登记缺少启动命令，无法校验席位模型与来源。",
            missing=["launch_command"],
            available={"seat": seat, "handle": expected_handle},
        )
    request_id = record.get("request_id") or attempt.get("request_id")
    if request_id and isinstance(title, str) and f"[req:{request_id}]" not in title:
        raise EvidenceGapError(
            "错误来源回填：派工登记标题与尝试请求 ID 不符。",
            missing=[],
            available={"request_id": request_id, "title": title},
        )
    match = re.search(r"--model\s+(?:'([^']*)'|\"([^\"]*)\"|(\S+))", command)
    command_model = None
    if match:
        command_model = next((group for group in match.groups() if group), None)
    if not command_model or not (
        command_model == expected_model or command_model.endswith("/" + expected_model)
    ):
        raise EvidenceGapError(
            f"派工登记启动命令模型 {command_model!r} 与席位 {seat} 规范模型 {expected_model!r} 不符。",
            missing=[],
            available={"launch_command": command, "seat": seat, "expected_model": expected_model},
        )
    expected_run_id = record.get("run_id") or attempt.get("run_id")
    if not expected_run_id:
        raise EvidenceGapError(
            "派工登记缺少 run_id，无法校验最终事件来源。",
            missing=["run_id"],
            available={"seat": seat, "handle": expected_handle},
        )
    return {
        "seat": seat,
        "expected_model": expected_model,
        "expected_handle": expected_handle,
        "expected_run_id": expected_run_id,
        "launch_command": command,
    }


def _terminal_output_has_final_result(text):
    if not isinstance(text, str) or not text.strip():
        return False
    objects = _parse_json_objects(text)
    if not objects:
        return False
    candidate = objects[-1]
    if _looks_print_harness_result(candidate):
        if candidate.get("is_error") is True:
            return False
        if (candidate.get("type") == "result"
                and candidate.get("subtype") not in (None, "success")):
            return False
        if isinstance(candidate.get("structured_output"), dict):
            return True
        result_text = candidate.get("result")
        return (
            isinstance(result_text, str)
            and _parse_json_object(result_text) is not None
        )
    return "verdict" in candidate


def _print_harness_terminal_failure_reason(text, exit_detail=None):
    if isinstance(text, str) and text.strip():
        objects = _parse_json_objects(text)
        if objects and _looks_print_harness_result(objects[-1]):
            candidate = objects[-1]
            if (candidate.get("is_error") is True
                    or (candidate.get("type") == "result"
                        and candidate.get("subtype") not in (None, "success"))):
                return _print_harness_result_failure_reason(candidate)
        failure = _seat_failure_reason_from_text(text)
        if failure:
            return failure
    code = (exit_detail or {}).get("exit_code")
    if isinstance(code, int) and code != 0:
        return f"打印模式席位启动失败：终端退出码 {code}"
    return None


def _mark_attempt_seat_failure(state, attempt, reason, *, entry=None, event_type="seat_failed", at=None):
    attempt_id = attempt.get("attempt_id")
    at_value = at if at is not None else now_ts()
    attempt["状态"] = "席位不可用"
    attempt["是否生效"] = "否"
    attempt["资格撤销原因"] = reason
    attempt["席位失败原因"] = reason
    attempt["资格撤销时间"] = at_value
    gaps = state.get("evidence_gaps")
    if isinstance(gaps, dict):
        gaps.pop(attempt_id, None)
    request_id = attempt.get("request_id")
    if request_id and request_id in state.get("launch_reservations", {}):
        release_reservation_locked(state, request_id, reason, at=at_value)
    if entry is None:
        ctx = find_attempt_by_id(state, attempt_id)
        if ctx:
            entry = ctx.get("entry")
    if entry is not None:
        sync_current_verify(entry)
    return append_observation_locked(
        state, event_type, attempt_id=attempt_id, request_id=request_id,
        handle=attempt.get("terminal_handle"), details={"说明": reason},
        at=at_value,
    )


def _terminal_payload(receipt):
    if not isinstance(receipt, dict):
        return {}
    terminal = receipt.get("terminal")
    if isinstance(terminal, dict):
        return terminal
    result = receipt.get("result")
    if isinstance(result, dict):
        if isinstance(result.get("terminal"), dict):
            return result["terminal"]
        return result
    return receipt


def _turn_is_final(turn):
    if not isinstance(turn, dict):
        return False
    for key in ("final", "isFinal", "is_final"):
        if turn.get(key) is True:
            return True
    status = str(turn.get("status") or turn.get("state") or "").lower()
    return status in ("final", "completed", "ended", "done", "finished")


def _looks_print_harness_result(value):
    if not isinstance(value, dict):
        return False
    if value.get("type") == "result" or "structured_output" in value:
        return True
    if "is_error" in value and ("subtype" in value or "result" in value or "errors" in value):
        return True
    return False


def _direct_string_field(obj, aliases):
    for alias in aliases:
        value = obj.get(alias)
        if isinstance(value, str) and value.strip():
            return value
    return None


def _model_ids_from_value(value):
    if isinstance(value, str) and value.strip():
        return [value]
    if isinstance(value, dict):
        ids = []
        for key in ("modelId", "model_id"):
            item = value.get(key)
            if isinstance(item, str) and item.strip():
                ids.append(item)
        return ids
    return []


def _payload_from_exec_result(obj, meta, available):
    if obj.get("status") != "succeeded":
        raise EvidenceGapError(
            "exec.result 非 final：status 不是 succeeded。",
            missing=["最终事件"],
            available={**available, "result_message": copy.deepcopy(obj)},
        )
    forged = [
        key for key in ("verdict", "evidence", "blockers") if key in obj
    ]
    if forged:
        raise EvidenceGapError(
            "exec.result 顶层结论字段不被采信：" + ", ".join(forged),
            missing=[],
            available={**available, "result_message": copy.deepcopy(obj)},
        )
    output = obj.get("output")
    if not isinstance(output, dict):
        raise EvidenceGapError(
            "缺少最终事件：exec.result 缺少 output 外壳。",
            missing=["output"],
            available={**available, "result_message": copy.deepcopy(obj)},
        )
    reported = []
    for source in (obj, output):
        for key in ("model", "requestedModel", "modelId"):
            reported.extend(_model_ids_from_value(source.get(key)))
    expected_model = meta.get("expected_model")
    for model_id in reported:
        if model_id != expected_model:
            raise EvidenceGapError(
                f"错误来源回填：事件模型 {model_id!r} 与派工登记模型 "
                f"{expected_model!r} 不符。",
                missing=[],
                available={"reported_model": model_id, **available},
            )
    if reported:
        meta["output_reported_model"] = reported[0]
    run_ref = obj.get("runId")
    turn_ref = obj.get("turnId")
    for key, value in (("runId", run_ref), ("turnId", turn_ref),
                       ("sessionId", obj.get("sessionId"))):
        if value is not None and (
            not isinstance(value, str) or not value.strip()
        ):
            raise EvidenceGapError(
                f"错误来源回填：exec.result {key} 身份非法。",
                missing=[],
                available={"event": copy.deepcopy(obj), **available},
            )
    if (isinstance(run_ref, str) and isinstance(turn_ref, str)
            and turn_ref.strip() and run_ref != f"exec_{turn_ref}"):
        raise EvidenceGapError(
            "错误来源回填：exec.result runId 与 turnId 不一致。",
            missing=[],
            available={"event": copy.deepcopy(obj), **available},
        )
    payload = copy.deepcopy(obj)
    payload.pop("output", None)
    payload.pop("model", None)
    for key in ("verdict", "evidence", "blockers"):
        if key in output:
            payload[key] = copy.deepcopy(output[key])
        else:
            payload.pop(key, None)
    return payload


def _payload_from_structured_candidate(candidate, meta, available):
    obj = copy.deepcopy(candidate)
    if obj.get("type") == "exec.result":
        return _payload_from_exec_result(obj, meta, available)
    if _looks_print_harness_result(obj):
        reported_model = _direct_string_field(
            obj, ("model", "actual_model", "actualModel")
        )
        if reported_model is not None:
            meta["output_reported_model"] = reported_model
        reported_run = _direct_string_field(obj, ("runId", "run_id"))
        if reported_run is not None:
            meta["output_reported_run_id"] = reported_run
        reported_turn = _direct_string_field(obj, ("turnId", "turn_id"))
        if reported_turn is not None:
            meta["output_reported_turn_id"] = reported_turn
        failed = (
            obj.get("is_error") is True
            or (
                obj.get("type") == "result"
                and obj.get("subtype") not in (None, "success")
            )
        )
        if failed:
            raise SeatFailureError(
                _print_harness_result_failure_reason(obj),
                available={**available, "result_message": copy.deepcopy(obj)},
            )
        if isinstance(obj.get("structured_output"), dict):
            payload = copy.deepcopy(obj["structured_output"])
        else:
            result_text = obj.get("result")
            parsed = None
            if isinstance(result_text, str):
                objects = _parse_json_objects(result_text)
                parsed = objects[-1] if objects else _parse_json_object(result_text)
            if not isinstance(parsed, dict):
                raise EvidenceGapError(
                    "缺少最终事件：打印模式席位结果 JSON 缺少结构化结论。",
                    missing=["最终事件 JSON"],
                    available={
                        **available,
                        "result_message": copy.deepcopy(obj),
                        "output": result_text,
                    },
                )
            payload = copy.deepcopy(parsed)
    else:
        payload = obj
    if isinstance(payload.get("structured_output"), dict):
        payload = copy.deepcopy(payload["structured_output"])
    return payload


def _extract_final_event(receipt, attempt, record, *, raw_output=None, terminal_read=None):
    seat = attempt.get("席位")
    expectation = _registered_launch_expectation(record, attempt)
    expected_handle = expectation["expected_handle"]
    expected_model = expectation["expected_model"]
    expected_run_id = expectation["expected_run_id"]
    payload_terminal = _terminal_payload(receipt)
    read_payload = _terminal_payload(terminal_read) if terminal_read else {}
    source_handle = receipt_field(receipt, (
        "terminal", "handle", "terminal_handle", "terminalHandle",
    )) or receipt_field(payload_terminal, (
        "handle", "terminal_handle", "terminalHandle",
    ))
    if isinstance(source_handle, str) and source_handle != expected_handle:
        raise EvidenceGapError(
            f"错误来源回填：最终事件终端 handle {source_handle!r} 不属于本尝试 "
            f"{expected_handle!r}。",
            missing=[],
            available={"expected_handle": expected_handle, "source_handle": source_handle},
        )
    if terminal_read:
        read_handle = receipt_field(terminal_read, (
            "handle", "terminal", "terminal_handle", "terminalHandle",
        )) or receipt_field(read_payload, (
            "handle", "terminal_handle", "terminalHandle",
        ))
        if isinstance(read_handle, str) and read_handle != expected_handle:
            raise EvidenceGapError(
                f"错误来源回填：终端输出回执 handle {read_handle!r} 不属于本尝试 "
                f"{expected_handle!r}。",
                missing=[],
                available={
                    "expected_handle": expected_handle,
                    "source_handle": read_handle,
                    "terminal_read": copy.deepcopy(terminal_read),
                },
            )
    source_model = (
        receipt_field(payload_terminal, ("model", "actual_model", "actualModel"))
        or receipt_field(receipt, ("model", "actual_model", "actualModel"))
    )
    source_run_id = (
        receipt_field(payload_terminal, ("runId", "run_id", "sessionId", "session_id"))
        or receipt_field(receipt, ("runId", "run_id", "sessionId", "session_id"))
    )
    source_turn_id = (
        receipt_field(payload_terminal, ("turnId", "turn_id", "lastTurnId"))
        or receipt_field(receipt, ("turnId", "turn_id"))
        or receipt_field(read_payload, ("turnId", "turn_id", "lastTurnId"))
    )
    meta = {
        "source_handle": source_handle,
        "source_model": source_model,
        "source_run_id": source_run_id,
        "source_turn_id": source_turn_id,
        "expected_model": expected_model,
        "expected_run_id": expected_run_id,
        "launch_command": expectation["launch_command"],
    }
    if terminal_read:
        meta["terminal_read"] = copy.deepcopy(terminal_read)
    turns = payload_terminal.get("turns")
    if not isinstance(turns, list):
        turns = receipt.get("turns") if isinstance(receipt, dict) else None
    if isinstance(turns, list) and turns:
        last = turns[-1]
        if not _turn_is_final(last):
            raise EvidenceGapError(
                "交互席缺少最终 turn 事件：最后一个 turn 尚未终结。",
                missing=["交互席最终 turn 事件"],
                available={
                    "turns_count": len(turns),
                    "last_turn": copy.deepcopy(last),
                },
            )
        raw = last.get("event")
        if not isinstance(raw, dict):
            raw = last.get("payload")
        if not isinstance(raw, dict):
            raw = last.get("result")
        if not isinstance(raw, dict):
            raw = copy.deepcopy(last)
        payload = copy.deepcopy(raw)
        turn_id = (
            last.get("turn_id") or last.get("turnId") or last.get("id")
        )
        if turn_id is not None:
            if payload.get("turn_id") not in (None, "", turn_id):
                raise EvidenceGapError(
                    "错误来源回填：最终 turn 身份与事件 turn_id 不符。",
                    missing=[],
                    available={"turn_id": turn_id, "event_turn_id": payload.get("turn_id")},
                )
            payload.setdefault("turn_id", turn_id)
            meta["source_turn_id"] = turn_id
        meta["event_kind"] = "final_turn"
        meta["selected_turn"] = copy.deepcopy(last)
        return payload, meta
    output_text = raw_output
    if output_text is None:
        output_text = _terminal_text(payload_terminal)
    if output_text is None and terminal_read:
        output_text = _terminal_text(read_payload)
    if output_text is None:
        output_text = _terminal_text(receipt)
    available_extra = {
        "terminal": copy.deepcopy(payload_terminal),
        "output": output_text,
    }
    if terminal_read:
        available_extra["terminal_read"] = copy.deepcopy(terminal_read)
    if seat in STRUCTURED_OUTPUT_SEATS:
        raw = None
        for key in ("finalEvent", "final_event"):
            if isinstance(payload_terminal.get(key), dict):
                raw = payload_terminal[key]
                break
            if isinstance(receipt, dict) and isinstance(receipt.get(key), dict):
                raw = receipt[key]
                break
        if raw is not None:
            payload = _payload_from_structured_candidate(raw, meta, available_extra)
            meta["event_kind"] = "structured_output"
            if not meta.get("source_turn_id"):
                meta["source_turn_id"] = f"turn:{expected_run_id}"
            return payload, meta
        objects = _parse_json_objects(output_text) if isinstance(output_text, str) else []
        if not objects:
            failure = _seat_failure_reason_from_text(output_text or "")
            if failure:
                raise SeatFailureError(failure, available=available_extra)
            raise EvidenceGapError(
                "缺少最终事件：终端未返回结构化结论 JSON。",
                missing=["最终事件 JSON"],
                available=available_extra,
            )
        candidate = objects[-1]
        payload = _payload_from_structured_candidate(candidate, meta, available_extra)
        meta["event_kind"] = "structured_output"
        if not meta.get("source_turn_id"):
            meta["source_turn_id"] = f"turn:{expected_run_id}"
        return payload, meta
    objects = _parse_json_objects(output_text) if isinstance(output_text, str) else []
    parsed = objects[-1] if objects else None
    if (isinstance(parsed, dict)
            and str(parsed.get("kind") or parsed.get("event_kind") or "")
            in ("final_turn", "turn_final")):
        meta["event_kind"] = "final_turn"
        return copy.deepcopy(parsed), meta
    raise EvidenceGapError(
        "交互席缺少最终 turn 事件，终稿只能从本尝试最终 turn 收取。",
        missing=["交互席最终 turn 事件"],
        available=available_extra,
    )


def validate_final_event(root, state, record, attempt, payload, meta):
    expectation = _registered_launch_expectation(record, attempt)
    expected_model = expectation["expected_model"]
    expected_handle = expectation["expected_handle"]
    expected_run_id = expectation["expected_run_id"]
    reported_model = meta.get("output_reported_model")
    if reported_model and reported_model != expected_model:
        raise EvidenceGapError(
            f"错误来源回填：输出自报模型 {reported_model!r} 与派工登记模型 "
            f"{expected_model!r} 不符。",
            missing=[],
            available={"reported_model": reported_model, **meta},
        )
    reported_run = meta.get("output_reported_run_id")
    if reported_run and reported_run != expected_run_id:
        raise EvidenceGapError(
            "错误来源回填：输出自报 run_id 与派工登记不符。",
            missing=[],
            available={"reported_run_id": reported_run, **meta},
        )
    if meta.get("source_handle") and meta.get("source_handle") != expected_handle:
        raise EvidenceGapError(
            "错误来源回填：收取终端 handle 与尝试终端 handle 不符。",
            missing=[],
            available={"expected_handle": expected_handle, **meta},
        )
    source_turn_id = meta.get("source_turn_id")
    if attempt.get("席位") in STRUCTURED_OUTPUT_SEATS and not source_turn_id:
        source_turn_id = f"turn:{expected_run_id}"
    reported_turn = meta.get("output_reported_turn_id")
    if reported_turn and source_turn_id and reported_turn != source_turn_id:
        raise EvidenceGapError(
            "错误来源回填：输出自报 turn_id 与派工登记来源不符。",
            missing=[],
            available={"reported_turn_id": reported_turn, **meta},
        )
    event = copy.deepcopy(payload)
    if attempt.get("席位") in STRUCTURED_OUTPUT_SEATS:
        defaults = {
            "repo": repo_identity(root),
            "unit": record.get("unit"),
            "object_kind": record.get("object_kind"),
            "object": record.get("object_name"),
            "candidate": attempt.get("快照 HEAD"),
            "round": attempt.get("轮次"),
            "attempt_id": attempt.get("attempt_id"),
            "run_id": expected_run_id,
            "turn_id": source_turn_id,
            "model": expected_model,
            "final": True,
        }
        for key, value in defaults.items():
            if key not in event or event.get(key) is None:
                event[key] = value
    required = (
        "repo", "unit", "object_kind", "object", "candidate", "round",
        "attempt_id", "run_id", "turn_id", "model", "verdict",
        "evidence", "blockers",
    )
    missing = [field for field in required if field not in event or event.get(field) is None]
    if missing:
        raise EvidenceGapError(
            "证据缺口：最终事件缺少字段：" + ", ".join(missing),
            missing=missing,
            available={
                **meta,
                "event_partial": event,
            },
        )
    if event.get("final", True) is not True:
        raise EvidenceGapError(
            "最终事件 final 必须为 true。",
            missing=["final"],
            available={"event": event, **meta},
        )
    if event.get("repo") != repo_identity(root):
        raise EvidenceGapError(
            "错误来源回填：最终事件仓库与当前仓库不符。",
            missing=[],
            available={"event": event, **meta},
        )
    if event.get("unit") != record.get("unit"):
        raise EvidenceGapError(
            "错误来源回填：最终事件 Unit 与尝试记录不符。",
            missing=[],
            available={"event": event, **meta},
        )
    if (event.get("object_kind") != record.get("object_kind")
            or event.get("object") != record.get("object_name")):
        raise EvidenceGapError(
            "错误来源回填：最终事件验证对象与尝试记录不符。",
            missing=[],
            available={"event": event, **meta},
        )
    snapshot = attempt.get("快照 HEAD")
    if event.get("candidate") != snapshot:
        raise EvidenceGapError(
            "错误来源回填：最终事件候选提交与当前轮验证快照不符。",
            missing=[],
            available={"event": event, **meta, "candidate": snapshot},
        )
    if event.get("round") != attempt.get("轮次"):
        raise EvidenceGapError(
            "错误来源回填：最终事件轮次与尝试记录不符。",
            missing=[],
            available={"event": event, **meta},
        )
    if event.get("attempt_id") != attempt.get("attempt_id"):
        raise EvidenceGapError(
            "错误来源回填：最终事件 attempt_id 与目标尝试不符。",
            missing=[],
            available={"event": event, **meta},
        )
    if not expected_run_id or event.get("run_id") != expected_run_id:
        raise EvidenceGapError(
            f"旧运行事件：最终事件 run_id={event.get('run_id')!r} 与尝试运行 "
            f"run_id={expected_run_id!r} 不符，拒绝作为当前结果。",
            missing=[],
            available={"event": event, **meta, "expected_run_id": expected_run_id},
        )
    source_run_id = meta.get("source_run_id")
    if source_run_id and source_run_id != event.get("run_id"):
        raise EvidenceGapError(
            "错误来源回填：最终事件 run_id 与收取终端的运行身份不符。",
            missing=[],
            available={"event": event, **meta},
        )
    turn_id = event.get("turn_id")
    if not isinstance(turn_id, str) or not turn_id.strip():
        raise EvidenceGapError(
            "最终事件缺少有效 turn_id。",
            missing=["turn_id"],
            available={"event": event, **meta},
        )
    if source_turn_id and source_turn_id != turn_id:
        raise EvidenceGapError(
            "错误来源回填：最终事件 turn_id 与收取的最终 turn 不符。",
            missing=[],
            available={"event": event, **meta},
        )
    if event.get("model") != expected_model:
        raise EvidenceGapError(
            f"最终事件实际模型 {event.get('model')!r} 与席位 {attempt.get('席位')} "
            f"应使用的 {expected_model!r} 不符。",
            missing=[],
            available={"event": event, **meta},
        )
    source_model = meta.get("source_model")
    if source_model and source_model != expected_model:
        raise EvidenceGapError(
            f"收取终端的实际模型 {source_model!r} 与席位应使用的 {expected_model!r} 不符。",
            missing=[],
            available={"event": event, **meta},
        )
    if event.get("verdict") not in schema.VERDICT:
        raise EvidenceGapError(
            f"最终事件结论格式非法：{event.get('verdict')!r}。",
            missing=[],
            available={"event": event, **meta},
        )
    evidence = event.get("evidence")
    if (not isinstance(evidence, list) or not evidence
            or any(not isinstance(item, str) or not item.strip() for item in evidence)):
        raise EvidenceGapError(
            "最终事件结论格式非法：evidence 必须是非空字符串数组。",
            missing=["evidence"],
            available={"event": event, **meta},
        )
    blockers = event.get("blockers")
    if (not isinstance(blockers, list)
            or any(not isinstance(item, str) for item in blockers)):
        raise EvidenceGapError(
            "最终事件结论格式非法：blockers 必须是字符串数组。",
            missing=["blockers"],
            available={"event": event, **meta},
        )
    return event


def collect_attempt_event_locked(state, root, attempt_id):
    ctx = find_attempt_by_id(state, attempt_id)
    if not ctx:
        fail(f"state 中没有验证尝试 {attempt_id}。")
    if not ctx["current"]:
        fail(f"旧事件：验证尝试 {attempt_id} 属于旧轮，拒绝收取为本轮结果。")
    attempt = ctx["attempt"]
    record = state.get("launch_reservations", {}).get(
        attempt.get("request_id") or "", {}
    )
    if not record:
        record = next(
            (r for r in state.get("launch_reservations", {}).values()
             if isinstance(r, dict) and r.get("attempt_id") == attempt_id),
            {},
        )
    handle = attempt.get("terminal_handle")
    available = {
        "attempt_id": attempt_id,
        "seat": attempt.get("席位"),
        "handle": handle,
        "run_id": attempt.get("run_id"),
        "status": attempt.get("状态"),
        "candidate": attempt.get("快照 HEAD"),
        "round": attempt.get("轮次"),
    }
    if not handle:
        exc = EvidenceGapError(
            "证据缺口：本尝试尚未绑定真实终端 handle，无法收取最终事件。",
            missing=["terminal_handle", "final_event"],
            available=available,
        )
        state.setdefault("evidence_gaps", {})[attempt_id] = {
            "attempt_id": attempt_id,
            "missing": exc.missing,
            "available": exc.available,
            "reason": str(exc),
            "recorded_at": now_ts(),
        }
        raise exc
    try:
        receipt = run_orca(
            ["terminal", "show", "--terminal", handle, "--json"],
            parse_json=True, cwd=root,
        )
    except DispatchError as exc:
        available["terminal_show_error"] = str(exc)
        gap = EvidenceGapError(
            f"证据缺口：无法从本尝试终端 {handle} 收取最终事件：{exc}",
            missing=["terminal_final_event"],
            available=available,
        )
        state.setdefault("evidence_gaps", {})[attempt_id] = {
            "attempt_id": attempt_id,
            "missing": gap.missing,
            "available": gap.available,
            "reason": str(gap),
            "recorded_at": now_ts(),
        }
        raise gap
    available["terminal"] = copy.deepcopy(receipt)
    payload_terminal = _terminal_payload(receipt)
    turns = payload_terminal.get("turns")
    if not isinstance(turns, list) and isinstance(receipt, dict):
        turns = receipt.get("turns")
    has_material = (
        any(
            isinstance(source, dict) and isinstance(source.get(key), dict)
            for source in (payload_terminal, receipt)
            for key in ("finalEvent", "final_event")
        )
        or bool(_terminal_text(payload_terminal))
        or bool(_terminal_text(receipt))
        or (isinstance(turns, list) and bool(turns))
    )
    terminal_read = None
    if not has_material:
        try:
            terminal_read = run_orca(
                ["terminal", "read", "--terminal", handle, "--limit", "1000", "--json"],
                parse_json=True, cwd=root,
            )
            available["terminal_read"] = copy.deepcopy(terminal_read)
        except DispatchError as exc:
            available["terminal_read_error"] = str(exc)
    try:
        payload, meta = _extract_final_event(
            receipt, attempt, record, terminal_read=terminal_read,
        )
        available.update(meta)
        event = validate_final_event(root, state, record, attempt, payload, meta)
    except SeatFailureError as exc:
        _mark_attempt_seat_failure(
            state, attempt, exc.reason, entry=ctx["entry"],
        )
        raise
    except EvidenceGapError as exc:
        available.update(exc.available or {})
        gap = EvidenceGapError(
            str(exc),
            missing=exc.missing,
            available=available,
        )
        state.setdefault("evidence_gaps", {})[attempt_id] = {
            "attempt_id": attempt_id,
            "missing": gap.missing,
            "available": gap.available,
            "reason": str(gap),
            "recorded_at": now_ts(),
        }
        raise gap
    stored = {
        "attempt_id": attempt_id,
        "request_id": attempt.get("request_id"),
        "handle": handle,
        "run_id": event.get("run_id"),
        "turn_id": event.get("turn_id"),
        "model": event.get("model"),
        "verdict": event.get("verdict"),
        "source": meta.get("event_kind"),
        "source_handle": meta.get("source_handle"),
        "source_model": meta.get("source_model"),
        "source_run_id": meta.get("source_run_id"),
        "source_turn_id": meta.get("source_turn_id"),
        "collected_at": now_ts(),
        "event": event,
        "raw_receipt": copy.deepcopy(receipt),
    }
    state.setdefault("collected_events", {})[attempt_id] = stored
    state.get("evidence_gaps", {}).pop(attempt_id, None)
    return stored


def cmd_collect(args):
    root = git_root()
    state_path = resolve_state_path(args.state, cwd=root)
    with state_lock(state_path):
        state = load_state(state_path)
        ctx = find_attempt_by_id(state, args.attempt_id)
        if not ctx:
            fail(f"state 中没有验证尝试 {args.attempt_id}。")
        record = state.get("launch_reservations", {}).get(
            ctx["attempt"].get("request_id") or "", {}
        )
        channel = load_approval_channel()
        authorize_session(
            state, args, "verify_attempt", record.get("unit") or "",
            channel, f"收取终稿 {args.attempt_id}",
        )
        try:
            stored = collect_attempt_event_locked(state, root, args.attempt_id)
        except EvidenceGapError as exc:
            save_state_atomic(state_path, state)
            fail(_gap_failure_message(exc))
        except SeatFailureError as exc:
            save_state_atomic(state_path, state)
            fail(str(exc))
        save_state_atomic(state_path, state)
        return {
            "command": "collect",
            "attempt_id": args.attempt_id,
            "source": stored["source"],
            "source_handle": stored["source_handle"],
            "run_id": stored["run_id"],
            "turn_id": stored["turn_id"],
            "model": stored["model"],
            "verdict": stored["verdict"],
            "event": stored["event"],
            "state": str(state_path),
        }


def cmd_finalize(args):
    if getattr(args, "event", None) is not None or getattr(args, "event_file", None) is not None:
        fail(
            "拒绝手填替代：finalize 只消费从本尝试终端收取的最终事件，"
            "不接受 --event 或 --event-file。"
        )
    root = git_root()
    state_path = resolve_state_path(args.state, cwd=root)
    expired, expired_cancels = enforce_deadlines(state_path, root)
    cancel_ids = []
    with state_lock(state_path):
        state = load_state(state_path)
        now_value = now_ts()
        ctx = find_attempt_by_id(state, args.attempt_id)
        if not ctx:
            fail(f"state 中没有验证尝试 {args.attempt_id}。")
        if not ctx["current"]:
            fail(
                f"旧事件：验证尝试 {args.attempt_id} 属于第 {ctx['round']} 轮，"
                f"当前第 {ctx['entry'].get('verify_round')} 轮，拒绝作为新结果。"
            )
        attempt = ctx["attempt"]
        record = state.get("launch_reservations", {}).get(
            attempt.get("request_id") or "", {}
        )
        if not record:
            record = next(
                (r for r in state.get("launch_reservations", {}).values()
                 if isinstance(r, dict) and r.get("attempt_id") == args.attempt_id),
                {},
            )
        if attempt.get("deadline_at") is not None and now_value >= attempt["deadline_at"]:
            fail(f"验证尝试 {args.attempt_id} 已到硬截止，采信资格已撤销。")
        if attempt.get("是否生效") != "是":
            fail(
                f"验证尝试 {args.attempt_id} 当前非生效"
                f"（状态 {attempt.get('状态')}，是否生效 {attempt.get('是否生效')}），"
                "拒绝登记终稿。"
            )
        group = attempt.get("竞争组") or attempt.get("attempt_id")
        existing = next(
            (r for r in state.get("accepted_results", {}).values()
             if isinstance(r, dict)
             and r.get("object_kind") == record.get("object_kind")
             and r.get("object") == record.get("object_name")
             and r.get("round") == ctx["round"]
             and r.get("competition_group") == group),
            None,
        )
        if existing:
            if existing.get("attempt_id") == args.attempt_id:
                return {
                    "command": "finalize",
                    "attempt_id": args.attempt_id,
                    "accepted_result_id": existing.get("result_id"),
                    "draft_id": existing.get("draft_id"),
                    "winner": args.attempt_id,
                    "verdict": existing.get("verdict"),
                    "revoked": [],
                    "cancel_results": [],
                    "idempotent": True,
                    "state": str(state_path),
                }
            fail("竞争已结束：该验证槽位终稿已由另一尝试登记获胜。")
        cached = state.get("collected_events", {}).get(args.attempt_id)
        if isinstance(cached, dict) and isinstance(cached.get("event"), dict):
            meta = {
                key: cached.get(key)
                for key in (
                    "source_handle", "source_model", "source_run_id",
                    "source_turn_id", "source",
                )
            }
            try:
                event = validate_final_event(
                    root, state, record, attempt, cached["event"], meta
                )
            except EvidenceGapError as exc:
                state.setdefault("evidence_gaps", {})[args.attempt_id] = {
                    "attempt_id": args.attempt_id,
                    "missing": exc.missing,
                    "available": exc.available,
                    "reason": str(exc),
                    "recorded_at": now_value,
                }
                save_state_atomic(state_path, state)
                fail(_gap_failure_message(exc))
            except SeatFailureError as exc:
                save_state_atomic(state_path, state)
                fail(str(exc))
        else:
            try:
                cached = collect_attempt_event_locked(state, root, args.attempt_id)
            except EvidenceGapError as exc:
                save_state_atomic(state_path, state)
                fail(_gap_failure_message(exc))
            except SeatFailureError as exc:
                save_state_atomic(state_path, state)
                fail(str(exc))
            event = cached["event"]
        if event.get("final", True) is not True:
            fail("最终事件 final 必须为 true。")
        if ctx["entry"].get("verify_snapshot", {}).get("head") is None:
            fail("当前轮缺少验证快照，拒绝登记终稿。")
        seat = attempt.get("席位")
        expected_model = schema.SEAT_MODEL.get(seat)
        verdict = event.get("verdict")
        complexity = None
        try:
            kind = record.get("object_kind")
            name = record.get("object_name")
            obj_root = find_worktree(root, name if kind == "task" else record.get("unit"))
            obj_doc = parse_doc_basic(obj_root, kind, name)
            complexity = obj_doc["complexity"]
        except DispatchError:
            complexity = "否"
        seat_family = schema.MODEL_FAMILY.get(seat)
        for other in state.get("accepted_results", {}).values():
            if not isinstance(other, dict):
                continue
            if (other.get("object_kind") != record.get("object_kind")
                    or other.get("object") != record.get("object_name")
                    or other.get("round") != ctx["round"]):
                continue
            if other.get("competition_group") == group:
                continue
            other_family = schema.MODEL_FAMILY.get(other.get("seat"))
            if complexity == "是" and other_family == seat_family:
                fail(
                    f"双验模型家族重复：{seat}={seat_family} 与另一生效席 "
                    f"{other.get('seat')}={other_family} 同家族，拒绝采信。"
                )
        draft_id = f"draft-{args.attempt_id}"
        state.setdefault("final_drafts", {})[draft_id] = {
            "draft_id": draft_id,
            "attempt_id": args.attempt_id,
            "request_id": attempt.get("request_id"),
            "run_id": event.get("run_id"),
            "turn_id": event.get("turn_id"),
            "seat": seat,
            "model": event.get("model"),
            "verdict": verdict,
            "evidence": list(event.get("evidence") or []),
            "blockers": list(event.get("blockers") or []),
            "event": copy.deepcopy(event),
            "source": {
                "handle": cached.get("source_handle") or cached.get("handle"),
                "run_id": cached.get("source_run_id") or cached.get("run_id"),
                "turn_id": cached.get("source_turn_id") or cached.get("turn_id"),
                "model": cached.get("source_model") or cached.get("model"),
                "kind": cached.get("source"),
                "collected_at": cached.get("collected_at"),
            },
            "received_at": now_value,
            "valid": True,
        }
        result_id = (
            f"result-{record.get('object_kind')}-{record.get('object_name')}"
            f"-r{ctx['round']}-{group}"
        )
        accepted = {
            "result_id": result_id,
            "draft_id": draft_id,
            "attempt_id": args.attempt_id,
            "request_id": attempt.get("request_id"),
            "run_id": event.get("run_id"),
            "turn_id": event.get("turn_id"),
            "kind": record.get("object_kind"),
            "object_kind": record.get("object_kind"),
            "object": record.get("object_name"),
            "unit": record.get("unit"),
            "round": ctx["round"],
            "competition_group": group,
            "seat": seat,
            "model": event.get("model"),
            "verdict": verdict,
            "evidence": list(event.get("evidence") or []),
            "blockers": list(event.get("blockers") or []),
            "candidate": event.get("candidate"),
            "accepted_at": now_value,
        }
        state.setdefault("accepted_results", {})[result_id] = accepted
        attempt["状态"] = "已完成"
        attempt["结论"] = verdict
        attempt["终稿ID"] = draft_id
        attempt["采信结果ID"] = result_id
        winner_request_id = attempt.get("request_id")
        if winner_request_id and winner_request_id in state.get("launch_reservations", {}):
            release_reservation_locked(
                state, winner_request_id, "终稿已采信", at=now_value,
            )
        invalidate_pending_requests(
            state,
            reason="补位前已收到合格原席终稿，旧请求失效",
            related_attempt_id=args.attempt_id,
            operations=("replacement", "degradation"),
        )
        revoked = []
        for other in ctx["data"].get("attempts", []):
            if other is attempt or not isinstance(other, dict):
                continue
            other_group = other.get("竞争组") or other.get("attempt_id")
            if other_group != group or other.get("是否生效") != "是":
                continue
            other["是否生效"] = "否"
            other["状态"] = "已撤销"
            other["资格撤销原因"] = "竞争落败"
            other["资格撤销时间"] = now_value
            cancel = create_cancel_locked(
                state, other, "competition_lost",
                handle=other.get("terminal_handle"),
                request_id=other.get("request_id"), at=now_value,
            )
            cancel_ids.append(cancel["cancel_id"])
            revoked.append({
                "attempt_id": other.get("attempt_id"),
                "cancel_id": cancel["cancel_id"],
            })
        sync_current_verify(ctx["entry"])
        save_state_atomic(state_path, state)
    cancel_results = []
    if cancel_ids:
        cancel_results = process_pending_cancels(
            state_path, root, only=cancel_ids, retry_unconfirmed=True,
        )
    with state_lock(state_path):
        state = load_state(state_path)
        return {
            "command": "finalize",
            "attempt_id": args.attempt_id,
            "accepted_result_id": result_id,
            "draft_id": draft_id,
            "winner": args.attempt_id,
            "seat": seat,
            "verdict": verdict,
            "evidence": list(event.get("evidence") or []),
            "blockers": list(event.get("blockers") or []),
            "candidate": event.get("candidate"),
            "run_id": event.get("run_id"),
            "turn_id": event.get("turn_id"),
            "model": event.get("model"),
            "revoked": revoked,
            "cancel_results": cancel_results,
            "accepted_results": copy.deepcopy(state.get("accepted_results", {})),
            "final_drafts": copy.deepcopy(state.get("final_drafts", {})),
            "stop_receipts": copy.deepcopy(state.get("stop_receipts", {})),
            "state": str(state_path),
        }


# ---------------------------------------------------------------------------
# handle 查找、read / send / wait

def find_handle(state, handle):
    for task, entry in state.get("tasks", {}).items():
        if isinstance(entry, dict) and entry.get("terminal_handle") == handle:
            return {"type": "executor", "kind": "task", "name": task}
    for unit, entry in state.get("units", {}).items():
        if isinstance(entry, dict) and entry.get("terminal_handle") == handle:
            return {"type": "executor", "kind": "unit", "name": unit}
    for key, entry in state.get("verify", {}).items():
        if not isinstance(entry, dict):
            continue
        for attempt in entry.get("attempts", []):
            if attempt.get("terminal_handle") == handle:
                kind, _, name = key.partition(":")
                return {
                    "type": "verifier",
                    "kind": kind,
                    "name": name,
                    "round": attempt.get("轮次"),
                    "attempt": attempt,
                }
        for round_entry in entry.get("rounds", {}).values():
            if not isinstance(round_entry, dict):
                continue
            for attempt in round_entry.get("attempts", []):
                if attempt.get("terminal_handle") == handle:
                    kind, _, name = key.partition(":")
                    return {
                        "type": "verifier",
                        "kind": kind,
                        "name": name,
                        "round": attempt.get("轮次"),
                        "attempt": attempt,
                    }
    return None


def object_context_for_verify(state_entry_kind, name, root):
    if state_entry_kind == "task":
        task_root = find_worktree(root, name)
        info = parse_doc_basic(task_root, "task", name)
        unit = info["unit"]
        unit_root = find_worktree(task_root, unit)
        return task_root, unit_root, unit, name
    unit_root = find_worktree(root, name)
    return unit_root, unit_root, name, name


def cmd_read(args):
    root = git_root()
    state_path = resolve_state_path(args.state, cwd=root)
    state = load_state(state_path)
    found = find_handle(state, args.handle)
    if not found:
        fail(f"state 中没有落盘 handle：{args.handle}")
    authorize_handle_access(
        state, args, args.handle, "read",
        channel=load_approval_channel(), root=root,
    )
    if found["type"] == "verifier":
        key = verify_key(found["kind"], found["name"])
        entry = verify_entry(state, key)
        verify_round = entry.get("verify_round")
        if not isinstance(verify_round, int) or verify_round < 1:
            fail("state 当前没有有效 verify_round，拒绝收结论。")
        data = round_data(entry, verify_round)
        attempt = next(
            (a for a in data.get("attempts", [])
             if a.get("terminal_handle") == args.handle),
            None,
        )
        if attempt is None:
            old_round = found.get("round")
            if old_round is not None and old_round != verify_round:
                fail(
                    f"handle {args.handle} 属于旧轮（第 {old_round} 轮，"
                    f"当前第 {verify_round} 轮），拒绝收结论。"
                )
            fail(
                f"handle {args.handle} 不在当前验证轮（第 {verify_round} 轮）"
                "的尝试记录中，拒绝收结论。"
            )
        if attempt.get("轮次") != verify_round:
            fail(
                f"handle {args.handle} 属于旧轮（第 {attempt.get('轮次')} 轮，"
                f"当前第 {verify_round} 轮），拒绝收结论。"
            )
        if (attempt.get("是否生效") != "是"
                or attempt.get("状态") in (
                    "作废", "失败", "已撤销", "超时", "已取消", "已完成", "停止未证实",
                )):
            fail(
                f"handle {args.handle} 对应尝试非生效（状态 {attempt.get('状态')}，"
                f"是否生效 {attempt.get('是否生效')}），拒绝收结论。"
            )
        deadline = attempt.get("deadline_at")
        if isinstance(deadline, (int, float)) and now_ts() >= deadline:
            fail(
                f"handle {args.handle} 对应尝试已到硬截止（deadline={deadline}），"
                "采信资格已撤销，拒绝收结论。"
            )
        snapshot = data.get("verify_snapshot", {})
        snapshot_head = snapshot.get("head")
        if not SHA40.fullmatch(str(snapshot_head or "")):
            fail(f"快照失效：state 当前轮 verify_snapshot.head 非法：{snapshot_head!r}")
        attempt_head = attempt.get("快照 HEAD")
        if attempt_head and attempt_head != snapshot_head:
            fail(
                "快照失效：尝试快照 HEAD 与当前轮快照 HEAD 不一致，"
                f"尝试 {attempt_head}，当前轮 {snapshot_head}；拒绝收结论。"
            )
        object_root, _, _, _ = object_context_for_verify(
            found["kind"], found["name"], root
        )
        current_head = worktree_head(object_root)
        if current_head != snapshot_head:
            fail(
                "快照失效：对象工作区当前 HEAD 与当前轮验证快照 HEAD 不一致，"
                f"当前 {current_head}，快照 {snapshot_head}；拒绝收结论。"
            )
    out = run_orca([
        "terminal", "read",
        "--terminal", args.handle,
        "--limit", "4000",
        "--json",
    ], parse_json=False, cwd=root)
    sys.stdout.write(out)
    return None


def cmd_send(args):
    root = git_root()
    state_path = resolve_state_path(args.state, cwd=root)
    state = load_state(state_path)
    if not find_handle(state, args.handle):
        fail(f"state 中没有落盘 handle：{args.handle}")
    authorize_handle_access(
        state, args, args.handle, "send",
        channel=load_approval_channel(), root=root,
    )
    out = run_orca([
        "terminal", "send",
        "--terminal", args.handle,
        "--text", args.text,
        "--enter",
    ], parse_json=False, cwd=root)
    sys.stdout.write(out)
    return None


def cmd_wait(args):
    seconds = args.seconds
    if seconds < 120:
        fail("wait 最短 120 秒。")
    proc = subprocess.run(["sleep", str(seconds)], capture_output=True, text=True)
    if proc.returncode != 0:
        detail = proc.stderr.strip() or f"exit {proc.returncode}"
        fail(f"sleep 失败：{detail}")
    out = run_orca(["agent", "list", "--json"], parse_json=False)
    sys.stdout.write(out)
    return None


# ---------------------------------------------------------------------------
# §6 回填

def cmd_backfill(args):
    for hidden, label in (("commit", "--commit"), ("sha", "--sha"),
                          ("yjyz", "--已验证提交"), ("round", "--round"),
                          ("verify_round", "--verify-round"),
                          ("verdict", "--verdict"), ("basis", "--basis"),
                          ("evidence", "--evidence"), ("issues", "--issues")):
        value = getattr(args, hidden, None)
        if value is not None:
            fail(
                f"拒绝手填 {label}：轮次、已验证提交、结论与证据一律由脚本从本尝试"
                "收取并采信的最终事件读取。"
            )
    root = git_root()
    kind = args.kind
    name = args.name
    validate_primary_key(name)
    if kind == "task":
        object_root = find_worktree(root, name)
        verify_worktree_branch(object_root, name, f"任务工作区 {name}")
        doc = parse_doc_basic(object_root, "task", name)
        unit = doc["unit"]
        unit_root = find_worktree(object_root, unit)
        if doc["status"] != "待验证":
            fail(f"回填要求任务状态为 待验证，当前为 {doc['status']}。")
    else:
        object_root = find_worktree(root, name)
        verify_worktree_branch(object_root, name, f"Unit 工作区 {name}")
        doc = parse_doc_basic(object_root, "unit", name)
        unit = name
        unit_root = object_root
        if doc["status"] not in ("进行中", "待合并"):
            fail(f"回填要求 Unit 状态为 进行中 或 待合并，当前为 {doc['status']}。")
    complexity = doc["complexity"]
    seat_count = expected_seats(complexity)
    channel = load_approval_channel()
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    unit_map = task_map_for_dispatch(unit_root, unit, required=False)
    handback_binding = {
        "repo": repo_identity(root),
        "unit": unit,
        "unit_scope_digest": unit_scope_digest(unit_root, unit),
        "task_map_digest": unit_map["digest"] if unit_map else None,
    }
    map_payload = (
        map_approval_payload(unit_root, unit, unit_map)
        if unit_map else None
    )
    map_label = f"任务 {name} " if kind == "task" else f"Unit {name} "
    doc_map_issues = document_map_issues(
        doc["lines"], map_label,
        map_entry_for_object(unit_map, kind, name, handback=True),
    )

    reconcile_stale_launches_if_needed(root, state_path)
    critical = []

    def do_backfill(state):
        authorize_session(
            state, args, "formal_handback", unit, channel,
            f"正式交回 {kind}:{name}",
        )
        entry = verify_entry(state, verify_key(kind, name))
        verify_round = entry.get("verify_round")
        if not isinstance(verify_round, int) or verify_round < 1:
            fail("state 当前的 verify_round 非法，无法回填 §6。")
        data = round_data(entry, verify_round)
        snapshot = data.get("verify_snapshot", {})
        commit = snapshot.get("head")
        if not SHA40.fullmatch(str(commit or "")):
            fail(f"拒绝：state 当前轮 验证快照 HEAD 不是完整 40 位 SHA：{commit!r}")
        current_head = worktree_head(object_root)
        if current_head != commit:
            fail(
                "快照失效：对象工作区当前 HEAD 与当前轮验证快照 HEAD 不一致，"
                f"当前 {current_head}，快照 {commit}；拒绝回填。"
            )
        coverable, cover_reason = handback_map_coverage(
            unit_map, kind, name, doc_map_issues, verify_round
        )
        handback_request = {
            "operation": "formal_handback",
            "payload": {
                **handback_binding,
                "object_kind": kind,
                "object": name,
                "candidate": commit,
                "round": verify_round,
            },
            "map_coverable": coverable,
        }
        if not coverable and cover_reason:
            handback_request["map_block_reason"] = cover_reason
        approval_ids = authorize_operations(
            state, channel,
            [handback_request],
            f"正式交回 {kind}:{name}",
            persist_path=state_path,
            map_payload=map_payload,
        )
        attempts = data.get("attempts", [])
        effective = [
            a for a in attempts
            if a.get("轮次") == verify_round and a.get("是否生效") == "是"
        ]
        if len(effective) != seat_count:
            fail(
                f"state 当前轮生效席位 {len(effective)} 个，复杂机制={complexity} "
                f"需要 {seat_count} 个。"
            )
        seats = [a.get("席位") for a in effective]
        validate_seat_strings(seats, complexity, require_count=True)
        if len(set(seats)) != len(seats):
            fail("state 当前轮生效席位重复。")
        families = [schema.MODEL_FAMILY[s] for s in seats]
        if len(seats) == 2 and families[0] == families[1]:
            fail("双验生效席位模型家族重复。")

        now_value = now_ts()
        accepted_by_seat = {}
        for attempt in effective:
            deadline = attempt.get("deadline_at")
            if isinstance(deadline, (int, float)) and now_value >= deadline:
                fail(
                    f"生效尝试 {attempt.get('attempt_id')} 已到硬截止，"
                    "采信资格已撤销，拒绝回填。"
                )
            accepted = next(
                (r for r in state.get("accepted_results", {}).values()
                 if isinstance(r, dict)
                 and r.get("attempt_id") == attempt.get("attempt_id")),
                None,
            )
            seat = attempt.get("席位")
            if not accepted:
                fail(
                    f"拒绝手填替代：生效席位 {seat} 的尝试 {attempt.get('attempt_id')} "
                    "尚未从本尝试收取并采信最终事件，缺少证据，拒绝回填。"
                )
            draft = state.get("final_drafts", {}).get(accepted.get("draft_id"))
            if not isinstance(draft, dict) or not draft.get("valid"):
                fail(
                    f"拒绝回填：生效席位 {seat} 缺少有效终稿记录 "
                    f"{accepted.get('draft_id')!r}。"
                )
            if (accepted.get("object_kind") != kind
                    or accepted.get("object") != name
                    or accepted.get("round") != verify_round
                    or accepted.get("candidate") != commit
                    or accepted.get("seat") != seat):
                fail(
                    f"拒绝回填：席位 {seat} 的采信结果与当前对象/候选/轮次不符。"
                )
            if accepted.get("verdict") not in schema.VERDICT:
                fail(
                    f"拒绝回填：席位 {seat} 采信结论非法："
                    f"{accepted.get('verdict')!r}。"
                )
            if seat in accepted_by_seat:
                fail(f"state 当前轮生效席位重复：{seat}。")
            accepted_by_seat[seat] = accepted
        if set(accepted_by_seat) != set(seats):
            missing = sorted(set(seats) - set(accepted_by_seat))
            fail(f"拒绝回填：当前轮缺少席位采信结果：{missing}。")
        verdicts = {
            seat: accepted_by_seat[seat]["verdict"] for seat in seats
        }

        decision = args.decision
        if kind == "task":
            if decision is None or not decision.strip():
                fail("任务回填必须传入 --decision（首词 合并 或 退回）。")
            decision = decision.strip()
            first_word = re.match(
                r"^([^\s，。；、：:,.;!?！？（）()\[\]【】]+)", decision
            )
            first = first_word.group(1) if first_word else ""
            if first not in ("合并", "退回"):
                fail(f"--decision 首词必须是 合并 或 退回，当前：{first!r}")
        else:
            if decision is not None:
                fail("Unit 回填没有 决定 字段。")

        ordered = sorted(
            effective, key=lambda a: schema.SEATS.index(a["席位"])
        )
        evidence_by_seat = {
            seat: list(accepted_by_seat[seat].get("evidence") or [])
            for seat in seats
        }
        blockers_by_seat = {
            seat: list(accepted_by_seat[seat].get("blockers") or [])
            for seat in seats
        }
        if len(ordered) == 1:
            basis = "；".join(evidence_by_seat[seats[0]]) or "无"
            issues = "；".join(blockers_by_seat[seats[0]]) or "无"
        else:
            basis = "；".join(
                f"{seat}：{'；'.join(evidence_by_seat[seat]) or '无'}"
                for seat in seats
            )
            blockers = [
                f"{seat}：{item}"
                for seat in seats
                for item in blockers_by_seat[seat]
            ]
            issues = "；".join(blockers) or "无"
        evidence = basis

        body = [f"验证轮次：{verify_round}", "验证记录："]
        for idx, attempt in enumerate(ordered):
            if idx:
                body.append("")
            seat = attempt["席位"]
            body.extend([
                f"- 验证者：{seat}",
                f"- 已验证提交：{commit}",
                f"- 结论：{verdicts[seat]}",
            ])
        if kind == "task":
            body.extend([
                f"逐条依据：{basis}",
                f"另外发现的问题：{issues}",
                f"决定：{decision}",
            ])
        else:
            body.extend([
                f"验收结论与证据：{evidence}",
                f"另外发现的问题：{issues}",
            ])
        new_text = replace_section6(doc["lines"], body)
        atomic_write_text(doc["path"], new_text)
        for attempt in ordered:
            attempt["状态"] = "有效"
            attempt["结论"] = verdicts[attempt["席位"]]
            attempt["是否生效"] = "是"
        sync_current_verify(entry)
        request_id = registry_request_id(
            state, "handbacks", f"handback-{kind}-{name}",
            approval_request_seed(state, approval_ids),
        )
        registry_store(state, "handbacks")[request_id] = {
            "kind": kind,
            "object": name,
            "unit": unit,
            "candidate": commit,
            "round": verify_round,
            "role": "orchestrator",
            "approval_ids": approval_ids,
            "status": "已登记",
        }
        critical.append({
            "round": verify_round,
            "seats": seats,
            "verdicts": verdicts,
            "conclusions": verdicts,
            "evidence": evidence_by_seat,
            "blockers": blockers_by_seat,
            "candidate": commit,
            "commit": commit,
            "invocation_records": [
                {
                    "seat": seat,
                    "attempt_id": accepted_by_seat[seat].get("attempt_id"),
                    "request_id": accepted_by_seat[seat].get("request_id"),
                    "run_id": accepted_by_seat[seat].get("run_id"),
                    "turn_id": accepted_by_seat[seat].get("turn_id"),
                    "model": accepted_by_seat[seat].get("model"),
                    "draft_id": accepted_by_seat[seat].get("draft_id"),
                    "accepted_result_id": accepted_by_seat[seat].get("result_id"),
                }
                for seat in seats
            ],
            "request_id": request_id,
            "approval_ids": approval_ids,
        })

    with state_lock(state_path):
        state = load_state(state_path)
        do_backfill(state)
        save_state_atomic(state_path, state)
    result = {
        "command": "backfill",
        "kind": kind,
        "object": name,
        "doc": str(doc["path"]),
        "state": str(state_path),
        "created_commit": False,
    }
    if critical:
        result.update(critical[0])
    return result


# ---------------------------------------------------------------------------
# CLI

def build_parser():
    parser = argparse.ArgumentParser(
        prog="orca_dispatch.py",
        description=(
            "orca 工作流 dispatch 入口。所有路径/分支/工作区/基线/prompt 均由主键派生；"
            "state 位于 Unit 工作区 .orca-dispatch/state.json，按 --state > "
            "ORCA_STATE_FILE > worktree 解析顺序定位。"
        ),
    )
    parser.add_argument(
        "--state", metavar="PATH", default=None,
        help="显式指定 state.json（优先于 ORCA_STATE_FILE 与 worktree 解析）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def add_state(p):
        p.add_argument(
            "--state", metavar="PATH", default=argparse.SUPPRESS,
            help="显式指定 state.json（等价于顶层 --state）",
        )

    def add_session(p):
        p.add_argument(
            "--session", metavar="HANDLE", default=None,
            help="已登记的调用方会话 handle，用于角色与 Unit 归属校验",
        )

    def add_request_id(p):
        p.add_argument(
            "--request-id", default=None, metavar="ID",
            help="幂等启动请求 ID：同一 ID 只对账/重试同一次启动，不重复启动",
        )

    p_unit = sub.add_parser(
        "unit",
        help="在已有 Unit 工作区启动编排者（工作区由协调者按 docs/_orca.md 先建好）",
        description=(
            "校验当前在 <Unit名> 工作区且干净，派生 docs/units/<Unit名>.md 与 prompt，"
            "调用 orca agent launch --json 并保存 handle。"
        ),
    )
    p_unit.add_argument("name", metavar="Unit名")
    add_state(p_unit)
    add_session(p_unit)
    add_request_id(p_unit)
    p_unit.set_defaults(func=dispatch_unit)

    p_task = sub.add_parser(
        "task",
        help="为任务建工作区（如需要）并启动执行者，计数 +1",
        description=(
            "当前必须位于所属 Unit 工作区、干净、任务状态 进行中。派生任务工作区/分支/基线"
            "（Unit 分支当前 HEAD）并调用 orca worktree create --json（工作区已存在则复用）"
            "与 orca agent launch --json。成功回执后派工计数 +1；达到 3 次拒绝再派。"
        ),
    )
    p_task.add_argument("name", metavar="任务名")
    add_state(p_task)
    add_session(p_task)
    add_request_id(p_task)
    p_task.set_defaults(func=dispatch_task)

    p_rebase = sub.add_parser(
        "rebase",
        help="在 Unit 工作区派执行者处理 <Unit>-rebase 任务（不建工作区、不计数）",
        description=(
            "接受 Unit 名（也接受 <Unit名>-rebase），派生任务名 <Unit名>-rebase、"
            "docs/tasks/<Unit名>-rebase.md、Unit 分支与 rebase 前 Unit HEAD 基线；"
            "不建任务工作区，在 Unit 工作区启动执行者，不写派工计数。"
        ),
    )
    p_rebase.add_argument("name", metavar="Unit名")
    add_state(p_rebase)
    add_session(p_rebase)
    add_request_id(p_rebase)
    p_rebase.set_defaults(func=dispatch_rebase)

    p_verify = sub.add_parser(
        "verify",
        help="派验证者：取对象工作区 HEAD/porcelain 快照，校验席位并记录 attempts",
        description=(
            "对象类型 task 要求任务状态 待验证；unit 要求 Unit 状态 进行中。"
            "默认按 SEATS 顺位自动选席；新开整轮 verify_round +1；同轮补位用 "
            "--same-round 且不递增，--replace <原席位> 时由脚本推导下一合法席。"
            "席位不可用、退出无终稿或有效超时均落盘可核查原因。"
        ),
    )
    p_verify.add_argument("kind", choices=("task", "unit"))
    p_verify.add_argument("name", metavar="对象名")
    p_verify.add_argument(
        "--seat", action="append", default=None, metavar="SEAT",
        help="显式验证席位规范串（schema.SEATS 之一），省略时按 SEATS 顺位推导",
    )
    p_verify.add_argument(
        "--same-round", action="store_true",
        help="同轮补位，不递增 verify_round，快照必须与当前轮一致",
    )
    p_verify.add_argument(
        "--replace", metavar="SEAT",
        help="同轮补位时被替换的当前轮生效席位",
    )
    p_verify.add_argument(
        "--replace-reason", default=None,
        help="同轮补位原因，作为补位批准绑定的字段",
    )
    p_verify.add_argument(
        "--executor-family", default=EXECUTOR_FAMILY,
        help=f"执行者模型家族，用于计算降级组合（默认 {EXECUTOR_FAMILY}）",
    )
    add_state(p_verify)
    add_session(p_verify)
    add_request_id(p_verify)
    p_verify.set_defaults(func=dispatch_verify)

    p_read = sub.add_parser(
        "read",
        help="按落盘 handle 读终端；验证 handle 收结论前校验 HEAD 快照",
        description=(
            "从 state 校验 handle 已落盘；验证 handle 读结论前在派工时同一对象工作区"
            "重取 HEAD（及 porcelain）必须等于当前轮快照，否则拒绝收结论。"
        ),
    )
    p_read.add_argument("handle")
    add_state(p_read)
    add_session(p_read)
    p_read.set_defaults(func=cmd_read)

    p_send = sub.add_parser(
        "send",
        help="按落盘 handle 向终端发送输入",
        description="校验 handle 已落盘后调用 orca terminal send --enter。",
    )
    p_send.add_argument("handle")
    p_send.add_argument("--text", required=True)
    add_state(p_send)
    add_session(p_send)
    p_send.set_defaults(func=cmd_send)

    p_wait = sub.add_parser(
        "wait",
        help="薄包装 sleep <秒数> && orca agent list --json（最短 120s）",
        description="只做 sleep + orca agent list，不做超时判定或补位逻辑。",
    )
    p_wait.add_argument("seconds", type=int, metavar="秒数")
    p_wait.set_defaults(func=cmd_wait)

    p_backfill = sub.add_parser(
        "backfill",
        help="从本尝试收取的最终事件与 state 当前轮回填对象 §6（不提交）",
        description=(
            "读取 state 当前轮 verify_round、生效席位、verify_snapshot.head、采信终稿"
            "的结论/证据/阻塞项并写入对象 §6。拒绝手填 SHA、轮次、结论与证据。"
        ),
    )
    p_backfill.add_argument("kind", choices=("task", "unit"))
    p_backfill.add_argument("name", metavar="对象名")
    p_backfill.add_argument(
        "--verdict", "--conclusion", action="append", metavar="席位=结论",
        help=f"每个生效席位的结论（{' 或 '.join(schema.VERDICT)}），可重复",
    )
    p_backfill.add_argument("--decision", help="任务决定，首词 合并 或 退回")
    p_backfill.add_argument("--basis", help="任务 §6 逐条依据")
    p_backfill.add_argument("--evidence", help="Unit §6 验收结论与证据")
    p_backfill.add_argument("--issues", help="§6 另外发现的问题")
    p_backfill.add_argument("--commit", help=argparse.SUPPRESS)
    p_backfill.add_argument("--sha", help=argparse.SUPPRESS)
    p_backfill.add_argument("--已验证提交", dest="yjyz", help=argparse.SUPPRESS)
    p_backfill.add_argument("--round", help=argparse.SUPPRESS)
    p_backfill.add_argument("--verify-round", dest="verify_round", help=argparse.SUPPRESS)
    add_state(p_backfill)
    add_session(p_backfill)
    p_backfill.set_defaults(func=cmd_backfill)

    p_reconcile = sub.add_parser(
        "reconcile",
        help="重启后对账：硬截止、丢失回执、未证实停止与旧 handle/PTY 观察",
        description=(
            "先对账未兑现/回执丢失启动与待确认取消，再记录 handle 消失与 PTY 关闭"
            "（不当作运行停止确认）；未证实停止继续占位并上报。"
        ),
    )
    p_reconcile.add_argument(
        "--request-id", default=None, metavar="ID",
        help="只查询或重试指定启动请求 ID",
    )
    add_state(p_reconcile)
    p_reconcile.set_defaults(func=cmd_reconcile)

    p_cancel = sub.add_parser(
        "cancel",
        help="撤销尝试采信资格并发送取消请求，持久化停止回执或未证实占位",
    )
    p_cancel.add_argument("attempt_id", metavar="尝试ID")
    p_cancel.add_argument("--reason", default=None, help="取消原因")
    add_state(p_cancel)
    add_session(p_cancel)
    p_cancel.set_defaults(func=cmd_cancel)

    p_collect = sub.add_parser(
        "collect",
        help="从本尝试终端收取最终事件并记录来源；缺少证据时暴露缺口与可用材料",
    )
    p_collect.add_argument("attempt_id", metavar="尝试ID")
    add_state(p_collect)
    add_session(p_collect)
    p_collect.set_defaults(func=cmd_collect)

    p_finalize = sub.add_parser(
        "finalize",
        help="消费从本尝试收取的最终事件并原子登记终稿，首份终稿获胜并取消竞争尝试",
    )
    p_finalize.add_argument("attempt_id", metavar="尝试ID")
    p_finalize.add_argument("--event", default=None, metavar="JSON", help=argparse.SUPPRESS)
    p_finalize.add_argument("--event-file", default=None, metavar="PATH", help=argparse.SUPPRESS)
    add_state(p_finalize)
    add_session(p_finalize)
    p_finalize.set_defaults(func=cmd_finalize)

    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = args.func(args)
    except DispatchError as exc:
        print(f"orca_dispatch: {exc}", file=sys.stderr)
        return 1
    if result is not None:
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
