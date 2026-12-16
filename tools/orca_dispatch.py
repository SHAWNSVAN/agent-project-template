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
import json
import os
import re
import subprocess
import sys
import tempfile
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import schema
import check_docs

# 本机配置：以下 agent / model / effort 与席位命令都是占位示例，
# 落地时按本机 harness、模型与套餐改。席位串须与 schema.SEATS 一致，
# 家族映射在 schema.MODEL_FAMILY；最后两席与执行者同家族，是降级席位。
EXECUTOR_FAMILY = "executor-family"
ORCHESTRATOR_AGENT = "pi"
ORCHESTRATOR_MODEL = "executor-model"
EXECUTOR_AGENT = "pi"
EXECUTOR_MODEL = "executor-model"
EFFORT = "high"
VALID_EXECUTOR_FAMILIES = tuple(sorted(set(schema.MODEL_FAMILY.values())))
SEAT_COMMANDS = {
    "Verifier-A (model-a)": (
        "Verifier A",
        "verifier-a --model model-a "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}。'",
    ),
    "Verifier-B (model-b)": (
        "Verifier B",
        "verifier-b --model model-b "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}。'",
    ),
    "Verifier-C (model-c)": (
        "Verifier C",
        "verifier-c --model model-c "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}。'",
    ),
    "Verifier-D (executor-model)": (
        "Verifier D",
        "verifier-d --model executor-model "
        "'按 docs/roles/verifier.md 复核 {doc}，基线 {base}，候选 {cand}。'",
    ),
    "Executor (executor-model)": (
        "Executor",
        "executor --model executor-model "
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


def parse_launch_receipt(receipt, expected_branch, expected_head=None):
    handle = receipt_handle(receipt)
    branch = normalize_branch(receipt_field(
        receipt, ("branch", "branch_name", "branchName", "ref")
    ))
    if not branch:
        fail(f"orca agent launch 回执缺少分支：{receipt!r}")
    if branch != expected_branch:
        fail(f"orca agent launch 回执分支不符：回执 {branch}，应为 {expected_branch}。")
    head = receipt_field(receipt, ("head", "head_sha", "headSha", "commit", "sha"))
    if not head:
        fail(f"orca agent launch 回执缺少 HEAD：{receipt!r}")
    if expected_head is not None and head != expected_head:
        fail(f"orca agent launch 回执 HEAD 不符：回执 {head}，应为 {expected_head}。")
    return handle


# ---------------------------------------------------------------------------
# state.json：定位、加锁、原子读写

def default_state():
    return {"tasks": {}, "units": {}, "verify": {}}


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


def seat_command(seat, doc_rel, baseline, candidate):
    title, template = SEAT_COMMANDS[seat]
    return title, template.format(doc=doc_rel, base=baseline, cand=candidate)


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
    prompt = f"按 docs/roles/orchestrator.md 和 {doc_rel} 工作"
    receipt = run_orca([
        "agent", "launch",
        "--agent", ORCHESTRATOR_AGENT,
        "--model", ORCHESTRATOR_MODEL,
        "--effort", EFFORT,
        "--worktree", f"name:{unit}",
        "--surface", "terminal",
        "--prompt", prompt,
        "--json",
    ], parse_json=True, cwd=root)
    handle = parse_launch_receipt(receipt, unit, head)
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    with state_lock(state_path):
        state = load_state(state_path)
        state.setdefault("units", {}).setdefault(unit, {})["terminal_handle"] = handle
        save_state_atomic(state_path, state)
    return {
        "command": "unit",
        "unit": unit,
        "branch": unit,
        "worktree": unit,
        "doc": doc_rel,
        "head": head,
        "baseline": baseline,
        "handle": handle,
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
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    with state_lock(state_path):
        state = load_state(state_path)
        task_entry = state.setdefault("tasks", {}).get(task, {})
        count = task_entry.get("executor_dispatch_count", 0)
        if not isinstance(count, int) or count < 0:
            fail(f"state 中 {task} 的派工计数非法：{count!r}")
        if count >= 3:
            fail(f"任务 {task} 已派执行者 {count} 次（达到 3 次上限），拒绝再派，请上报用户。")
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
            expected_launch_head = baseline
        else:
            worktree_name = task
            expected_launch_head = branch_head(root, task)
        prompt = f"按 docs/roles/executor.md 和 docs/tasks/{task}.md 工作"
        launch_receipt = run_orca([
            "agent", "launch",
            "--agent", EXECUTOR_AGENT,
            "--model", EXECUTOR_MODEL,
            "--effort", EFFORT,
            "--worktree", f"name:{worktree_name}",
            "--surface", "terminal",
            "--prompt", prompt,
            "--json",
        ], parse_json=True, cwd=root)
        handle = parse_launch_receipt(launch_receipt, task, expected_launch_head)
        task_entry = state.setdefault("tasks", {}).setdefault(task, {})
        task_entry["executor_dispatch_count"] = count + 1
        task_entry["terminal_handle"] = handle
        save_state_atomic(state_path, state)
    return {
        "command": "task",
        "task": task,
        "unit": unit,
        "branch": task,
        "worktree": task,
        "doc": f"docs/tasks/{task}.md",
        "baseline": baseline,
        "handle": handle,
        "dispatch_count": count + 1,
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
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)
    with state_lock(state_path):
        state = load_state(state_path)
        prompt = f"按 docs/roles/executor.md 和 docs/tasks/{task}.md 工作"
        receipt = run_orca([
            "agent", "launch",
            "--agent", EXECUTOR_AGENT,
            "--model", EXECUTOR_MODEL,
            "--effort", EFFORT,
            "--worktree", f"name:{unit}",
            "--surface", "terminal",
            "--prompt", prompt,
            "--json",
        ], parse_json=True, cwd=root)
        handle = parse_launch_receipt(receipt, unit, baseline)
        entry = state.setdefault("tasks", {}).setdefault(task, {})
        entry["terminal_handle"] = handle
        entry["rebase_baseline"] = baseline
        save_state_atomic(state_path, state)
    return {
        "command": "rebase",
        "unit": unit,
        "task": task,
        "branch": unit,
        "worktree": unit,
        "doc": f"docs/tasks/{task}.md",
        "baseline": baseline,
        "handle": handle,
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


def launch_verifier_terminal(root, worktree_name, seat, doc_rel, baseline, head):
    title, command = seat_command(seat, doc_rel, baseline, head)
    receipt = run_orca([
        "terminal", "create",
        "--worktree", f"name:{worktree_name}",
        "--title", title,
        "--command", command,
        "--keep-open",
        "--json",
    ], parse_json=True, cwd=root)
    return receipt_handle(receipt)


def record_verifier_attempt(
    state_path, state, entry, attempts, verify_round, seat, handle, head
):
    same_seat = [a for a in attempts if a.get("席位") == seat]
    attempt = {
        "轮次": verify_round,
        "席位": seat,
        "尝试序号": len(same_seat) + 1,
        "terminal_handle": handle,
        "快照 HEAD": head,
        "状态": "运行中",
        "结论": "",
        "是否生效": "是",
    }
    attempts.append(attempt)
    sync_current_verify(entry)
    save_state_atomic(state_path, state)
    return copy.deepcopy(attempt)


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
    state_path = resolve_state_path(args.state, unit_name=ctx["unit"], cwd=root)

    with state_lock(state_path):
        state = load_state(state_path)
        key = verify_key(kind, name)
        if args.same_round:
            entry = verify_entry(state, key)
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
            seats = validate_seat_strings(
                args.seat, complexity, require_count=False
            )
            if args.replace:
                if args.replace not in schema.SEATS:
                    fail(f"非法被补位席位：{args.replace}")
                eff = effective_attempts(data)
                target = [a for a in eff if a.get("席位") == args.replace]
                if not target:
                    fail(f"当前轮没有生效席位 {args.replace}，无需补位。")
                for attempt in target:
                    attempt["状态"] = "作废"
                    attempt["是否生效"] = "否"
            eff_before = effective_attempts(data)
            if len(eff_before) >= seat_count and not args.replace:
                fail(
                    f"当前轮已有 {len(eff_before)} 个生效席位；补位请用 --replace <失败席位> "
                    "明确同轮替换。"
                )
            for seat in seats:
                if any(a.get("席位") == seat for a in effective_attempts(data)):
                    fail(f"席位 {seat} 已在当前轮生效，不能重复追加。")
            final_seats = [a["席位"] for a in effective_attempts(data)] + seats
            if len(final_seats) > seat_count:
                fail(f"当前轮生效席位将超过 {seat_count} 个，拒绝补位。")
            validate_seat_strings(final_seats, complexity, require_count=False)
            if len(final_seats) != seat_count:
                fail(
                    f"补位后生效席位为 {len(final_seats)} 个，复杂机制={complexity} 需要 {seat_count} 个。"
                )
            families = [schema.MODEL_FAMILY[s] for s in final_seats]
            if len(final_seats) == 2 and families[0] == families[1]:
                fail("双验两席模型家族必须不同。")
            degraded, degradation_text = degradation_info(final_seats, executor_family)
            verify_round = entry["verify_round"]
            attempts = data["attempts"]
            new_attempts = []
            fill_worktree = name if kind == "task" else ctx["unit"]
            for idx, seat in enumerate(seats):
                try:
                    handle = launch_verifier_terminal(
                        root, fill_worktree, seat, ctx["doc_rel"], baseline, head
                    )
                except DispatchError as exc:
                    if new_attempts:
                        fail(
                            f"补位第 {idx + 1} 席 {seat} 创建验证终端失败：{exc}；"
                            "此前已创建的尝试与 handle 已逐席落盘保留。"
                        )
                    raise
                attempt = record_verifier_attempt(
                    state_path, state, entry, attempts, verify_round, seat, handle, head
                )
                new_attempts.append(attempt)
            effective = effective_attempts(round_data(entry, verify_round))
            result = {
                "command": "verify",
                "kind": kind,
                "object": name,
                "unit": ctx["unit"],
                "doc": ctx["doc_rel"],
                "worktree": name if kind == "task" else ctx["unit"],
                "baseline": baseline,
                "snapshot_head": old_snapshot["head"],
                "porcelain": old_snapshot.get("porcelain", ""),
                "verify_round": verify_round,
                "round_incremented": False,
                "same_round": True,
                "attempts": new_attempts,
                "effective_seats": [a["席位"] for a in effective],
                "degradation_combo": degraded,
                "降级组合": degradation_text,
                "state": str(state_path),
            }
            return result

        # 新开整轮
        seats = validate_seat_strings(args.seat, complexity, require_count=True)
        degraded, degradation_text = degradation_info(seats, executor_family)
        old_round = state.get("verify", {}).get(key, {}).get("verify_round", 0)
        if not isinstance(old_round, int) or old_round < 0:
            fail(f"state 中 {key} 的 verify_round 非法：{old_round!r}")
        verify_round = old_round + 1
        entry = verify_entry(state, key, create=True)
        entry["verify_round"] = verify_round
        round_entry = {
            "verify_snapshot": {"head": head, "porcelain": porcelain},
            "attempts": [],
        }
        entry.setdefault("rounds", {})[str(verify_round)] = round_entry
        attempts = round_entry["attempts"]
        launched_attempts = []
        worktree_name = name if kind == "task" else ctx["unit"]
        for idx, seat in enumerate(seats):
            try:
                handle = launch_verifier_terminal(
                    root, worktree_name, seat, ctx["doc_rel"], baseline, head
                )
            except DispatchError as exc:
                if launched_attempts:
                    fail(
                        f"派验证第 {idx + 1} 席 {seat} 创建验证终端失败：{exc}；"
                        "此前已创建的尝试与 handle 已逐席落盘保留。"
                    )
                raise
            attempt = record_verifier_attempt(
                state_path, state, entry, attempts, verify_round, seat, handle, head
            )
            launched_attempts.append(attempt)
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
            "degradation_combo": degraded,
            "降级组合": degradation_text,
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
                or attempt.get("状态") in ("作废", "失败")):
            fail(
                f"handle {args.handle} 对应尝试非生效（状态 {attempt.get('状态')}，"
                f"是否生效 {attempt.get('是否生效')}），拒绝收结论。"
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
                          ("verify_round", "--verify-round")):
        value = getattr(args, hidden, None)
        if value is not None:
            fail(f"拒绝手填 {label}：轮次与已验证提交一律由脚本从 state 当前轮读取。")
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
    state_path = resolve_state_path(args.state, unit_name=unit, cwd=root)

    critical = []

    def do_backfill(state):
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

        verdict_args = list(args.verdict or [])
        if not verdict_args:
            fail("回填需要为每个生效席位传入 --verdict '<席位>=<通过|不通过>'。")
        verdicts = {}
        for raw in verdict_args:
            if "=" in raw:
                seat, _, value = raw.partition("=")
                seat = seat.strip()
                value = value.strip()
            elif len(seats) == 1:
                seat = seats[0]
                value = raw.strip()
            else:
                fail(f"--verdict 需要格式 '座位=结论'，收到：{raw!r}")
            if seat not in schema.SEATS:
                fail(f"--verdict 中的席位不是规范席位：{seat!r}")
            if value not in schema.VERDICT:
                fail(f"--verdict 结论非法：{value!r}（应为 {' 或 '.join(schema.VERDICT)}）")
            if seat in verdicts:
                fail(f"--verdict 中席位重复：{seat}")
            verdicts[seat] = value
        if set(verdicts) != set(seats):
            missing = sorted(set(seats) - set(verdicts))
            extra = sorted(set(verdicts) - set(seats))
            fail(f"--verdict 与当前轮生效席位不一致：缺少 {missing}，多出 {extra}。")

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

        basis = args.basis
        evidence = args.evidence if args.evidence is not None else basis
        issues = args.issues
        if basis is None:
            basis = ""
        if evidence is None:
            evidence = ""
        if issues is None:
            issues = "无"

        ordered = sorted(
            effective, key=lambda a: schema.SEATS.index(a["席位"])
        )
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
        critical.append({
            "round": verify_round,
            "seats": seats,
            "verdicts": verdicts,
            "commit": commit,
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
    p_rebase.set_defaults(func=dispatch_rebase)

    p_verify = sub.add_parser(
        "verify",
        help="派验证者：取对象工作区 HEAD/porcelain 快照，校验席位并记录 attempts",
        description=(
            "对象类型 task 要求任务状态 待验证；unit 要求 Unit 状态 进行中。"
            "新开整轮 verify_round +1；同轮补位用 --same-round 且不递增，"
            "可用 --replace <原席位> 替换失败席位。座位由调用方传入，脚本不探测可用性、不自动选席。"
        ),
    )
    p_verify.add_argument("kind", choices=("task", "unit"))
    p_verify.add_argument("name", metavar="对象名")
    p_verify.add_argument(
        "--seat", action="append", required=True, metavar="SEAT",
        help="验证席位规范串（schema.SEATS 之一），可重复",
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
        "--executor-family", default=EXECUTOR_FAMILY,
        help=f"执行者模型家族，用于计算降级组合（默认 {EXECUTOR_FAMILY}）",
    )
    add_state(p_verify)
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
    p_read.set_defaults(func=cmd_read)

    p_send = sub.add_parser(
        "send",
        help="按落盘 handle 向终端发送输入",
        description="校验 handle 已落盘后调用 orca terminal send --enter。",
    )
    p_send.add_argument("handle")
    p_send.add_argument("--text", required=True)
    add_state(p_send)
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
        help="从 state 当前轮回填对象 §6（脚本写完整 40 位 SHA，不提交）",
        description=(
            "读取 state 当前轮 verify_round、生效席位、verify_snapshot.head，"
            "结合 --verdict 与免费文本写入对象 §6。拒绝手填 SHA/轮次，只写文件不创建提交。"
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
    p_backfill.set_defaults(func=cmd_backfill)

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
