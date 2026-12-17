#!/usr/bin/env python3
"""可客观验证的文档不变量检查。

范围：docs/*.md 与 docs/schema/*.md 中的规格档，按结构识别——首行有档头或
正文有 `§N` 锚点标题的档即受检；既无档头也无锚点的是操作指南（如 `_orca.md`、
`roles/`），不适用产品文档约束，整档跳过。判定不看文件名、不看文案关键词。
历史记录（tasks/、_archive/、notes/、experiments/）是证据，不是本检查的对象。

规则（依据 docs/CONTRIBUTING.md §1–§2）：
  H1  首行是 `<!-- doc:<id> | <kind> | deps:... | usedby:... | 摘要:... -->`
  A1  同一档内 `§N` 锚点唯一
  A3  标题层级一次最多升一级
  R1  `9.md§2`、`schema/经营§3` 引用解析到存在的文件与锚点
  R2  引用不带 `docs/` 前缀；不用「见上文」代替指针
  R3  裸 `§N` 解析到本档或档首声明的作用域档

引用判定只看结构：代码围栏与行内代码里的 `§N` 是字面量；行内代码里的
显式引用（`b.md§1`）仍校验；「见上文」被引号括起时是提及，不算指针。
没有按「禁止」「各档」等文案关键词跳过引用的分支。

用法：python3 tools/check_docs.py [repo-root]
退出码：0 无违规；1 有违规；2 用法/IO 错误。
"""
import fnmatch
import json
import re
import sys
from pathlib import Path

import workflow_schema as schema

ANCHOR = re.compile(r"^(#{1,4})\s+§(\d+(?:\.\d+)*)\s*(.*)$")
HEAD = re.compile(r"^(#{1,4})\s+\S")
HEADER = re.compile(r"^<!--\s*doc:\s*([^|]+?)\s*\|\s*([^|]+?)\s*\|(.*?)-->")
REF = re.compile(r"([\w./-]+)§(\d+(?:\.\d+)*)")
BARE = re.compile(r"§(\d+(?:\.\d+)*)")
SCOPE = re.compile(r"(?:下文\s*)?裸\s*`?§n`?\s*指\s*([^\s`，。；]+)")
CODE = re.compile(r"`[^`]*`")
MENTION = re.compile(r"「[^」]*」|“[^”]*”|『[^』]*』")
FIELDS = ("deps:", "usedby:", "摘要:")


def anchors(text):
    found = {}
    for no, line in enumerate(text.splitlines(), 1):
        m = ANCHOR.match(line)
        if m:
            found.setdefault(m.group(2), no)
    return found


def bare_scope(text, docs_root):
    """档首声明的裸 §n 作用域：返回 (target_text, label) 或 None。"""
    for line in text.splitlines()[:12]:
        m = SCOPE.search(line)
        if not m:
            continue
        raw = m.group(1).strip("`（）()")
        if raw in ("本档", "该档", "自身"):
            # 「真源 `schema/经营`，下文裸 §n 指该档」中的「该档」指向前文提及的档
            prior = re.findall(r"`([^`]+)`", line[: m.start()])
            for cand in reversed(prior):
                resolved = resolve_doc(docs_root, cand)
                if resolved is not None and resolved.exists():
                    return (resolved.read_text(encoding="utf-8"), cand)
            return (text, "self")
        target = resolve_doc(docs_root, raw)
        if target is not None and target.exists():
            return (target.read_text(encoding="utf-8"), raw)
    return None


def resolve_doc(docs_root: Path, token: str):
    """把引用中的档名解析为路径；解析不到返回 None，不回退到旧归档目录。"""
    tok = token.lstrip("./")
    if not tok or tok.startswith("docs/") or "§" in tok:
        return None
    # 裸数字（档头 deps 写法，如 deps:9§1）等同 9.md
    if re.fullmatch(r"\d+", tok):
        tok += ".md"
    if re.fullmatch(r"\d+\.md", tok):
        hits = sorted(docs_root.glob(tok[:-3] + ".*.md"))
        return hits[0] if len(hits) == 1 else None
    if tok.startswith("schema/"):
        base = tok[len("schema/"):]
        if base.endswith(".schema.md"):
            return docs_root / "schema" / base
        if base.endswith(".md"):
            return docs_root / "schema" / base
        return docs_root / "schema" / (base + ".schema.md")
    if tok.endswith(".md"):
        direct = docs_root / tok
        if direct.exists():
            return direct
        # notes/ 等位于仓库根而非 docs/，仅在当前结构中存在时可解析
        root_note = docs_root.parent / tok
        return root_note if root_note.exists() else direct
    if "/" in tok:
        candidate = docs_root / (tok + ".md")
        return candidate if candidate.exists() else docs_root.parent / (tok + ".md")
    direct = docs_root / (tok + ".md")
    if direct.exists():
        return direct
    return docs_root.parent / (tok + ".md")


