#!/usr/bin/env python3
"""Tests for check_silent_failure.py.

Run: python3 -m unittest test_check_silent_failure -v
"""

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from check_silent_failure import scan_js, scan_python

SCRIPT = Path(__file__).with_name("check_silent_failure.py")

def py_rules(src):
    return [r for _, _, r, _ in scan_python(Path("t.py"), src)]


def js_rules(src):
    return [r for _, _, r, _ in scan_js(Path("t.ts"), src)]


class PythonRules(unittest.TestCase):
    def test_bare_except_pass(self):
        self.assertEqual(py_rules("try:\n    f()\nexcept:\n    pass\n"), ["SF-PY1"])

    def test_except_ellipsis(self):
        self.assertEqual(py_rules("try:\n    f()\nexcept ValueError:\n    ...\n"), ["SF-PY1"])

    def test_except_continue(self):
        src = "for x in y:\n    try:\n        f(x)\n    except OSError:\n        continue\n"
        self.assertEqual(py_rules(src), ["SF-PY1"])

    def test_except_return_empty(self):
        src = "def g():\n    try:\n        return f()\n    except OSError:\n        return []\n"
        self.assertEqual(py_rules(src), ["SF-PY2"])

    def test_except_return_none(self):
        src = "def g():\n    try:\n        return f()\n    except Exception:\n        return None\n"
        self.assertEqual(py_rules(src), ["SF-PY2"])

    def test_except_logs_then_returns_empty_ok(self):
        src = ("def g():\n    try:\n        return f()\n"
               "    except OSError as e:\n        log.error(e)\n        return []\n")
        self.assertEqual(py_rules(src), [])

    def test_except_reraises_ok(self):
        src = "try:\n    f()\nexcept OSError:\n    raise\n"
        self.assertEqual(py_rules(src), [])

    def test_except_returns_fallback_value_ok(self):
        src = "def g():\n    try:\n        return f()\n    except OSError:\n        return DEFAULT\n"
        self.assertEqual(py_rules(src), [])

    def test_exemption_with_reason(self):
        src = "try:\n    f()\nexcept OSError:  # silent-ok: file is optional cache\n    pass\n"
        self.assertEqual(py_rules(src), [])

    def test_exemption_without_reason_still_flagged(self):
        src = "try:\n    f()\nexcept OSError:  # silent-ok:\n    pass\n"
        self.assertEqual(py_rules(src), ["SF-PY1"])

    def test_syntax_error_reported_not_swallowed(self):
        self.assertEqual(py_rules("def broken(:\n"), ["SF-PY0"])


class JsRules(unittest.TestCase):
    def test_empty_catch(self):
        self.assertEqual(js_rules("try { f(); } catch (e) {}\n"), ["SF-JS1"])

    def test_empty_catch_no_binding(self):
        self.assertEqual(js_rules("try { f(); } catch {}\n"), ["SF-JS1"])

    def test_catch_comment_only(self):
        self.assertEqual(js_rules("try { f(); } catch (e) { /* ignore */ }\n"), ["SF-JS1"])

    def test_catch_rethrows_ok(self):
        self.assertEqual(js_rules("try { f(); } catch (e) { throw e; }\n"), [])

    def test_catch_logs_ok(self):
        self.assertEqual(js_rules("try { f(); } catch (e) { console.error(e); }\n"), [])

    def test_catch_inside_string_ignored(self):
        self.assertEqual(js_rules('const s = "catch (e) {}";\n'), [])

    def test_promise_catch_empty_array(self):
        self.assertEqual(js_rules("await f().catch(() => []);\n"), ["SF-JS2"])

    def test_promise_catch_null(self):
        self.assertEqual(js_rules("f().catch((e) => null);\n"), ["SF-JS2"])

    def test_promise_catch_empty_body(self):
        self.assertEqual(js_rules("f().catch(() => {});\n"), ["SF-JS2"])

    def test_promise_catch_real_handler_ok(self):
        self.assertEqual(js_rules("f().catch((e) => { report(e); return fallback; });\n"), [])

    def test_exemption_with_reason(self):
        src = "try { f(); } catch (e) {} // silent-ok: optional cache probe\n"
        self.assertEqual(js_rules(src), [])

    def test_nested_braces_in_catch_ok(self):
        src = "try { f(); } catch (e) { if (e.code) { g(); } }\n"
        self.assertEqual(js_rules(src), [])


