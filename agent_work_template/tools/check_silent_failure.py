#!/usr/bin/env python3
"""Silent-failure scanner for mechanism code (tools/), adapted from the
Boring Harness SF01-SF04 idea. Scans Python and JS/TS only; GDScript is
intentionally out of scope (ignoring connect()'s return is idiomatic there).

Rules:
  SF-PY1  except block whose body is only pass / ... / continue
  SF-PY2  except block that returns a fabricated empty value (None/[]/{}/False/0/"")
          with no logging and no re-raise
  SF-JS1  empty catch block: catch {} / catch (e) {}
  SF-JS2  .catch(() => <empty value>) or .catch(() => {}) faking success

Exemption: a trailing comment on the handler line (or the offending line)
  # silent-ok: <reason>        (Python)
  // silent-ok: <reason>       (JS/TS)
The reason is required; a bare `silent-ok` does not exempt.

Usage: check_silent_failure.py [paths...]   (default: tools)
Exit 0 = clean, 1 = findings, 2 = usage/IO error.
"""

import ast
import re
import sys
from pathlib import Path

# The marker must sit right after a comment opener: `# not silent-ok:` and
# `# prefix-silent-ok:` are mentions, not exemptions.
EXEMPT_RE = re.compile(r"(?:#|//|/\*)\s*silent-ok:\s*(\S.*)$")
EMPTY_RETURNS = (type(None), bool, int, str)


def exempt(lines, *linenos):
    for n in linenos:
        if 1 <= n <= len(lines):
            m = EXEMPT_RE.search(lines[n - 1])
            if m and m.group(1).strip():
                return True
    return False


# --- Python (AST) -----------------------------------------------------------

def _is_empty_value(node):
    if isinstance(node, ast.Constant):
        return node.value is None or node.value in (False, 0, "")
    if isinstance(node, (ast.List, ast.Dict, ast.Set, ast.Tuple)):
        return len(node.elts if hasattr(node, "elts") else node.keys) == 0
    return False


def _handler_logs_or_raises(handler):
    for node in ast.walk(handler):
        if isinstance(node, ast.Raise):
            return True
        if isinstance(node, ast.Call):
            func = node.func
            name = ""
            if isinstance(func, ast.Attribute):
                name = func.attr
            elif isinstance(func, ast.Name):
                name = func.id
            if name in ("print", "warn", "warning", "error", "exception",
                        "critical", "info", "debug", "log"):
                return True
    return False


def scan_python(path, text):
    findings = []
    lines = text.splitlines()
    try:
        tree = ast.parse(text, filename=str(path))
    except SyntaxError as e:
        return [(path, e.lineno or 1, "SF-PY0", f"syntax error, cannot scan: {e.msg}")]
    for node in ast.walk(tree):
        if not isinstance(node, ast.ExceptHandler):
            continue
        body = node.body
        if exempt(lines, node.lineno, *[s.lineno for s in body]):
            continue
        def _noop(stmt):
            return isinstance(stmt, (ast.Pass, ast.Continue)) or (
                isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant)
                and stmt.value.value is Ellipsis)

        if body and all(_noop(s) for s in body):
            findings.append((path, node.lineno, "SF-PY1",
                             "except block swallows the error (pass/.../continue only)"))
        elif (len(body) == 1 and isinstance(body[0], ast.Return)
              and (body[0].value is None or _is_empty_value(body[0].value))
              and not _handler_logs_or_raises(node)):
            findings.append((path, node.lineno, "SF-PY2",
                             "except block returns a fabricated empty value, no log/raise"))
    return findings


# --- JS/TS (brace-aware scan, strings/comments skipped) ----------------------

# Keywords after which a `/` opens a regex literal, not division.
_REGEX_KEYWORDS = {"return", "case", "typeof", "instanceof", "in", "of", "new",
                   "delete", "void", "do", "else", "yield", "await", "throw"}
_CONTROL_KEYWORDS = {"if", "while", "for", "with"}


def _prev_word(out, i):
    j = i - 1
    while j >= 0 and out[j] in " \t\r\n":
        j -= 1
    end = j + 1
    while j >= 0 and (out[j].isalnum() or out[j] in "_$"):
        j -= 1
    return "".join(out[j + 1:end])