def fenced(line_state, line):
    """粗略跟踪 ``` 代码围栏；返回是否在围栏内。"""
    if line.lstrip().startswith("```"):
        return not line_state
    return line_state


def code_spans(line):
    return [m.span() for m in CODE.finditer(line)]


def in_spans(pos, spans):
    return any(a <= pos < b for a, b in spans)


def is_spec(text):
    """规格档按结构识别：首行档头或正文 `§N` 锚点标题；两者皆无的是操作指南。"""
    lines = text.splitlines()
    if lines and HEADER.match(lines[0]):
        return True
    return any(ANCHOR.match(line) for line in lines)


def check(root: Path):
    errors = []
    docs_root = root / "docs"
    candidates = sorted(docs_root.glob("*.md")) + sorted((docs_root / "schema").glob("*.md"))
    docs = []
    for path in candidates:
        text = path.read_text(encoding="utf-8")
        if is_spec(text):
            docs.append((path, text))
    for path, text in docs:
        rel = path.relative_to(root).as_posix()
        lines = text.splitlines()
        if not lines:
            errors.append(f"{rel}:1: H1 missing doc header")
            continue
        header = HEADER.match(lines[0])
        if not header:
            errors.append(f"{rel}:1: H1 missing doc header")
        elif not all(k in header.group(3) for k in FIELDS):
            errors.append(f"{rel}:1: H1 header lacks deps:/usedby:/摘要:")
        elif any(re.search(k + r"\s*(\||$)", header.group(3)) for k in ("deps:", "usedby:")):
            errors.append(f"{rel}:1: H1 deps:/usedby: must not be empty")

        all_anchors = anchors(text)
        scope = bare_scope(text, docs_root)
        # 「本节号指本档」写在表格里时，对整张表生效；表格是作用域声明的结构单位。
        local_tables = set()
        block = []
        for idx, bline in enumerate(lines, 1):
            if bline.lstrip().startswith("|"):
                block.append(idx)
            else:
                if block and any("本节号指本档" in lines[i - 1] for i in block):
                    local_tables.update(block)
                block = []
        if block and any("本节号指本档" in lines[i - 1] for i in block):
            local_tables.update(block)
        seen = {}
        prev_level = 0
        in_fence = False
        for no, line in enumerate(lines, 1):
            in_fence = fenced(in_fence, line)
            h = HEAD.match(line)
            if h and not in_fence:
                level = len(h.group(1))
                if prev_level and level > prev_level + 1:
                    errors.append(
                        f"{rel}:{no}: A3 heading jumps from {'#' * prev_level} to {'#' * level}"
                    )
                prev_level = level

            m = ANCHOR.match(line)
            if m:
                if m.group(2) in seen:
                    errors.append(
                        f"{rel}:{no}: A1 duplicate §{m.group(2)} (first at line {seen[m.group(2)]})"
                    )
                else:
                    seen[m.group(2)] = no
                # 标题行里的 §N 是锚点声明，不是引用。
                continue

            if in_fence or no == 1:
                continue

            # R2：「见上文」被行内代码或引号括起时是字面量/提及。
            prose = CODE.sub(lambda cm: " " * len(cm.group(0)), line)
            prose = MENTION.sub(lambda qm: " " * len(qm.group(0)), prose)
            if "见上文" in prose:
                errors.append(f"{rel}:{no}: R2 replace 见上文 with a pointer")
            for pm in re.finditer(r"(?<![\x60\w])docs/[\w./-]+\.md", line):
                errors.append(f"{rel}:{no}: R2 drop the docs/ prefix in {pm.group(0)}")

            spans = code_spans(line)
            refs = list(REF.finditer(line))
            ref_spans = [rm.span() for rm in refs]
            target_cache = {}

            def target_for(tok):
                if tok not in target_cache:
                    target_cache[tok] = resolve_doc(docs_root, tok)
                return target_cache[tok]

            # 「本节号指本档」声明覆盖档级作用域；在表格里时整张表生效。
            line_scope = (text, "self") if no in local_tables or "本节号指本档" in prose else scope

            # 裸 §N：行内代码里的字面量不校验；显式引用跨度内的已由 R1 处理。
            for bm in BARE.finditer(line):
                if in_spans(bm.start(), spans) or in_spans(bm.start(), ref_spans):
                    continue
                # 同一行只有一个显式档名时，裸 §N 是该档的简写。
                distinct = {rm.group(1) for rm in refs}
                if len(distinct) == 1:
                    tok = next(iter(distinct))
                    tok_target = target_for(tok)
                    if bm.group(1) in all_anchors:
                        continue
                    if tok_target is not None and tok_target.exists():
                        if bm.group(1) not in anchors(tok_target.read_text(encoding="utf-8")):
                            errors.append(
                                f"{rel}:{no}: R3 §{bm.group(1)} not in shorthand {tok}"
                            )
                        continue
                sec = bm.group(1)
                if line_scope is not None:
                    scope_text, scope_label = line_scope
                    if sec not in anchors(scope_text):
                        errors.append(f"{rel}:{no}: R3 §{sec} not in scoped {scope_label}")
                elif sec not in all_anchors:
                    errors.append(f"{rel}:{no}: R3 bare §{sec} has no local anchor")

            # 显式引用：token§N，token 为档名
            for fm in refs:
                token, sec = fm.group(1), fm.group(2)
                if token.startswith("docs/"):
                    errors.append(f"{rel}:{no}: R2 drop the docs/ prefix in {fm.group(0)}")
                    continue
                target = target_for(token)
                if target is None or not target.exists():
                    # 只报告形似档名的 token，避免把普通词误判为失效引用
                    if re.search(r"\.md$|schema/|^\d+$", token):
                        errors.append(f"{rel}:{no}: R1 {token} does not resolve")
                    continue
                if sec not in anchors(target.read_text(encoding="utf-8")):
                    errors.append(f"{rel}:{no}: R1 {fm.group(0)} has no anchor")
    return errors, len(docs)


