#!/usr/bin/env python3
"""orca 工作流 merge 入口：合并闸门与集成校验。

只做机械校验与 fast-forward 合并：
- 任务合并（task -> Unit 分支）：候选 SHA 取 state 当前轮验证快照 HEAD，
  合并时任务分支 HEAD 可含「验证后纯文档提交」，校验通过后在 Unit 工作区
  `git merge --ff-only`。
- Unit 合并（Unit -> main）：候选 SHA 取 state 当前轮验证快照 HEAD，
  Unit 分支 HEAD 可含「验证后纯文档提交」（§5/§6 与 状态 进行中->待合并），
  校验通过后在 main 工作区 `git merge --ff-only`。

脚本不改写任何文档、不创建提交、不解决冲突，不自动判断批准真伪。
退出码：0 成功；1 校验/运行失败；2 用法错误。
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))

import schema
import check_docs
import orca_dispatch as dispatch
from orca_dispatch import DispatchError


class MergeError(Exception):
    pass


def fail(message):
    raise MergeError(message)


SHA40 = re.compile(r"^[0-9a-fA-F]{40}$")
FIRST_WORD = re.compile(r"^([^\s，。；、：:,.;!?！？（）()\[\]【】]+)")
HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


# ---------------------------------------------------------------------------
# git 辅助

def is_ancestor(root, ancestor, descendant):
    proc = subprocess.run(
        ["git", "-C", str(root), "merge-base", "--is-ancestor", ancestor, descendant],
        capture_output=True, text=True,
    )
    return proc.returncode == 0


def ref_exists(root, ref):
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet",
         f"{ref}^{{commit}}"],
        capture_output=True, text=True,
    )
    return proc.returncode == 0


def git_object_exists(root, spec):
    proc = subprocess.run(
        ["git", "-C", str(root), "rev-parse", "--verify", "--quiet", spec],
        capture_output=True, text=True,
    )
    if proc.returncode == 0:
        return True
    if proc.returncode == 1 and not proc.stderr.strip():
        return False
    detail = proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}"
    print(
        f"orca_merge: git 存在性探针失败：rev-parse --verify --quiet {spec}：{detail}",
        file=sys.stderr,
    )
    raise DispatchError(f"git rev-parse --verify --quiet {spec} 失败：{detail}")


def resolve_commit(root, ref):
    out = dispatch.git(
        root, "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}"
    ).strip()
    if not SHA40.fullmatch(out):
        fail(f"引用 {ref} 无法解析为 40 位 commit：{out!r}")
    return out


def diff_paths(root, old, new):
    out = dispatch.git(
        root, "diff", "--name-only", "-z", "--no-renames", old, new, "--"
    )
    return sorted(path for path in out.split("\0") if path)


def diff_hunks(root, old, new, path):
    out = dispatch.git(
        root, "diff", "-U0", "--no-color", "--no-ext-diff", "--no-renames",
        old, new, "--", path,
    )
    hunks = []
    for line in out.splitlines():
        m = HUNK.match(line)
        if not m:
            continue
        old_start = int(m.group(1))
        old_count = int(m.group(2)) if m.group(2) is not None else 1
        new_start = int(m.group(3))
        new_count = int(m.group(4)) if m.group(4) is not None else 1
        hunks.append({
            "old_start": old_start, "old_count": old_count,
            "new_start": new_start, "new_count": new_count,
            "header": line,
        })
    return hunks


def tree_lines(root, ref, path):
    if not git_object_exists(root, f"{ref}:{path}"):
        return None
    try:
        out = dispatch.git(root, "show", f"{ref}:{path}")
    except DispatchError as exc:
        print(f"orca_merge: 读取 {ref}:{path} 失败：{exc}", file=sys.stderr)
        raise
    return out.splitlines()


def list_tree_files(root, ref, prefix):
    if not git_object_exists(root, f"{ref}^{{commit}}"):
        return []
    try:
        out = dispatch.git(
            root, "ls-tree", "-r", "--name-only", "-z", ref, "--", prefix
        )
    except DispatchError as exc:
        print(f"orca_merge: 列出 {ref}:{prefix} 失败：{exc}", file=sys.stderr)
        raise
    return [p for p in out.split("\0") if p]


# ---------------------------------------------------------------------------
# 文档结构辅助

def allowed_ranges_in_sections(lines, section_nums):
    if not lines:
        return []
    _, spans = check_docs.split_sections(lines)
    ranges = []
    for num in section_nums:
        for start, end in spans.get(num, []):
            if start + 1 <= end:
                ranges.append((start + 1, end))
    return ranges


def allowed_ranges_after_heading(lines, section_num):
    if not lines:
        return []
    _, spans = check_docs.split_sections(lines)
    entries = spans.get(section_num)
    if not entries:
        return []
    start, _ = entries[0]
    first = start + 2
    last = len(lines)
    if first <= last:
        return [(first, last)]
    return []


def in_ranges(lineno, ranges):
    return any(start <= lineno <= end for start, end in ranges)


def status_line_main(line):
    if not line.startswith("状态："):
        return None
    return check_docs.parse_status_main(line[len("状态："):])


def hunk_violations(root, old_ref, new_ref, path, old_lines, new_lines,
                    old_ranges, new_ranges, *, status_transition=None, label):
    errors = []
    if old_lines is not None:
        header_end_old, _ = check_docs.split_sections(old_lines)
    else:
        header_end_old = 0
    if new_lines is not None:
        header_end_new, _ = check_docs.split_sections(new_lines)
    else:
        header_end_new = 0

    for hunk in diff_hunks(root, old_ref, new_ref, path):
        old_nums = (list(range(hunk["old_start"],
                               hunk["old_start"] + hunk["old_count"]))
                    if hunk["old_count"] > 0 else [])
        new_nums = (list(range(hunk["new_start"],
                               hunk["new_start"] + hunk["new_count"]))
                    if hunk["new_count"] > 0 else [])
        if status_transition and len(old_nums) == 1 and len(new_nums) == 1:
            old_no, new_no = old_nums[0], new_nums[0]
            if (old_lines is not None and new_lines is not None
                    and 1 <= old_no <= len(old_lines)
                    and 1 <= new_no <= len(new_lines)
                    and old_no <= header_end_old
                    and new_no <= header_end_new):
                old_main = status_line_main(old_lines[old_no - 1])
                new_main = status_line_main(new_lines[new_no - 1])
                if (old_main == status_transition[0]
                        and new_main == status_transition[1]):
                    continue
        bad_old = [n for n in old_nums if not in_ranges(n, old_ranges)]
        bad_new = [n for n in new_nums if not in_ranges(n, new_ranges)]
        if bad_old or bad_new:
            errors.append(
                f"{label} 越界：{path} hunk {hunk['header']} "
                f"旧侧越界行={bad_old} 新侧越界行={bad_new}"
            )
    return errors


def parse_glob_field(lines, name, section_num, allow_none=False):
    _, spans = check_docs.split_sections(lines)
    entries = spans.get(section_num, [])
    if not entries:
        return None
    start, end = entries[0]
    occ = check_docs.field_lines_any(lines, name, start, end)
    if len(occ) != 1:
        return None
    idx, dashed, value = occ[0]
    if dashed or value.strip() != "":
        return None
    items = []
    pos = idx + 1
    while pos < end and lines[pos].startswith("- "):
        items.append(lines[pos][2:])
        pos += 1
    if not items:
        return None
    if allow_none and items == ["无"]:
        return []
    for item in items:
        if item == "无" or check_docs.glob_error(item):
            return None
    return items


def extract_approval_scope(lines):
    _, spans = check_docs.split_sections(lines)
    entries = spans.get(3, [])
    if not entries:
        return None
    start, end = entries[0]
    occ = check_docs.field_lines_any(lines, "治理批准", start, end)
    if len(occ) != 1:
        return None
    idx, dashed, value = occ[0]
    if dashed:
        return None
    m = re.fullmatch(
        r"范围：(.+)；批准：(.+)；时间：(\d{4}-\d{2}-\d{2})", value.strip()
    )
    if not m:
        return None
    scope_items = m.group(1).split("、")
    if not scope_items:
        return None
    if any(item == "" or item == "无" or check_docs.glob_error(item)
           for item in scope_items):
        return None
    return scope_items


def parse_section6(lines, kind, rel):
    header_end, spans = check_docs.split_sections(lines)
    entries = spans.get(6)
    if not entries:
        fail(f"§6 校验失败：{rel} 缺少 §6 标题")
    if len(entries) > 1:
        fail(f"§6 校验失败：{rel} 出现多个 §6 标题")
    start, end = entries[0]
    round_occ = []
    record_occ = []
    decision_occ = []
    for idx in range(start, end):
        line = lines[idx]
        m = re.match(r"^验证轮次：(.*)$", line)
        if m:
            round_occ.append((idx, m.group(1)))
        m = re.match(r"^验证记录：(.*)$", line)
        if m:
            record_occ.append((idx, m.group(1)))
        if kind == "task":
            m = re.match(r"^决定：(.*)$", line)
            if m:
                decision_occ.append((idx, m.group(1)))
    if len(round_occ) != 1:
        fail(f"§6 校验失败：{rel} 验证轮次 缺失或重复（{len(round_occ)} 处）")
    round_text = round_occ[0][1].strip()
    if not re.fullmatch(r"[1-9]\d*", round_text):
        fail(f"§6 校验失败：{rel} 验证轮次 格式非法：{round_text!r}")
    verify_round = int(round_text)
    if len(record_occ) != 1:
        fail(f"§6 校验失败：{rel} 验证记录 缺失或重复（{len(record_occ)} 处）")
    if record_occ[0][1].strip() != "":
        fail(f"§6 校验失败：{rel} 验证记录 字段行必须为空")
    parse_errors = []
    blocks, group_count = check_docs.parse_record_blocks(
        lines, record_occ[0][0], end, rel, parse_errors
    )
    if parse_errors:
        fail("§6 验证记录 格式失败：\n" + "\n".join(f"  {e}" for e in parse_errors))
    if group_count == 0 or not blocks:
        fail(f"§6 校验失败：{rel} 验证记录 没有记录块")
    decision = None
    decision_first = None
    if kind == "task":
        if len(decision_occ) != 1:
            fail(f"§6 校验失败：{rel} 决定 缺失或重复（{len(decision_occ)} 处）")
        decision = decision_occ[0][1].strip()
        if not decision:
            fail(f"§6 校验失败：{rel} 决定 不能为空")
        m = FIRST_WORD.match(decision)
        decision_first = m.group(1) if m else ""
        if decision_first not in ("合并", "退回"):
            fail(
                f"§6 校验失败：{rel} 决定 首词必须为 合并 或 退回，"
                f"当前：{decision_first!r}"
            )
    return {
        "round": verify_round,
        "blocks": blocks,
        "decision": decision,
        "decision_first": decision_first,
    }


# ---------------------------------------------------------------------------
# glob 与治理命中

_GLOB_CACHE = {}


def glob_regex(pattern):
    cached = _GLOB_CACHE.get(pattern)
    if cached is not None:
        return cached
    pat = pattern + "**" if pattern.endswith("/") else pattern
    out = []
    i = 0
    while i < len(pat):
        if pat.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pat.startswith("**", i):
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        elif pat[i] == "[":
            j = pat.find("]", i + 1)
            if j == -1:
                out.append(r"\[")
                i += 1
            else:
                body = pat[i + 1:j]
                if body.startswith("!"):
                    body = "^" + body[1:]
                out.append("[" + body + "]")
                i = j + 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    compiled = re.compile("^" + "".join(out) + "$")
    _GLOB_CACHE[pattern] = compiled
    return compiled


def matches_glob(path, pattern):
    return bool(glob_regex(pattern).match(path))


def matches_any(path, globs):
    return any(matches_glob(path, g) for g in (globs or []))


def is_governance_path(path):
    return any(
        path == rule or (rule.endswith("/") and path.startswith(rule))
        for rule in schema.GOVERNANCE
    )


# ---------------------------------------------------------------------------
# 上下文与状态

def resolve_context(kind, name, state_arg):
    dispatch.validate_primary_key(name)
    root = dispatch.git_root()
    object_root = dispatch.find_worktree(root, name)
    label = ("任务工作区 " if kind == "task" else "Unit 工作区 ") + name
    dispatch.verify_worktree_branch(object_root, name, label)
    object_head = dispatch.worktree_head(object_root)
    head = dispatch.branch_head(root, name)
    if object_head != head:
        fail(
            f"{label} 当前 HEAD {object_head} 与分支 {name} HEAD {head} 不一致，"
            "请先切到分支最新提交。"
        )
    doc = dispatch.validate_doc_full(object_root, kind, name)
    doc_rel = f"docs/{'units' if kind == 'unit' else 'tasks'}/{name}.md"
    if kind == "task":
        unit = doc["unit"]
        unit_root = dispatch.find_worktree(root, unit)
        dispatch.verify_worktree_branch(unit_root, unit, f"Unit 工作区 {unit}")
        main_root = None
    else:
        unit = name
        unit_root = object_root
        main_root = dispatch.find_worktree(root, "main")
        if dispatch.current_branch(main_root) != "main":
            fail(f"main 工作区当前分支为 {dispatch.current_branch(main_root)}，应为 main。")
    state_path = dispatch.resolve_state_path(
        state_arg, unit_name=unit, cwd=root
    )
    return {
        "root": root,
        "kind": kind,
        "name": name,
        "unit": unit,
        "object_root": object_root,
        "object_head": object_head,
        "unit_root": unit_root,
        "main_root": main_root,
        "doc": doc,
        "doc_rel": doc_rel,
        "state_path": state_path,
    }


def load_state_for_merge(path):
    path = Path(path)
    if not path.exists():
        fail(f"state 缺失：{path}")
    if path.is_dir():
        fail(f"state 不可读：路径是目录 {path}")
    try:
        text = path.read_text(encoding="utf-8")
        data = json.loads(text)
    except (OSError, json.JSONDecodeError) as exc:
        fail(f"state 不可读：{path}：{exc}")
    if not isinstance(data, dict):
        fail(f"state 不可读：顶层不是 JSON object：{path}")
    return data


def format_porcelain_diff(expected, actual):
    expected_lines = expected.splitlines() if expected else []
    actual_lines = actual.splitlines() if actual else []
    return (
        "快照失效：对象工作区当前 porcelain 与验证快照不一致：\n"
        f"  快照={expected_lines!r}\n"
        f"  当前={actual_lines!r}"
    )


def check_state_consistency(ctx, doc, s6, state):
    errors = []
    kind, name = ctx["kind"], ctx["name"]
    key = f"{kind}:{name}"
    vstore = state.get("verify")
    if not isinstance(vstore, dict):
        return None, None, [f"state 一致性失败：state 缺少 verify 表（{ctx['state_path']}）"]
    entry = vstore.get(key)
    if not isinstance(entry, dict):
        return None, None, [
            f"state 一致性失败：state 缺少验证对象 {key} 的当前轮记录"
            f"（{ctx['state_path']}）"
        ]
    verify_round = entry.get("verify_round")
    if (not isinstance(verify_round, int) or isinstance(verify_round, bool)
            or verify_round < 1):
        return None, None, [
            f"state 一致性失败：{key} verify_round 非法：{verify_round!r}"
        ]
    if s6 is not None and s6["round"] != verify_round:
        errors.append(
            f"§6 与 state 不一致：验证轮次 文档={s6['round']} "
            f"state verify_round={verify_round}"
        )
    data = None
    rounds = entry.get("rounds")
    if isinstance(rounds, dict) and str(verify_round) in rounds:
        data = rounds[str(verify_round)]
    elif entry.get("verify_snapshot") is not None and entry.get("attempts") is not None:
        data = {
            "verify_snapshot": entry.get("verify_snapshot"),
            "attempts": entry.get("attempts"),
        }
    if not isinstance(data, dict):
        errors.append(
            f"state 一致性失败：state 缺少 {key} 第 {verify_round} 轮记录"
        )
        return None, None, errors
    snapshot = data.get("verify_snapshot")
    if not isinstance(snapshot, dict):
        errors.append(
            f"state 快照失效：{key} 第 {verify_round} 轮缺少 verify_snapshot"
        )
        return None, None, errors
    head = snapshot.get("head")
    porcelain = snapshot.get("porcelain")
    candidate = None
    if not isinstance(head, str) or not SHA40.fullmatch(head):
        errors.append(
            f"state 快照失效：{key} 第 {verify_round} 轮 "
            f"verify_snapshot.head 不是完整 40 位 SHA：{head!r}"
        )
    else:
        try:
            resolved = resolve_commit(ctx["root"], head)
            candidate = resolved
            if resolved.lower() != head.lower():
                errors.append(
                    f"state 快照失效：verify_snapshot.head {head} "
                    f"解析为 {resolved} 不一致"
                )
        except (DispatchError, MergeError) as exc:
            errors.append(
                f"state 快照失效：verify_snapshot.head {head} 不是可解析 commit：{exc}"
            )
    if not isinstance(porcelain, str):
        errors.append(
            f"state 快照失效：{key} 第 {verify_round} 轮 "
            f"verify_snapshot.porcelain 缺失或非字符串：{porcelain!r}"
        )
    else:
        actual_porcelain = "\n".join(
            dispatch.porcelain_lines(ctx["object_root"], exclude_state_dir=False)
        )
        if actual_porcelain != porcelain:
            errors.append(format_porcelain_diff(porcelain, actual_porcelain))

    attempts = data.get("attempts", [])
    if not isinstance(attempts, list):
        errors.append(f"state 一致性失败：{key} 第 {verify_round} 轮 attempts 非数组")
        attempts = []
    effective = [
        a for a in attempts
        if isinstance(a, dict)
        and a.get("轮次") == verify_round
        and a.get("是否生效") == "是"
    ]
    expected_seats = dispatch.expected_seats(doc["complexity"])
    if len(effective) != expected_seats:
        errors.append(
            f"state 一致性失败：{key} 第 {verify_round} 轮生效席位 "
            f"{len(effective)} 个（{[a.get('席位') for a in effective]}），"
            f"复杂机制={doc['complexity']} 需要 {expected_seats} 个"
        )
    for attempt in effective:
        attempt_head = attempt.get("快照 HEAD")
        if attempt_head is not None and attempt_head != head:
            errors.append(
                f"state 一致性失败：席位 {attempt.get('席位')} 尝试快照 HEAD "
                f"{attempt_head} 与当前轮 verify_snapshot.head {head} 不一致"
            )
        if attempt.get("结论") not in schema.VERDICT:
            errors.append(
                f"state 一致性失败：席位 {attempt.get('席位')} 结论非法："
                f"{attempt.get('结论')!r}"
            )
    if s6 is not None:
        blocks = s6["blocks"]
        if len(blocks) != expected_seats:
            errors.append(
                f"§6 与 state 不一致：§6 验证记录 块数={len(blocks)}，"
                f"复杂机制={doc['complexity']} 需要 {expected_seats} 条"
            )
        block_seats = [b["verifier"] for b in blocks]
        if len(set(block_seats)) != len(block_seats):
            errors.append(f"§6 与 state 不一致：§6 验证者 重复：{block_seats}")
        effective_seats = [a.get("席位") for a in effective]
        if set(block_seats) != set(effective_seats):
            errors.append(
                f"§6 与 state 不一致：席位集合 §6={sorted(block_seats)} "
                f"state 生效={sorted(str(x) for x in effective_seats)}"
            )
        effective_by_seat = {
            a.get("席位"): a.get("结论") for a in effective
        }
        for block in blocks:
            if block["commit"] != head:
                errors.append(
                    f"§6 与 state 不一致：验证者 {block['verifier']} "
                    f"已验证提交={block['commit']} state 快照 HEAD={head}"
                )
            expected_verdict = effective_by_seat.get(block["verifier"])
            if block["conclusion"] != expected_verdict:
                errors.append(
                    f"§6 与 state 不一致：验证者 {block['verifier']} "
                    f"结论 文档={block['conclusion']} state={expected_verdict!r}"
                )
        if len(block_seats) == 2:
            families = [schema.MODEL_FAMILY.get(s) for s in block_seats]
            if None in families:
                errors.append(
                    f"§6 校验失败：无法映射验证者模型家族：{block_seats}"
                )
            elif families[0] == families[1]:
                errors.append(
                    f"§6 校验失败：双验两席模型家族相同："
                    f"{block_seats[0]}={families[0]}, {block_seats[1]}={families[1]}"
                )
        if kind == "task" and s6["decision_first"] != "合并":
            errors.append(
                f"§6 校验失败：任务 决定 首词为 {s6['decision_first']!r}"
                f"（决定={s6['decision']!r}），仅 合并 放行合并"
            )
    return candidate, porcelain, errors


# ---------------------------------------------------------------------------
# 候选 diff：验证后纯文档提交与范围校验

def check_post_verify_diff(ctx, candidate, errors):
    root = ctx["root"]
    kind, name = ctx["kind"], ctx["name"]
    head = ctx["object_head"]
    if not is_ancestor(root, candidate, head):
        errors.append(
            f"快照失效：候选 SHA {candidate} 不是合并时 HEAD {head} 的祖先，"
            "拒绝依据旧结论合并（需新开验证轮次）"
        )
        return
    allowed_path = ctx["doc_rel"]
    changed = diff_paths(root, candidate, head)
    extra = [p for p in changed if p != allowed_path]
    if extra:
        errors.append(
            f"快照失效：候选到合并时 HEAD 的已提交 diff 包含非允许路径：{extra}"
            f"（只允许 {allowed_path}）"
        )
    if allowed_path in changed:
        old_lines = tree_lines(root, candidate, allowed_path)
        new_lines = tree_lines(root, head, allowed_path)
        if kind == "task":
            old_ranges = allowed_ranges_after_heading(old_lines, 6)
            new_ranges = allowed_ranges_after_heading(new_lines, 6)
            transition = None
        else:
            old_ranges = allowed_ranges_after_heading(old_lines, 5)
            new_ranges = allowed_ranges_after_heading(new_lines, 5)
            transition = ("进行中", "待合并")
        errors.extend(hunk_violations(
            root, candidate, head, allowed_path, old_lines, new_lines,
            old_ranges, new_ranges, status_transition=transition,
            label="验证后纯文档提交",
        ))


def unit_task_doc_paths(root, refs, unit):
    result = set()
    for ref in refs:
        for path in list_tree_files(root, ref, "docs/tasks"):
            if not path.endswith(".md"):
                continue
            stem = Path(path).stem
            if stem == "_template":
                continue
            lines = tree_lines(root, ref, path)
            if lines is None:
                continue
            occ = check_docs.top_level_field_lines(lines, "所属 Unit")
            if len(occ) == 1 and occ[0][1].strip() == unit:
                result.add(path)
    return result


def check_task_candidate_implicit_lines(root, base, candidate, path):
    old_lines = tree_lines(root, base, path)
    new_lines = tree_lines(root, candidate, path)
    old_ranges = allowed_ranges_in_sections(old_lines, (5, 6))
    new_ranges = allowed_ranges_in_sections(new_lines, (5, 6))
    return hunk_violations(
        root, base, candidate, path, old_lines, new_lines,
        old_ranges, new_ranges, status_transition=("进行中", "待验证"),
        label="任务候选隐含允许行",
    )


def check_scope(ctx, base, candidate, errors):
    root = ctx["root"]
    kind, name, unit = ctx["kind"], ctx["name"], ctx["unit"]
    lines = ctx["doc"]["lines"]
    can_modify = parse_glob_field(lines, "可以改", 2)
    cannot_touch = parse_glob_field(lines, "不能动", 2, allow_none=True)
    if not can_modify:
        errors.append(f"范围校验失败：{ctx['doc_rel']} §2 可以改 缺失或为空")
        return
    if cannot_touch is None:
        errors.append(f"范围校验失败：{ctx['doc_rel']} §2 不能动 缺失或格式非法")
        return
    changed = diff_paths(root, base, candidate)
    implicit_task_path = f"docs/tasks/{name}.md"
    if kind == "unit":
        unit_task_paths = unit_task_doc_paths(root, [base, candidate], unit)
        implicit_whole = {f"docs/units/{unit}.md", "docs/HANDOFF.md"} | unit_task_paths
    else:
        implicit_whole = set()
    for path in changed:
        if matches_any(path, cannot_touch):
            errors.append(
                f"范围校验失败：不能动 命中 {path}（不能动 优先，一律拒绝自动合并）"
            )
            continue
        if matches_any(path, can_modify):
            continue
        if kind == "task" and path == implicit_task_path:
            errors.extend(
                check_task_candidate_implicit_lines(root, base, candidate, path)
            )
            continue
        if kind == "unit" and path in implicit_whole:
            continue
        errors.append(
            f"范围校验失败：范围外路径 {path}"
            "（未命中 可以改 且非隐含允许，交编排者/用户处理，拒绝自动合并）"
        )


# ---------------------------------------------------------------------------
# 治理检查

def check_task_governance(ctx, base, candidate, errors):
    root = ctx["root"]
    changed = diff_paths(root, base, candidate)
    hits = [p for p in changed if is_governance_path(p)]
    if not hits:
        return []
    lines = ctx["doc"]["lines"]
    auth = parse_glob_field(lines, "治理授权路径", 3)
    approval = extract_approval_scope(lines)
    missing = []
    if auth is None:
        missing.append("治理授权路径")
    if approval is None:
        missing.append("治理批准")
    if missing:
        errors.append(
            "治理拦截：任务候选命中 GOVERNANCE 路径 "
            + ", ".join(hits)
            + "，但缺少或格式非法的字段："
            + "、".join(missing)
            + "（只列命中与差异，不代判批准）"
        )
    uncovered_auth = []
    uncovered_approval = []
    if auth is not None:
        uncovered_auth = [p for p in hits if not matches_any(p, auth)]
    if approval is not None:
        uncovered_approval = [p for p in hits if not matches_any(p, approval)]
    if uncovered_auth:
        errors.append(
            "治理拦截：命中路径未被 治理授权路径 覆盖："
            f"{uncovered_auth}（治理授权路径={auth}，命中={hits}）"
        )
    if uncovered_approval:
        errors.append(
            "治理拦截：命中路径未被 治理批准.范围 覆盖："
            f"{uncovered_approval}（治理批准范围={approval}，命中={hits}）"
        )
    return hits


def parse_status_of_lines(lines):
    occ = check_docs.top_level_field_lines(lines, "状态")
    if len(occ) != 1:
        return None
    return check_docs.parse_status_main(occ[0][1])


def parse_task_doc_governance(lines):
    info = {
        "status": parse_status_of_lines(lines),
        "decision_first": None,
        "verified_commit": None,
        "auth": parse_glob_field(lines, "治理授权路径", 3),
        "approval": extract_approval_scope(lines),
    }
    _, spans = check_docs.split_sections(lines)
    entries = spans.get(6)
    if entries:
        start, end = entries[0]
        for idx in range(start, end):
            m = re.match(r"^决定：(.*)$", lines[idx])
            if m:
                first = FIRST_WORD.match(m.group(1).strip())
                info["decision_first"] = first.group(1) if first else ""
                break
        record_occ = []
        for idx in range(start, end):
            if re.match(r"^验证记录：(.*)$", lines[idx]):
                record_occ.append(idx)
        if len(record_occ) == 1:
            dummy = []
            blocks, _ = check_docs.parse_record_blocks(
                lines, record_occ[0], end, "task-doc", dummy
            )
            commits = {b["commit"] for b in blocks}
            if (blocks and not dummy and len(commits) == 1
                    and SHA40.fullmatch(next(iter(commits)))):
                info["verified_commit"] = next(iter(commits))
    return info


def find_ff_merge_base(root, unit, task_head):
    ref = f"refs/heads/{unit}"
    if not git_object_exists(root, f"{ref}^{{commit}}"):
        return None
    try:
        out = dispatch.git(
            root, "reflog", "show", "--format=%H%x09%gs", ref
        )
    except DispatchError as exc:
        print(f"orca_merge: 读取 {ref} reflog 失败：{exc}", file=sys.stderr)
        raise
    entries = []
    for line in out.splitlines():
        if not line.strip():
            continue
        sha, sep, _ = line.partition("\t")
        if sep:
            entries.append(sha)
    for idx, sha in enumerate(entries):
        if sha == task_head and idx + 1 < len(entries):
            return entries[idx + 1]
    return None


def find_doc_add_commit(root, unit, doc_path):
    ref = f"refs/heads/{unit}"
    if not git_object_exists(root, f"{ref}^{{commit}}"):
        return None
    try:
        out = dispatch.git(
            root, "log", "--diff-filter=A", "--format=%H",
            ref, "--", doc_path
        )
    except DispatchError as exc:
        print(f"orca_merge: 读取 {ref} 中 {doc_path} 提交历史失败：{exc}", file=sys.stderr)
        raise
    commits = [c for c in out.splitlines() if c.strip()]
    if not commits:
        return None
    return commits[-1]


def resolve_task_verification_base(root, unit, task_name, doc_path):
    task_ref = f"refs/heads/{task_name}"
    if not ref_exists(root, task_ref):
        if task_name == f"{unit}-rebase":
            task_ref = f"refs/heads/{unit}"
        else:
            raise MergeError(f"找不到任务分支 refs/heads/{task_name}，无法计算 T 验证基线")
    task_head = resolve_commit(root, task_ref)
    unit_ref = f"refs/heads/{unit}"
    try:
        mb = dispatch.merge_base(root, task_ref, unit_ref)
    except DispatchError as exc:
        raise MergeError(f"无法计算任务 {task_name} 的 merge-base：{exc}")
    if mb != task_head:
        return mb
    recovered = find_ff_merge_base(root, unit, task_head)
    if recovered and ref_exists(root, recovered):
        return resolve_commit(root, recovered)
    added = find_doc_add_commit(root, unit, doc_path)
    if added:
        return added
    raise MergeError(
        f"无法确定任务 {task_name} 的验证基线（任务分支已合并到 {unit} 分支，"
        "且 reflog 与文档首次提交均不可用）"
    )


def check_unit_governance(ctx, base, candidate, errors):
    root = ctx["root"]
    unit = ctx["unit"]
    changed = diff_paths(root, base, candidate)
    hits = [p for p in changed if is_governance_path(p)]
    if not hits:
        return []
    head = ctx["object_head"]
    task_paths = unit_task_doc_paths(root, [head], unit)
    merged_tasks = []
    for path in sorted(task_paths):
        lines = tree_lines(root, head, path)
        if lines is None:
            continue
        info = parse_task_doc_governance(lines)
        if info["status"] != "已合并":
            continue
        task_name = Path(path).stem
        task = {
            "name": task_name,
            "path": path,
            "decision_first": info["decision_first"],
            "verified_commit": info["verified_commit"],
            "auth": info["auth"],
            "approval": info["approval"],
            "changed_paths": None,
            "unresolved": None,
        }
        if info["verified_commit"] is None:
            task["unresolved"] = "缺少可解析的 §6 已验证提交"
        else:
            try:
                commit = resolve_commit(root, info["verified_commit"])
                task_base = resolve_task_verification_base(root, unit, task_name, path)
                if not is_ancestor(root, task_base, commit):
                    raise MergeError(
                        f"T 验证基线 {task_base} 不是已验证提交 {commit} 的祖先"
                    )
                task["changed_paths"] = diff_paths(root, task_base, commit)
            except (DispatchError, MergeError) as exc:
                task["unresolved"] = str(exc)
        merged_tasks.append(task)

    unresolved = [t for t in merged_tasks if t["unresolved"]]
    for p in hits:
        if unresolved:
            detail = "；".join(f"{t['name']}: {t['unresolved']}" for t in unresolved)
            errors.append(
                f"治理拦截：Unit 候选命中 GOVERNANCE 路径 {p}，"
                f"但以下已合并任务无法校验候选 diff：{detail}"
            )
            continue
        touching = [t for t in merged_tasks if p in (t["changed_paths"] or [])]
        if not touching:
            errors.append(
                f"治理拦截：Unit 候选命中 GOVERNANCE 路径 {p}，"
                "但没有任何 状态=已合并 且 §6 决定首词 合并 的任务候选 diff 包含该路径"
                "（交用户裁决，不自动放行）"
            )
            continue
        for task in touching:
            reasons = []
            if task["decision_first"] != "合并":
                reasons.append(
                    f"§6 决定首词={task['decision_first']!r}（不是 合并）"
                )
            if task["auth"] is None:
                reasons.append("缺少 治理授权路径")
            elif not matches_any(p, task["auth"]):
                reasons.append(f"治理授权路径={task['auth']} 未覆盖")
            if task["approval"] is None:
                reasons.append("缺少 治理批准")
            elif not matches_any(p, task["approval"]):
                reasons.append(f"治理批准范围={task['approval']} 未覆盖")
            if reasons:
                errors.append(
                    f"治理拦截：Unit 路径 {p} 出现在已合并任务 "
                    f"{task['name']} 的候选 diff 中，但 {task['name']} 未授权覆盖："
                    + "；".join(reasons)
                )
    return hits


# ---------------------------------------------------------------------------
# 合并主流程

def run_merge(args):
    kind = args.kind
    name = args.name
    ctx = resolve_context(kind, name, args.state)
    doc = ctx["doc"]
    errors = []
    expected_status = "待验证" if kind == "task" else "待合并"
    if doc["status"] != expected_status:
        errors.append(
            f"状态校验失败：{ctx['doc_rel']} 状态为 {doc['status']}，"
            f"{'任务' if kind == 'task' else 'Unit'} 合并要求 {expected_status}"
        )
    s6 = None
    try:
        s6 = parse_section6(doc["lines"], kind, ctx["doc_rel"])
    except MergeError as exc:
        errors.append(str(exc))

    state = load_state_for_merge(ctx["state_path"])
    candidate, _, state_errors = check_state_consistency(ctx, doc, s6, state)
    errors.extend(state_errors)

    base = None
    if candidate is not None:
        check_post_verify_diff(ctx, candidate, errors)
        try:
            if kind == "task":
                base = dispatch.merge_base(
                    ctx["root"], f"refs/heads/{name}", f"refs/heads/{ctx['unit']}"
                )
            else:
                base = dispatch.merge_base(
                    ctx["root"], f"refs/heads/{name}", "refs/heads/main"
                )
            if not is_ancestor(ctx["root"], base, candidate):
                errors.append(
                    f"验证基线 {base} 不是候选 {candidate} 的祖先（快照失效）"
                )
            if not is_ancestor(ctx["root"], base, ctx["object_head"]):
                errors.append(
                    f"验证基线 {base} 不是合并时 HEAD {ctx['object_head']} 的祖先"
                )
        except DispatchError as exc:
            errors.append(f"验证基线计算失败：{exc}")
            base = None
        if base is not None:
            check_scope(ctx, base, candidate, errors)
            if kind == "task":
                governance_hits = check_task_governance(ctx, base, candidate, errors)
            else:
                governance_hits = check_unit_governance(ctx, base, candidate, errors)
        else:
            governance_hits = []
    else:
        governance_hits = []

    # 合并目标工作区与 fast-forward 预检查
    if kind == "task":
        target_root = ctx["unit_root"]
        target_branch = ctx["unit"]
    else:
        target_root = ctx["main_root"]
        target_branch = "main"
    target_dirty = dispatch.porcelain_lines(target_root, exclude_state_dir=True)
    if target_dirty:
        listing = ", ".join(target_dirty)
        errors.append(f"目标工作区不干净（{target_branch}）：{listing}")
    try:
        target_head = dispatch.branch_head(target_root, target_branch)
    except DispatchError as exc:
        errors.append(f"无法读取目标分支 {target_branch} HEAD：{exc}")
        target_head = None
    if target_head is not None and not is_ancestor(
        ctx["root"], target_head, ctx["object_head"]
    ):
        errors.append(
            f"非 fast-forward：目标分支 {target_branch} HEAD {target_head} "
            f"不是 {name} HEAD {ctx['object_head']} 的祖先；"
            "拒绝合并，请派执行者 rebase 到目标分支最新提交后重新验证"
        )

    if errors:
        fail("合并闸门拒绝：\n" + "\n".join(f"  {e}" for e in errors))

    # 全部机械校验通过后才调用 git merge --ff-only
    dispatch.git(target_root, "merge", "--ff-only", f"refs/heads/{name}")
    new_head = dispatch.worktree_head(target_root)
    if new_head != ctx["object_head"]:
        fail(
            f"内部错误：合并后 {target_branch} HEAD {new_head} "
            f"不等于 {name} HEAD {ctx['object_head']}"
        )
    post_merge = (
        "任务状态 待验证→已合并 由编排者在 Unit 工作区/Unit 分支提交；"
        "本脚本只做闸门与 fast-forward 合并，不自动改写文档。"
        if kind == "task"
        else "Unit 状态 待合并→已合并 与 docs/HANDOFF.md 由协调者更新；"
        "本脚本只做闸门与 fast-forward 合并，不自动改写文档。"
    )
    return {
        "command": "merge",
        "kind": kind,
        "object": name,
        "unit": ctx["unit"],
        "candidate": candidate,
        "merged_head": ctx["object_head"],
        "target_branch": target_branch,
        "new_head": new_head,
        "doc": ctx["doc_rel"],
        "governance_hits": governance_hits,
        "state": str(ctx["state_path"]),
        "merged": True,
        "post_merge": post_merge,
    }


def build_parser():
    parser = argparse.ArgumentParser(
        prog="orca_merge.py",
        description=(
            "orca 工作流 merge 入口：合并闸门与集成校验。先做全部机械校验"
            "（state/§6 一致性、候选与快照、验证后纯文档提交、范围、治理、"
            "目标工作区与 fast-forward 预检），任一失败非零退出且不做任何 git 改写；"
            "全部通过后才执行 git merge --ff-only。"
        ),
    )
    parser.add_argument(
        "--state", metavar="PATH", default=None,
        help="显式指定 state.json（优先于 ORCA_STATE_FILE 与 worktree 解析）",
    )
    sub = parser.add_subparsers(dest="kind", required=True)

    def add_state(p):
        p.add_argument(
            "--state", metavar="PATH", default=argparse.SUPPRESS,
            help="显式指定 state.json（等价于顶层 --state）",
        )

    p_task = sub.add_parser(
        "task",
        help="任务合并闸门：task 分支 -> Unit 分支（仅 fast-forward）",
        description=(
            "校验任务状态 待验证、§6 与 state 当前轮一致、候选 SHA 为合并时任务分支 "
            "HEAD 祖先、验证后纯文档 diff、同对象工作区 porcelain、范围与治理授权，"
            "全部通过后在 Unit 工作区 git merge --ff-only 任务分支。"
        ),
    )
    p_task.add_argument("name", metavar="任务名")
    add_state(p_task)

    p_unit = sub.add_parser(
        "unit",
        help="Unit 合并闸门：Unit 分支 -> main（仅 fast-forward）",
        description=(
            "校验 Unit 状态 待合并、§6 与 state 当前轮一致、候选 SHA 为合并时 Unit "
            "分支 HEAD 祖先、验证后纯文档 diff、同对象工作区 porcelain、范围与"
            "已合并任务授权覆盖，全部通过后在 main 工作区 git merge --ff-only Unit 分支。"
        ),
    )
    p_unit.add_argument("name", metavar="Unit名")
    add_state(p_unit)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        result = run_merge(args)
    except (MergeError, DispatchError) as exc:
        print(f"orca_merge: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