class PythonExtra(unittest.TestCase):
    def test_bare_return_in_except_is_empty_return(self):
        src = "def g():\n    try:\n        return f()\n    except OSError:\n        return\n"
        self.assertEqual(py_rules(src), ["SF-PY2"])

    def test_multiple_pass_statements_still_swallow(self):
        src = "try:\n    f()\nexcept OSError:\n    pass\n    pass\n"
        self.assertEqual(py_rules(src), ["SF-PY1"])

    def test_raise_value_error_in_handler_ok(self):
        src = "try:\n    f()\nexcept OSError as e:\n    raise RuntimeError(e)\n"
        self.assertEqual(py_rules(src), [])

    def test_logger_exception_then_return_empty_ok(self):
        src = ("def g():\n    try:\n        return f()\n"
               "    except OSError as e:\n        logger.exception(e)\n        return []\n")
        self.assertEqual(py_rules(src), [])

    def test_exemption_on_body_line(self):
        src = "try:\n    f()\nexcept OSError:\n    pass  # silent-ok: optional cache\n"
        self.assertEqual(py_rules(src), [])

    def test_not_silent_ok_comment_does_not_exempt(self):
        src = "try:\n    f()\nexcept OSError:  # not silent-ok: should still flag\n    pass\n"
        self.assertEqual(py_rules(src), ["SF-PY1"])

    def test_silent_ok_in_unrelated_text_does_not_exempt(self):
        src = "try:\n    f()\nexcept OSError:\n    pass  # prefix-silent-ok: still not a marker\n"
        self.assertEqual(py_rules(src), ["SF-PY1"])

    def test_inline_except_pass_flagged(self):
        self.assertEqual(py_rules("try:\n    f()\nexcept OSError: pass\n"), ["SF-PY1"])


class JsExtra(unittest.TestCase):
    def test_empty_catch_with_whitespace_and_newlines(self):
        self.assertEqual(js_rules("try { f(); } catch (e) {\n   \n}\n"), ["SF-JS1"])

    def test_empty_statement_only_catch_flagged(self):
        self.assertEqual(js_rules("try { f(); } catch (e) { ; }\n"), ["SF-JS1"])

    def test_regex_literal_containing_catch_not_flagged(self):
        self.assertEqual(js_rules("const r = /catch (e) {}/;\n"), [])

    def test_regex_literal_after_return_not_flagged(self):
        self.assertEqual(js_rules("function f() { return /catch (e) {}/; }\n"), [])

    def test_regex_literal_after_condition_not_flagged(self):
        self.assertEqual(js_rules("if (x) /catch (e) {}/.test(y);\n"), [])

    def test_template_interpolation_is_scanned(self):
        src = 'const s = `${f().catch(() => {})}`;\n'
        self.assertEqual(js_rules(src), ["SF-JS2"])

    def test_promise_catch_empty_string(self):
        self.assertEqual(js_rules("f().catch(() => \"\");\n"), ["SF-JS2"])

    def test_promise_catch_single_quote_empty_string(self):
        self.assertEqual(js_rules("f().catch(() => '');\n"), ["SF-JS2"])

    def test_promise_catch_function_handler_not_sf_js1(self):
        rules = js_rules("f().catch(function () {});\n")
        self.assertNotIn("SF-JS1", rules)

    def test_not_silent_ok_comment_does_not_exempt(self):
        src = "try { f(); } catch (e) {} // not silent-ok: should still flag\n"
        self.assertEqual(js_rules(src), ["SF-JS1"])

    def test_promise_catch_multiline_exemption_on_handler_line(self):
        src = ("f()\n"
               "  .catch(\n"
               "    () => []  // silent-ok: optional probe\n"
               "  );\n")
        self.assertEqual(js_rules(src), [])

    def test_promise_catch_comment_only_body_flagged(self):
        self.assertEqual(js_rules("f().catch(() => { /* ignore */ });\n"), ["SF-JS2"])

    def test_promise_catch_real_handler_ok(self):
        self.assertEqual(js_rules("f().catch((e) => { console.error(e); return null; });\n"), [])


class Cli(unittest.TestCase):
    def run_cli(self, *args, cwd):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args],
            cwd=cwd, capture_output=True, text=True,
        )

    def test_exit_codes_and_skip_dirs(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "tools").mkdir()
            (root / "tools" / "ok.py").write_text("x = 1\n", encoding="utf-8")
            (root / "tools" / "bad.js").write_text("try { f(); } catch (e) {}\n", encoding="utf-8")
            (root / "tools" / "node_modules").mkdir()
            (root / "tools" / "node_modules" / "skip.js").write_text("try { f(); } catch (e) {}\n", encoding="utf-8")
            (root / "tools" / ".cache").mkdir()
            (root / "tools" / ".cache" / "skip.py").write_text("try:\n    f()\nexcept:\n    pass\n", encoding="utf-8")

            r = self.run_cli("tools", cwd=d)
            self.assertEqual(r.returncode, 1)
            self.assertIn("bad.js:1: SF-JS1", r.stdout)
            self.assertNotIn("skip.js", r.stdout)
            self.assertNotIn("skip.py", r.stdout)

            (root / "tools" / "bad.js").unlink()
            r = self.run_cli("tools", cwd=d)
            self.assertEqual(r.returncode, 0)
            self.assertIn("clean (1 file(s) scanned)", r.stdout)

    def test_missing_path_exit_2(self):
        with tempfile.TemporaryDirectory() as d:
            r = self.run_cli("no_such_dir", cwd=d)
            self.assertEqual(r.returncode, 2)
            self.assertIn("no such path", r.stderr)

    def test_syntax_error_exit_1_with_py0(self):
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "broken.py").write_text("def broken(:\n", encoding="utf-8")
            r = self.run_cli("broken.py", cwd=d)
            self.assertEqual(r.returncode, 1)
            self.assertIn("SF-PY0", r.stdout)


if __name__ == "__main__":
    unittest.main()