SECTION_HEADING = re.compile(r"^##\s+§(\d+)(?:\s.*)?$")
FIELD_LINE = re.compile(r"^(?:- )?([^：<>]+)：(.*)$")
LIST_FIELDS = ("可以改", "不能动", "治理授权路径")
SCHEMA_FIXED_TEXTS = {
    "unit": {
        "以上由协调者和用户写定。范围或验收有变动，由协调者和用户裁决。以下由编排者填写。",
    },
    "task": {
        "以上由编排者写定。范围或验收有变动，由编排者裁决。",
        "（非治理任务删除本两行）",
    },
}
PUBLIC_TEMPLATE_FIELDS = {
    "状态", "复杂机制", "可以改", "不能动", "验证轮次", "验证记录",
    "验证者", "已验证提交", "结论",
}
TEMPLATE_FREE_FIELDS = {"验收结论与证据", "逐条依据", "另外发现的问题"}
TEMPLATE_ALLOWED_FIELDS = PUBLIC_TEMPLATE_FIELDS | TEMPLATE_FREE_FIELDS | {
    "所属 Unit", "治理授权路径", "治理批准", "决定",
}
TEMPLATE_REQUIRED_FIELDS = {
    "unit": PUBLIC_TEMPLATE_FIELDS | {"验收结论与证据", "另外发现的问题"},
    "task": PUBLIC_TEMPLATE_FIELDS | {
        "所属 Unit", "治理授权路径", "治理批准", "决定", "逐条依据", "另外发现的问题",
    },
}

REPO_ROOT = Path(__file__).resolve().parent.parent


def add_error(errors, rel, lineno, message):
    errors.append(f"{rel}:{lineno}: {message}")


def split_sections(lines):
    heads = []
    for idx, line in enumerate(lines):
        m = SECTION_HEADING.match(line)
        if m:
            heads.append((idx, int(m.group(1))))
    spans = {}
    for pos, (idx, num) in enumerate(heads):
        end = heads[pos + 1][0] if pos + 1 < len(heads) else len(lines)
        spans.setdefault(num, []).append((idx, end))
    sec1 = [idx for idx, num in heads if num == 1]
    header_end = sec1[0] if sec1 else (heads[0][0] if heads else len(lines))
    return header_end, spans


def parse_status_main(raw):
    value = raw.strip()
    if value.endswith("）"):
        pos = value.rfind("（")
        if pos != -1:
            value = value[:pos].strip()
    return value


def top_level_field_lines(lines, name):
    prefix = name + "："
    return [(idx, line[len(prefix):]) for idx, line in enumerate(lines)
            if line.startswith(prefix)]


def field_lines_any(lines, name, start=0, end=None):
    if end is None:
        end = len(lines)
    pattern = re.compile(r"^(?:- )?" + re.escape(name) + r"：(.*)$")
    found = []
    for idx in range(start, min(end, len(lines))):
        m = pattern.match(lines[idx])
        if m:
            found.append((idx, lines[idx].startswith("- "), m.group(1)))
    return found


def glob_error(item):
    if not item:
        return "empty"
    if item.startswith("/"):
        return "must be repository-relative (no leading /)"
    if any(part == ".." for part in item.split("/")):
        return "must not contain .."
    if any(ch in item for ch in "`'\"()（）,，"):
        return "must be a bare glob (no quotes, backticks, parentheses, or commas)"
    if any(ch.isspace() for ch in item):
        return "must not contain whitespace"
    return None