def _strip_js(text):
    """Blank out strings, template-literal text, regex literals and comments,
    preserving offsets/newlines. Code inside template ${...} stays visible,
    and empty string literals keep their quotes so .catch(() => "") is seen."""
    out = list(text)
    i, n = 0, len(text)
    # Stack of brace depths at which a template interpolation ends.
    interp = []
    paren_control = []  # whether each open paren belongs to if/while/for/with
    after_control_paren = False
    last_sig = ""  # last significant code char, for regex-vs-division

    def blank(a, b):
        for k in range(a, min(b, n)):
            if out[k] != "\n":
                out[k] = " "

    while i < n:
        c = text[i]
        nxt = text[i + 1] if i + 1 < n else ""
        if interp and c == "{":
            interp[-1] += 1
            last_sig = c
            i += 1
        elif interp and c == "}":
            if interp[-1] == 0:
                interp.pop()
                # Resume template literal after the closing brace.
                j = i + 1
                while j < n:
                    if text[j] == "\\":
                        j += 2
                        continue
                    if text[j] == "`":
                        j += 1
                        break
                    if text[j] == "$" and j + 1 < n and text[j + 1] == "{":
                        interp.append(0)
                        blank(i + 1, j)
                        i = j + 2
                        break
                    j += 1
                else:
                    blank(i + 1, n)
                    i = n
                    continue
                if interp and i == j + 2:
                    continue
                blank(i + 1, j)
                i = j
                last_sig = "`"
            else:
                interp[-1] -= 1
                last_sig = c
                i += 1
        elif c == "/" and nxt == "/":
            j = text.find("\n", i)
            j = n if j == -1 else j
            blank(i, j)
            i = j
        elif c == "/" and nxt == "*":
            j = text.find("*/", i + 2)
            j = n if j == -1 else j + 2
            blank(i, j)
            i = j
        elif c == "/" and (last_sig == "" or last_sig in "(,=:[!&|?{};+-*%<>^~"
                           or _prev_word(out, i) in _REGEX_KEYWORDS
                           or (last_sig == ")" and after_control_paren)):
            # Regex literal (division follows an operand, handled by last_sig).
            j, in_class = i + 1, False
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "[":
                    in_class = True
                elif text[j] == "]":
                    in_class = False
                elif text[j] == "/" and not in_class:
                    j += 1
                    break
                elif text[j] == "\n":
                    break
                j += 1
            blank(i, j)
            i = j
            last_sig = "/"
        elif c in ("'", '"'):
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == c:
                    j += 1
                    break
                if text[j] == "\n":
                    break
                j += 1
            if j - i > 2:  # keep "" / '' visible as empty-value evidence
                blank(i, j)
            i = j
            last_sig = c
        elif c == "`":
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == "`":
                    j += 1
                    break
                if text[j] == "$" and j + 1 < n and text[j + 1] == "{":
                    interp.append(0)
                    blank(i, j)
                    i = j + 2
                    break
                j += 1
            else:
                blank(i, n)
                i = n
                continue
            if interp and i == j + 2:
                last_sig = "{"
                continue
            if j - i > 2:
                blank(i, j)
            i = j
            last_sig = "`"
        else:
            if not c.isspace():
                if c == "(":
                    paren_control.append(_prev_word(out, i) in _CONTROL_KEYWORDS)
                    after_control_paren = False
                elif c == ")":
                    after_control_paren = paren_control.pop() if paren_control else False
                else:
                    after_control_paren = False
                last_sig = c
            i += 1
    return "".join(out)


# (?<!\.) keeps promise .catch(...) out of the try/catch rule; SF-JS2 owns it.
CATCH_RE = re.compile(r"(?<!\.)\bcatch\s*(\([^)]*\))?\s*\{")
PROMISE_CATCH_RE = re.compile(
    r"\.catch\s*\(\s*(?:"
    r"(?:async\s*)?\(?[^()]*\)?\s*=>\s*"
    r"(?:\[\s*\]|\{\s*\}|null|undefined|false|0|\"\"|''|``)"
    r"|function\s*\([^)]*\)\s*\{\s*;?\s*\}"
    r")\s*\)")


def scan_js(path, text):
    findings = []
    lines = text.splitlines()
    stripped = _strip_js(text)
    for m in CATCH_RE.finditer(stripped):
        # Find matching close brace.
        depth, j = 1, m.end()
        while j < len(stripped) and depth:
            if stripped[j] == "{":
                depth += 1
            elif stripped[j] == "}":
                depth -= 1
            j += 1
        inner = stripped[m.end():j - 1] if depth == 0 else ""
        if inner.strip(" \t\r\n;"):
            continue
        lineno = stripped.count("\n", 0, m.start()) + 1
        endline = stripped.count("\n", 0, j) + 1
        if exempt(lines, *range(lineno, endline + 1)):
            continue
        findings.append((path, lineno, "SF-JS1", "empty catch block swallows the error"))
    for m in PROMISE_CATCH_RE.finditer(stripped):
        lineno = stripped.count("\n", 0, m.start()) + 1
        endline = stripped.count("\n", 0, m.end()) + 1
        if exempt(lines, *range(lineno, endline + 1)):
            continue
        findings.append((path, lineno, "SF-JS2",
                         ".catch() returns a fabricated empty value, faking success"))
    return findings


# --- CLI ---------------------------------------------------------------------

SCANNERS = {".py": scan_python, ".js": scan_js, ".ts": scan_js,
            ".mjs": scan_js, ".cjs": scan_js, ".mts": scan_js, ".cts": scan_js}
SKIP_DIRS = {"node_modules", ".git", "__pycache__", ".cache"}


def collect(paths):
    files = []
    for p in paths:
        p = Path(p)
        if p.is_file():
            if p.suffix in SCANNERS:
                files.append(p)
        elif p.is_dir():
            for f in sorted(p.rglob("*")):
                if f.is_file() and f.suffix in SCANNERS \
                        and not SKIP_DIRS.intersection(f.parts):
                    files.append(f)
        else:
            print(f"check_silent_failure: no such path: {p}", file=sys.stderr)
            return None
    return files


def main(argv):
    paths = argv[1:] or ["tools"]
    files = collect(paths)
    if files is None:
        return 2
    findings = []
    for f in files:
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"check_silent_failure: cannot read {f}: {e}", file=sys.stderr)
            return 2
        findings.extend(SCANNERS[f.suffix](f, text))
    for path, lineno, rule, msg in sorted(findings, key=lambda x: (str(x[0]), x[1])):
        print(f"{path}:{lineno}: {rule} {msg}")
    if findings:
        print(f"check_silent_failure: {len(findings)} finding(s) in {len(files)} file(s)")
        return 1
    print(f"check_silent_failure: clean ({len(files)} file(s) scanned)")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
