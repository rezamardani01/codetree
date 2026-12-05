import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from codetree.cli import _result_signature, build_parser, main
from codetree.core import ScanOptions, classify_lines, detect_language, format_size, scan, to_csv, to_json
from codetree.report import to_html


def write(root, rel, text="", mode="w"):
    p = os.path.join(root, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, mode, **({"encoding": "utf-8"} if "b" not in mode else {})) as fh:
        fh.write(text)


class ClassifyTests(unittest.TestCase):
    def test_python(self):
        src = ["# c\n", "\n", "x = 1\n", '"""doc\n', "more\n", '"""\n', "y = 2  # t\n"]
        self.assertEqual(classify_lines(src, ("#",), (('"""', '"""'),)), (2, 4, 1))

    def test_c_block(self):
        src = ["/* a\n", " b */\n", "int x; /* open\n", "still */\n", "// z\n"]
        self.assertEqual(classify_lines(src, ("//",), (("/*", "*/"),)), (1, 4, 0))

    def test_language(self):
        self.assertEqual(detect_language("a.PY"), "Python")
        self.assertEqual(detect_language("Dockerfile"), "Dockerfile")
        self.assertEqual(detect_language("dockerfile.prod"), "Dockerfile")
        self.assertEqual(detect_language("Dockerfile.dev"), "Dockerfile")
        self.assertEqual(detect_language("x.unknown"), "Other")

    def test_format_size(self):
        self.assertEqual(format_size(0), "0 B")
        self.assertEqual(format_size(1023), "1023 B")
        self.assertEqual(format_size(1024), "1.0 KB")
        self.assertEqual(format_size(5 * 1024 * 1024), "5.0 MB")


class ScanTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        write(self.root, "a.py", "x = 1\n# c\n\n")
        write(self.root, "sub/b.js", "let a;\n")
        write(self.root, "node_modules/pkg/i.js", "ignored\n")
        write(self.root, ".hidden/h.py", "hidden\n")
        write(self.root, ".secret.py", "hidden\n")
        write(self.root, "bin.dat", b"\x00\x01\x02", "wb")
        write(self.root, "latin.txt", "caf\xe9\n".encode("latin-1"), "wb")

    def tearDown(self):
        self.tmp.cleanup()

    def test_basic(self):
        r = scan(self.root)
        names = sorted(f.name for f in r.files)
        self.assertEqual(names, ["a.py", "b.js", "latin.txt"])  # latin-1 text still counted
        self.assertEqual(r.skipped_binary, 1)
        self.assertEqual((r.root.code, r.root.comment, r.root.blank), (3, 1, 1))
        self.assertEqual(r.total_files, 3)

    def test_current_dir_root_files_counted(self):
        old = os.getcwd()
        os.chdir(self.root)
        try:
            self.assertEqual(scan(".").total_files, 3)
        finally:
            os.chdir(old)

    def test_options(self):
        self.assertEqual(scan(self.root, ScanOptions(include_hidden=True)).total_files, 5)
        self.assertEqual(scan(self.root, ScanOptions(use_default_ignores=False)).total_files, 4)
        self.assertEqual(scan(self.root, ScanOptions(extensions=["py"])).total_files, 1)
        self.assertEqual(scan(self.root, ScanOptions(ignore=["sub"])).total_files, 2)

    def test_gitignore(self):
        write(self.root, ".gitignore", "*.js\n")
        self.assertEqual(scan(self.root).total_files, 2)

    def test_gitignore_negation(self):
        write(self.root, ".gitignore", "*.log\n!keep.log\n")
        write(self.root, "drop.log", "x\n")
        write(self.root, "keep.log", "x\n")
        names = sorted(f.name for f in scan(self.root).files)
        self.assertIn("keep.log", names)
        self.assertNotIn("drop.log", names)

    def test_nested_gitignore(self):
        write(self.root, "sub/.gitignore", "tmp\n")
        write(self.root, "sub/tmp/x.txt", "x\n")
        write(self.root, "tmp/y.txt", "x\n")
        names = sorted(f.name for f in scan(self.root).files)
        self.assertIn("y.txt", names)      # the sub/.gitignore rule must not leak to the root
        self.assertNotIn("x.txt", names)   # ...but it must apply inside sub/

    def test_anchored_gitignore(self):
        write(self.root, ".gitignore", "/logs\n")
        write(self.root, "logs/a.txt", "x\n")
        write(self.root, "sub/logs/b.txt", "x\n")
        names = [f.name for f in scan(self.root).files]
        self.assertNotIn("a.txt", names)  # '/logs' anchors to the project root only
        self.assertIn("b.txt", names)     # ...so sub/logs must survive

    def test_bom_first_line(self):
        write(self.root, "bom.py", "\ufeff# comment\nx = 1\n")
        names = {f.name: (f.code, f.comment) for f in scan(self.root).files}
        self.assertEqual(names["bom.py"], (1, 1))

    def test_exports(self):
        r = scan(self.root)
        self.assertEqual(json.loads(to_json(r))["summary"]["files"], 3)
        self.assertEqual(len(to_csv(r).strip().splitlines()), 4)

    def test_html_report(self):
        h = to_html(scan(self.root))
        low = h.lower()
        self.assertIn("<!doctype html", low)
        self.assertIn("</html>", low)
        self.assertIn("a.py", h)          # tree entry
        self.assertIn("Python", h)        # language legend
        self.assertIn("largest files", low)
        self.assertIn('id="filter"', h)   # search box
        self.assertIn('id="tree"', h)

    def test_html_report_escapes_names(self):
        result = scan(self.root)
        # Exercise HTML metacharacters even on filesystems that forbid them.
        file = next(f for f in result.files if f.name == "a.py")
        file.name = "weird<&>.py"
        file.path = os.path.join(self.root, file.name)
        h = to_html(result)
        self.assertIn("weird&lt;&amp;&gt;.py", h)
        self.assertNotIn("weird<&>", h)

    def test_html_report_empty_project(self):
        with tempfile.TemporaryDirectory() as d:
            h = to_html(scan(d))
            self.assertIn("No files counted", h)

    def test_cancel(self):
        self.assertTrue(scan(self.root, cancel=lambda: True).cancelled)


class CliTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        write(self.root, "a.py", "x = 1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_negative_options_rejected(self):
        for flag in ("--top", "--depth", "--max-size"):
            with self.assertRaises(SystemExit, msg=flag) as cm:
                main([flag, "-1", "."])
            self.assertEqual(cm.exception.code, 2)

    def test_html_export(self):
        out = os.path.join(self.root, "report.html")
        self.assertEqual(main(["--html", out, self.root]), 0)
        with open(out, encoding="utf-8") as fh:
            self.assertIn("<!doctype html", fh.read().lower())


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        write(self.root, "a.py", "x = 1\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_watch_flag_parsing(self):
        p = build_parser()
        self.assertIsNone(p.parse_args([]).watch)
        self.assertEqual(p.parse_args(["--watch"]).watch, 2.0)
        self.assertEqual(p.parse_args(["--watch", "5"]).watch, 5.0)

    def test_watch_interval_validated(self):
        for value in ("0.1", "nan", "inf"):
            with self.subTest(value=value), self.assertRaises(SystemExit) as cm:
                main(["--watch", value, self.root])
            self.assertEqual(cm.exception.code, 2)

    def test_signature_stable_when_unchanged(self):
        sig1 = _result_signature(scan(self.root))
        sig2 = _result_signature(scan(self.root))
        self.assertEqual(sig1, sig2)

    def test_signature_detects_edits_and_new_files(self):
        sig_before = _result_signature(scan(self.root))
        write(self.root, "a.py", "x = 2\n# new comment\n")
        sig_edited = _result_signature(scan(self.root))
        self.assertNotEqual(sig_before, sig_edited)
        write(self.root, "new.js", "let a;\n")
        self.assertNotEqual(sig_edited, _result_signature(scan(self.root)))

    def test_watch_refreshes_only_on_report_changes(self):
        write(self.root, "a.py", "#x\n")
        write(self.root, "b.js", "xx\n")
        def ticks():
            yield  # first rescan is unchanged
            write(self.root, "a.py", "xx\n")
            write(self.root, "b.js", "//\n")
            yield  # per-language counts change, totals and sizes stay the same
            raise KeyboardInterrupt

        output = io.StringIO()
        with redirect_stdout(output), patch("codetree.cli.time.sleep", side_effect=ticks()):
            self.assertEqual(main([self.root, "--watch"]), 0)
        self.assertEqual(output.getvalue().count("watching every"), 2)
        self.assertNotIn("\033", output.getvalue())

    def test_watch_keeps_stdout_export_parseable(self):
        output, dashboard = io.StringIO(), io.StringIO()
        with redirect_stdout(output), redirect_stderr(dashboard), \
                patch("codetree.cli.time.sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(main([self.root, "--watch", "--json", "-"]), 0)
        self.assertEqual(json.loads(output.getvalue())["summary"]["files"], 1)
        self.assertIn("watching every", dashboard.getvalue())


if __name__ == "__main__":
    unittest.main()