def validate_list_block(lines, spans, section_num, name, rel, errors,
                        allow_none=False, required=True):
    entries = spans.get(section_num, [])
    if not entries:
        return
    start, end = entries[0]
    occurrences = field_lines_any(lines, name, start, end)
    for idx, line in enumerate(lines):
        if line.startswith(name + "：") and not (start <= idx < end):
            add_error(errors, rel, idx + 1,
                      f"S3 {name} only allowed in §{section_num}")
    if not occurrences:
        if required:
            add_error(errors, rel, start + 1,
                      f"S3 missing {name} in §{section_num}")
        return
    if len(occurrences) > 1:
        add_error(errors, rel, occurrences[1][0] + 1,
                  f"S3 duplicate {name} (first at line {occurrences[0][0] + 1})")
    idx, dashed, value = occurrences[0]
    if dashed:
        add_error(errors, rel, idx + 1,
                  f"S3 {name} field line must not start with '- '")
    if value.strip() != "":
        add_error(errors, rel, idx + 1,
                  f"S3 {name} field line must have an empty value")
    items = []
    pos = idx + 1
    while pos < end and lines[pos].startswith("- "):
        items.append((pos + 1, lines[pos][2:]))
        pos += 1
    if not items:
        add_error(errors, rel, idx + 1,
                  f"S3 {name} must be followed by at least one '- <glob>' item")
        return
    for lineno, raw in items:
        if raw == "" or raw != raw.strip():
            add_error(errors, rel, lineno,
                      f"S3 {name} item must be a bare glob")
            continue
        if raw == "无":
            if allow_none:
                continue
            add_error(errors, rel, lineno,
                      f"S3 {name} must not use '- 无'")
            continue
        why = glob_error(raw)
        if why:
            add_error(errors, rel, lineno,
                      f"S3 {name} invalid glob '{raw}': {why}")
    if allow_none:
        none_lines = [lineno for lineno, raw in items if raw == "无"]
        if none_lines and len(items) != 1:
            add_error(errors, rel, none_lines[0],
                      f"S3 {name}: '- 无' must be the only item")


def parse_record_blocks(lines, record_idx, end_idx, rel, errors):
    region = []
    pos = record_idx + 1
    while pos < end_idx:
        line = lines[pos]
        if line.strip() == "":
            region.append((pos, line, True))
            pos += 1
            continue
        if line.startswith("- "):
            region.append((pos, line, False))
            pos += 1
            continue
        break
    groups = []
    current = []
    for item in region:
        if item[2]:
            if current:
                groups.append(current)
                current = []
        else:
            current.append(item)
    if current:
        groups.append(current)

    blocks = []
    for group in groups:
        if len(group) != 3:
            add_error(errors, rel, group[0][0] + 1,
                      "S5 record block must have exactly 3 lines")
            continue
        expected = [
            ("- 验证者：", "verifier"),
            ("- 已验证提交：", "commit"),
            ("- 结论：", "conclusion"),
        ]
        values = {}
        ok = True
        for (line_idx, line, _), (prefix, key) in zip(group, expected):
            if not line.startswith(prefix):
                add_error(errors, rel, line_idx + 1,
                          f"S5 record block expects line starting with {prefix!r}")
                ok = False
            else:
                values[key] = line[len(prefix):]
        if not ok:
            continue
        verifier = values["verifier"]
        commit = values["commit"]
        conclusion = values["conclusion"]
        if not re.fullmatch(r"[^<>()]+ \([^<>()]+\)", verifier) or verifier not in schema.SEATS:
            add_error(errors, rel, group[0][0] + 1,
                      f"S5 验证者 invalid canonical seat/string '{verifier}'")
        if not re.fullmatch(r"[0-9a-fA-F]{40}", commit):
            add_error(errors, rel, group[1][0] + 1,
                      "S5 已验证提交 must be 40 hex characters")
        if conclusion not in schema.VERDICT:
            add_error(errors, rel, group[2][0] + 1,
                      f"S5 结论 must be one of {schema.VERDICT}")
        blocks.append({
            "verifier": verifier,
            "commit": commit,
            "conclusion": conclusion,
            "line": group[0][0] + 1,
        })
    return blocks, len(groups)


def validate_approval_value(value):
    m = re.fullmatch(
        r"范围：([^；]+)；批准：([^；]+)；时间：(\d{4}-\d{2}-\d{2})", value
    )
    if not m:
        return ["must match '范围：<...>；批准：<...>；时间：<YYYY-MM-DD>'"]
    reasons = []
    scope, approval, _ = m.groups()
    if not approval.strip():
        reasons.append("批准 must be non-empty")
    items = scope.split("、")
    if not items or any(item == "" for item in items):
        reasons.append("范围 must be a non-empty '、' separated glob list")
    for item in items:
        why = glob_error(item)
        if item == "无" or why:
            reasons.append(f"范围 invalid glob '{item}': {why or 'must not use 无'}")
    return reasons


def validate_in_progress_doc(root, kind, path, rel, lines, errors):
    status_enum = schema.UNIT_STATUS if kind == "unit" else schema.TASK_STATUS
    header_end, spans = split_sections(lines)

    status_occ = top_level_field_lines(lines, "状态")
    status_main = None
    if not status_occ:
        add_error(errors, rel, 1, "S1 missing status line")
    elif len(status_occ) > 1:
        places = ", ".join(str(idx + 1) for idx, _ in status_occ)
        add_error(errors, rel, status_occ[1][0] + 1,
                  f"S1 multiple status lines at lines {places}")
        candidate = parse_status_main(status_occ[0][1])
        if candidate in status_enum:
            status_main = candidate
    else:
        idx, raw = status_occ[0]
        candidate = parse_status_main(raw)
        if candidate not in status_enum:
            add_error(errors, rel, idx + 1,
                      f"S1 invalid status value '{candidate}'")
        else:
            status_main = candidate
        if idx >= header_end:
            add_error(errors, rel, idx + 1,
                      "S2 status line must be in header before §1")

    pk = path.stem
    if not lines:
        add_error(errors, rel, 1, "S2 empty document missing H1")
    else:
        h1 = re.match(r"^#\s+(.+?)\s*$", lines[0])
        if not h1:
            add_error(errors, rel, 1, "S2 missing H1")
        elif h1.group(1).strip() != pk:
            add_error(errors, rel, 1,
                      f"S2 H1 must equal file stem '{pk}'")
    if not pk or pk == "main" or any(ch.isspace() for ch in pk):
        add_error(errors, rel, 1,
                  f"S2 invalid primary key '{pk}' (non-empty, no whitespace, not main)")

    complex_val = None
    complex_occ = top_level_field_lines(lines, "复杂机制")
    if not complex_occ:
        add_error(errors, rel, 1, "S2 missing 复杂机制 in header")
    else:
        if len(complex_occ) > 1:
            add_error(errors, rel, complex_occ[1][0] + 1,
                      f"S2 duplicate 复杂机制 (first at line {complex_occ[0][0] + 1})")
        idx, value = complex_occ[0]
        if idx >= header_end:
            add_error(errors, rel, idx + 1, "S2 复杂机制 must be in header before §1")
        value = value.strip()
        if value not in schema.COMPLEXITY:
            add_error(errors, rel, idx + 1,
                      f"S2 invalid 复杂机制 value '{value}'")
        else:
            complex_val = value

    if kind == "task":
        unit_occ = top_level_field_lines(lines, "所属 Unit")
        if not unit_occ:
            add_error(errors, rel, 1, "S2 missing 所属 Unit in header")
        else:
            if len(unit_occ) > 1:
                add_error(errors, rel, unit_occ[1][0] + 1,
                          f"S2 duplicate 所属 Unit (first at line {unit_occ[0][0] + 1})")
            idx, value = unit_occ[0]
            if idx >= header_end:
                add_error(errors, rel, idx + 1,
                          "S2 所属 Unit must be in header before §1")
            value = value.strip()
            bad = (not value or value == "main" or "/" in value
                   or ".md" in value or any(ch.isspace() for ch in value))
            if bad:
                add_error(errors, rel, idx + 1,
                          f"S2 所属 Unit must be a bare Unit name: '{value}'")
            elif not (root / "docs" / "units" / f"{value}.md").is_file():
                add_error(errors, rel, idx + 1,
                          f"S2 所属 Unit target does not exist: docs/units/{value}.md")

    for num in (2, 3, 6):
        entries = spans.get(num, [])
        if not entries:
            add_error(errors, rel, 1, f"S3 missing §{num} heading")
        elif len(entries) > 1:
            add_error(errors, rel, entries[1][0] + 1,
                      f"S3 duplicate §{num} heading")

    validate_list_block(lines, spans, 2, "可以改", rel, errors)
    validate_list_block(lines, spans, 2, "不能动", rel, errors, allow_none=True)

    auth_occ = field_lines_any(lines, "治理授权路径")
    approve_occ = field_lines_any(lines, "治理批准")
    if bool(auth_occ) != bool(approve_occ):
        line_no = (auth_occ or approve_occ)[0][0] + 1
        add_error(errors, rel, line_no,
                  "S4 治理授权路径 and 治理批准 must appear together")
    validate_list_block(lines, spans, 3, "治理授权路径", rel, errors,
                        required=False)
    if approve_occ:
        if len(approve_occ) > 1:
            add_error(errors, rel, approve_occ[1][0] + 1,
                      f"S4 duplicate 治理批准 (first at line {approve_occ[0][0] + 1})")
        idx, dashed, value = approve_occ[0]
        if dashed:
            add_error(errors, rel, idx + 1,
                      "S4 治理批准 field line must not start with '- '")
        s3 = spans.get(3, [])
        if not s3 or not (s3[0][0] <= idx < s3[0][1]):
            add_error(errors, rel, idx + 1, "S4 治理批准 only allowed in §3")
        for reason in validate_approval_value(value):
            add_error(errors, rel, idx + 1, f"S4 治理批准 {reason}")

    s6_entries = spans.get(6, [])
    s6 = s6_entries[0] if s6_entries else None

    def in_s6(index):
        return s6 is not None and s6[0] <= index < s6[1]

    for name in ("验证轮次", "验证记录"):
        for idx, line in enumerate(lines):
            if re.match(r"^(?:- )?" + name + "：", line):
                if line.startswith("- "):
                    add_error(errors, rel, idx + 1,
                              f"S5 {name} field line must not start with '- '")
                if not in_s6(idx):
                    add_error(errors, rel, idx + 1,
                              f"S5 {name} only allowed in §6")
    if kind == "task":
        for idx, line in enumerate(lines):
            if re.match(r"^(?:- )?决定：", line):
                if line.startswith("- "):
                    add_error(errors, rel, idx + 1,
                              "S5 决定 field line must not start with '- '")
                if not in_s6(idx):
                    add_error(errors, rel, idx + 1, "S5 决定 only allowed in §6")

    has_record_fields = any(
        re.match(r"^(?:- )?(?:验证轮次|验证记录)：", line) for line in lines
    )
    needs_s6 = has_record_fields or status_main == "待合并"

    round_occ = []
    record_occ = []
    decision_occ = []
    if s6 is not None:
        for idx in range(s6[0], s6[1]):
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

    if len(round_occ) > 1:
        add_error(errors, rel, round_occ[1][0] + 1,
                  f"S5 duplicate 验证轮次 (first at line {round_occ[0][0] + 1})")
    if round_occ and record_occ and round_occ[0][0] > record_occ[0][0]:
        add_error(errors, rel, round_occ[0][0] + 1,
                  "S5 验证轮次 must appear before 验证记录")
    if round_occ:
        idx, val = round_occ[0]
        if not re.fullmatch(r"[1-9]\d*", val.strip()):
            add_error(errors, rel, idx + 1,
                      "S5 验证轮次 must match ^[1-9]\\d*$")
    elif needs_s6:
        add_error(errors, rel, 1, "S5 验证轮次 required in §6")

    if len(record_occ) > 1:
        add_error(errors, rel, record_occ[1][0] + 1,
                  f"S5 duplicate 验证记录 (first at line {record_occ[0][0] + 1})")
    record_region_end = None
    if record_occ:
        rec_idx, rec_val = record_occ[0]
        pos = rec_idx + 1
        s6_end = s6[1] if s6 is not None else len(lines)
        while pos < s6_end:
            raw = lines[pos]
            if raw.strip() == "" or raw.startswith("- "):
                pos += 1
                continue
            break
        record_region_end = pos
        if rec_val.strip() != "":
            add_error(errors, rel, rec_idx + 1,
                      "S5 验证记录 field line must have an empty value")
        blocks, group_count = parse_record_blocks(
            lines, rec_idx, s6[1] if s6 is not None else len(lines), rel, errors
        )
        expected = None
        if complex_val == "是":
            expected = 2
        elif complex_val == "否":
            expected = 1
        if expected is not None and group_count != expected:
            add_error(errors, rel, rec_idx + 1,
                      f"S5 验证记录 has {group_count} block(s), expected {expected}")
        elif expected is None and not (1 <= group_count <= 2):
            add_error(errors, rel, rec_idx + 1,
                      "S5 验证记录 must contain 1 or 2 record blocks")
        elif group_count == 0:
            add_error(errors, rel, rec_idx + 1,
                      "S5 验证记录 must contain a record block")
        seen = set()
        for block in blocks:
            if block["verifier"] in seen:
                add_error(errors, rel, block["line"],
                          f"S5 duplicate 验证者 '{block['verifier']}'")
            seen.add(block["verifier"])
        commits = {block["commit"] for block in blocks}
        if len(commits) > 1:
            add_error(errors, rel, rec_idx + 1,
                      "S5 已验证提交 must be identical across blocks")
        if len(blocks) == 2:
            families = [schema.MODEL_FAMILY.get(b["verifier"]) for b in blocks]
            if all(families) and families[0] == families[1]:
                add_error(errors, rel, blocks[1]["line"],
                          "S5 dual verification seats must be different model families")
    elif needs_s6:
        add_error(errors, rel, 1, "S5 验证记录 required in §6")
    if s6 is not None:
        rec_idx = record_occ[0][0] if record_occ else None
        for idx in range(s6[0], s6[1]):
            if rec_idx is not None and rec_idx < idx < record_region_end:
                continue
            fm = re.match(r"^(?:- )?(验证者|已验证提交|结论)：", lines[idx])
            if fm:
                add_error(errors, rel, idx + 1,
                          f"S5 {fm.group(1)} field only allowed inside verification record block")

    if kind == "task":
        if len(decision_occ) > 1:
            add_error(errors, rel, decision_occ[1][0] + 1,
                      f"S5 duplicate 决定 (first at line {decision_occ[0][0] + 1})")
        if not decision_occ and needs_s6:
            add_error(errors, rel, 1, "S5 决定 required in §6")
        if decision_occ:
            idx, value = decision_occ[0]
            text_value = value.strip()
            m = re.match(r"^([^\s，。；、：:,.;!?！？（）()\[\]【】]+)", text_value)
            first = m.group(1) if m else ""
            if first not in ("合并", "退回"):
                add_error(errors, rel, idx + 1,
                          f"S5 决定 first word must be 合并 or 退回, got '{first}'")


def check_in_progress_docs(root: Path):
    errors = []
    checked = 0
    docs_root = root / "docs"
    for kind, sub in (("unit", "units"), ("task", "tasks")):
        directory = docs_root / sub
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.md")):
            if path.name == "_template.md":
                continue
            rel = path.relative_to(root).as_posix()
            if "_archive/" in rel or rel in schema.HISTORICAL_DOCS:
                continue
            lines = path.read_text(encoding="utf-8").splitlines()
            status_occ = top_level_field_lines(lines, "状态")
            if len(status_occ) == 1:
                main = parse_status_main(status_occ[0][1])
                if main in ("已合并", "已放弃"):
                    continue
            checked += 1
            validate_in_progress_doc(root, kind, path, rel, lines, errors)
    return errors, checked


def _glob_covers(unit_glob, map_glob):
    if unit_glob == map_glob or fnmatch.fnmatch(map_glob, unit_glob):
        return True
    if unit_glob.endswith("/**"):
        return map_glob.startswith(unit_glob[:-2])
    if unit_glob.endswith("/"):
        return map_glob.startswith(unit_glob)
    return False


def check_task_maps(root: Path):
    """task map 的 can_change 必须落在所属 Unit §2「可以改」内（S6）。

    图内路径超出 Unit 范围会被合并闸门拒绝；写图时先拦下。
    """
    errors = []
    checked = 0
    units_dir = root / "docs" / "units"
    if not units_dir.is_dir():
        return errors, checked
    for map_path in sorted(units_dir.glob("*.task-map.json")):
        rel = map_path.relative_to(root).as_posix()
        unit = map_path.name[: -len(".task-map.json")]
        unit_doc = units_dir / f"{unit}.md"
        checked += 1
        try:
            data = json.loads(map_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            add_error(errors, rel, 1, f"S6 task map invalid json: {exc}")
            continue
        if not unit_doc.is_file():
            add_error(errors, rel, 1, f"S6 task map unit doc missing '{unit}.md'")
            continue
        lines = unit_doc.read_text(encoding="utf-8").splitlines()
        _, spans = split_sections(lines)
        unit_can = []
        for start, end in spans.get(2, []):
            for idx, _dashed, _value in field_lines_any(lines, "可以改", start, end):
                pos = idx + 1
                while pos < end and lines[pos].startswith("- "):
                    item = lines[pos][2:].strip()
                    if item and item != "无":
                        unit_can.append(item)
                    pos += 1
        entries = []
        tasks = data.get("tasks") if isinstance(data, dict) else None
        if isinstance(tasks, dict):
            entries.extend(tasks.values())
        integration = data.get("unit_integration") if isinstance(data, dict) else None
        if isinstance(integration, dict):
            entries.extend(integration.values())
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            scope = entry.get("scope")
            can = scope.get("can_change") if isinstance(scope, dict) else None
            if not isinstance(can, list):
                continue
            for item in can:
                if isinstance(item, str) and not any(
                    _glob_covers(u, item) for u in unit_can
                ):
                    add_error(
                        errors, rel, 1,
                        f"S6 task map can_change '{item}' outside unit §2 可以改",
                    )
    return errors, checked


def check_templates(root: Path, *, require_existing: bool):
    errors = []
    checked = 0
    templates = [
        (root / "docs" / "units" / "_template.md", "unit"),
        (root / "docs" / "tasks" / "_template.md", "task"),
    ]
    enum_sets = (schema.UNIT_STATUS, schema.TASK_STATUS,
                 schema.COMPLEXITY, schema.VERDICT)
    for path, kind in templates:
        rel = path.relative_to(root).as_posix()
        if not path.is_file():
            if require_existing:
                add_error(errors, rel, 1, f"T0 missing template '{rel}'")
            continue
        checked += 1
        text = path.read_text(encoding="utf-8")
        lines = text.splitlines()
        for enum in enum_sets:
            full = "｜".join(enum)
            if full in text:
                add_error(errors, rel, 1,
                          f"T3 forbidden full enum string '{full}'")
        header_end, spans = split_sections(lines)
        scan_indices = set(range(0, header_end))
        for num in (2, 3, 6):
            for start, end in spans.get(num, []):
                scan_indices.update(range(start, end))
        scan_indices = sorted(scan_indices)

        fields = []
        for idx in scan_indices:
            m = FIELD_LINE.match(lines[idx])
            if m:
                fields.append((idx, m.group(1), m.group(2)))
        names = {name for _, name, _ in fields}
        required = TEMPLATE_REQUIRED_FIELDS[kind]
        for name in sorted(required - names):
            add_error(errors, rel, 1, f"T1 template missing field '{name}'")
        first_line = {}
        for idx, name, _ in fields:
            first_line.setdefault(name, idx + 1)
        for name in sorted(names - TEMPLATE_ALLOWED_FIELDS):
            add_error(errors, rel, first_line[name],
                      f"T1 template field '{name}' not allowed")

        for idx, name, value in fields:
            lineno = idx + 1
            if name in LIST_FIELDS:
                if value != "":
                    add_error(errors, rel, lineno,
                              f"T2 {name} field line value must be empty")
                items = []
                pos = idx + 1
                while pos < len(lines) and lines[pos].startswith("- "):
                    items.append((pos + 1, lines[pos]))
                    pos += 1
                if not items:
                    add_error(errors, rel, lineno,
                              f"T2 {name} must be followed by at least one '- <...>' item")
                for item_line, raw in items:
                    if not re.fullmatch(r"- <[^<>]+>", raw):
                        add_error(errors, rel, item_line,
                                  f"T2 {name} list item must match '- <...>'")
            elif name == "验证记录":
                if value != "":
                    add_error(errors, rel, lineno,
                              "T2 验证记录 field line value must be empty")
                expected = ("- 验证者：", "- 已验证提交：", "- 结论：")
                for offset, prefix in enumerate(expected, start=1):
                    pos = idx + offset
                    if pos >= len(lines) or not lines[pos].startswith(prefix):
                        add_error(errors, rel, lineno,
                                  f"T2 验证记录 must be followed by record block line '{prefix}...'")
                pos = idx + 4
                while pos < len(lines):
                    raw = lines[pos]
                    if raw.strip() == "":
                        pos += 1
                        continue
                    if raw.startswith("- "):
                        if re.match(r"^- (?:验证者|已验证提交|结论)：", raw):
                            add_error(errors, rel, pos + 1,
                                      "T2 验证记录 must have exactly one 3-line record block")
                        pos += 1
                        continue
                    break
            elif name == "验证者":
                if not re.fullmatch(r"<[^<>]+> \(<[^<>]+>\)", value):
                    add_error(errors, rel, lineno,
                              f"T2 验证者 value must match '<席位 ID> (<模型>)'")
            elif name == "验证轮次":
                if value != "<轮次>":
                    add_error(errors, rel, lineno,
                              "T2 验证轮次 value must be '<轮次>'")
            elif name == "治理批准":
                if not re.fullmatch(
                    r"范围：<[^<>]+>；批准：<[^<>]+>；时间：<[^<>]+>", value
                ):
                    add_error(errors, rel, lineno,
                              "T2 治理批准 value must match '范围：<...>；批准：<...>；时间：<...>'")
            else:
                if not re.fullmatch(r"<[^<>]+>", value):
                    add_error(errors, rel, lineno,
                              f"T2 {name} value must match '<...>'")

        fixed = SCHEMA_FIXED_TEXTS[kind]
        for idx in scan_indices:
            raw = lines[idx]
            if raw.strip() == "":
                continue
            if re.fullmatch(r"# <[^<>]+>", raw):
                continue
            if re.fullmatch(r"## §\d+(?:\s.*)?", raw):
                continue
            if FIELD_LINE.match(raw):
                continue
            if raw.startswith("- "):
                continue
            if re.fullmatch(r"\d+\. <[^<>]+>", raw):
                continue
            if raw in fixed:
                continue
            add_error(errors, rel, idx + 1,
                      f"T4 text not allowed in schema region: {raw}")
    return errors, checked


def is_repo_root(root: Path):
    return root == REPO_ROOT or (root / "tools" / "check_docs.py").is_file()


def main():
    if len(sys.argv) > 2:
        print("usage: check_docs.py [repo-root]", file=sys.stderr)
        return 2
    root = Path(sys.argv[1] if len(sys.argv) > 1 else ".").resolve()
    if not (root / "docs").is_dir():
        print(f"no docs/ under {root}", file=sys.stderr)
        return 2
    errors, n = check(root)
    in_progress_errors, n_in_progress = check_in_progress_docs(root)
    template_errors, n_templates = check_templates(
        root, require_existing=is_repo_root(root)
    )
    map_errors, n_maps = check_task_maps(root)
    all_errors = errors + in_progress_errors + template_errors + map_errors
    for e in all_errors:
        print(e)
    print(
        f"docs={n} in_progress={n_in_progress} templates={n_templates} task_maps={n_maps} "
        f"errors={len(all_errors)}",
        file=sys.stderr,
    )
    return 1 if all_errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
