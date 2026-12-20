from contextlib import redirect_stdout
from datetime import date
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest import mock

from test_dispatch import DANGER, ROOT, RULES
from crew import install, make_roster, skips, tables

CLI = ROOT / "scripts/crew-cli.py"
TODAY = date(2026, 12, 7)

ROSTER = """岗位 | 第一位 | 第二位 | 第三位
---|---|---|---
实现 | alpha/qwen@高 | alpha/qwen-next | beta/gpt
体力活 | alpha/qwen | | |
危险代码实现 | alpha/qwen | beta/gpt | |
审查 | alpha/qwen | beta/gpt | |
危险代码审查 | alpha/qwen | beta/gpt | |
"""

HEADER = """import os, subprocess, sys
from pathlib import Path
prompt = sys.stdin.read()
"""


class ScanTest(unittest.TestCase):
    def test_each_language_hits_and_misses(self):
        hits = [
            ("a.py", "@" + "pytest.mark" + ".skip"),
            ("a.py", "  @" + "pytest.mark" + ".skipif(True, reason='x')"),
            ("a.py", "@" + "pytest.mark" + ".xfail"),
            ("a.py", "pytest." + "skip('later')"),
            ("a.py", "pytest." + "xfail('bug')"),
            ("a.py", "@" + "unittest." + "skip('x')"),
            ("a.py", "@" + "unittest." + "skipIf(cond, 'x')"),
            ("a.py", "    self." + "skipTest('x')"),
            ("a.py", "x = 1  # " + "noqa"),
            ("a.py", "eval(x)  # " + "nosec"),
            ("a.py", "x: int = 'a'  # " + "type: ignore[assignment]"),
            ("a.py", "if debug:  # " + "pragma: no cover"),
            ("a.js", "it." + "skip('a', fn)"),
            ("b.ts", "test." + "only('a', fn)"),
            ("c.jsx", "describe." + "todo('a')"),
            ("d.tsx", "xit(" + "'a', fn)"),
            ("e.mjs", "xdescribe(" + "'a', fn)"),
            ("f.cjs", "xtest(" + "'a', fn)"),
            ("a.js", "fit(" + "'a', fn)"),
            ("b.ts", "fdescribe(" + "'a', fn)"),
            ("g.vue", "// eslint-" + "disable-next-line"),
            ("b.ts", "// @ts-" + "ignore"),
            ("h.svelte", "// @ts-" + "nocheck"),
            ("b.ts", "// @ts-" + "expect-error"),
            ("a.js", "/* istanbul " + "ignore next */"),
            ("a_test.go", "t." + "Skip(\"later\")"),
            ("a_test.go", "t." + "Skipf(\"%s\", x)"),
            ("a_test.go", "t." + "SkipNow()"),
            ("a_test.go", "x := 1 //no" + "lint:errcheck"),
            ("lib.rs", "#[ig" + "nore]"),
            ("lib.rs", "#[ig" + "nore = \"slow\"]"),
            ("AppTest.java", "  @Dis" + "abled"),
            ("AppTest.kt", "@Test @Ig" + "nore(\"bug\")"),
            ("app_spec.rb", "x = 1 # rubo" + "cop:disable Metrics/AbcSize"),
            ("app_spec.rb", "  x" + "it 'later' do"),
            ("app_spec.rb", "x" + "describe Foo do"),
            ("AppTests.swift", "throw XCT" + "Skip(\"later\")"),
            ("AppTests.swift", "// swift" + "lint:disable:next force_cast"),
            ("app_test.dart", "test('a', () {}, sk" + "ip: true);"),
            ("app_test.dart", "// ig" + "nore: unused_local_variable"),
            (".github/workflows/ci.yml", "    continue-on-" + "error: true"),
            (".github/workflows/ci.yaml", "  run: pytest |" + "| true"),
        ]
        for path, line in hits:
            with self.subTest(hit=(path, line)):
                found = skips.scan([(path, 7, line)])
                self.assertEqual(len(found), 1, (path, line, found))
                self.assertEqual((found[0].path, found[0].line), (path, 7))

        misses = [
            ("a.py", "def test_ok(): assert True"),
            ("a.py", "@" + "pytest.mark.parametrize('x', [1])"),
            ("a.py", "# 注释里提到 skip 不算"),
            ("a.py", "self.skipTestHelper()"),
            ("a.js", "exit(0)"),
            ("b.ts", "outfit('x')"),
            ("c.jsx", "split.skip()"),
            ("b.ts", "// @ts-check"),
            ("g.vue", "it('works', () => {})"),
            ("a_test.go", "if t.Skipped() {}"),
            ("a_test.go", "reader.Skip(4)"),
            ("lib.rs", "#[test]"),
            ("lib.rs", "let ignore = true;"),
            ("AppTest.java", "@JsonIgnore"),
            ("AppTest.kt", "@Test"),
            ("app_spec.rb", "  exit 0"),
            ("app_spec.rb", "# rubocop:enable all"),
            ("app_spec.rb", "puts 'xit'"),
            ("AppTests.swift", "XCTAssertTrue(true)"),
            ("AppTests.swift", "// swiftlint:enable all"),
            ("app_test.dart", "test('a', () {}, skip: false);"),
            ("app_test.dart", "// normal comment"),
            (".github/workflows/ci.yml", "    continue-on-error: false"),
            (".github/workflows/ci.yml", "  # continue-on-" + "error: true"),
            (".github/workflows/ci.yml", "  # pytest |" + "| true"),
            (".github/workflows/ci.yml", "  run: pytest"),
            ("config.yml", "continue-on-" + "error: true"),
            ("README.md", "@" + "pytest.mark" + ".skip"),
            ("notes.txt", "it." + "skip('x', fn)"),
        ]
        for path, line in misses:
            with self.subTest(miss=(path, line)):
                self.assertEqual(skips.scan([(path, 1, line)]), [], (path, line))

    def test_same_words_in_product_code(self):
        for path, line in [("src/User.kt", "  @Ig" + "nore"), ("src/Panel.java", "@Dis" + "abled"),
                           ("a.js", "function fit(" + "box) {"),
                           ("a.js", "const size = fit(" + "img, box);"), ("src/Contest.kt", "@Ig" + "nore")]:
            with self.subTest(path, line=line):
                self.assertEqual(skips.scan([(path, 1, line)]), [])
        self.assertEqual(len(skips.scan([("src/test/Helper.kt", 1, "@Ig" + "nore")])), 1)

    def test_moved_lines_and_count_cancellation(self):
        marker = "@" + "pytest.mark" + ".skip"
        # Same file, moved with different indentation -> cancelled.
        self.assertEqual(skips.scan([("a.py", 12, "    " + marker + "  ")], [("a.py", marker)]), [])
        # One deletion cancels only one addition, not two.
        found = skips.scan([("a.py", 10, marker), ("a.py", 20, "  " + marker)], [("a.py", marker)])
        self.assertEqual([(f.path, f.line) for f in found], [("a.py", 20)])
        # Two deletions cancel two additions.
        self.assertEqual(skips.scan([("a.py", 10, marker), ("a.py", 20, marker)],
                                    [("a.py", marker), ("a.py", " " + marker)]), [])
        # Deletion in one file does not cancel addition in another file.
        found = skips.scan([("b.py", 5, marker)], [("a.py", marker)])
        self.assertEqual([(f.path, f.line) for f in found], [("b.py", 5)])

    def test_module_skip_and_workflow_patterns(self):
        hits = [
            ("a.py", "pytestmark = " + "pytest.mark" + ".skip(reason='later')"),
            ("a.py", "pytestmark = [" + "pytest.mark" + ".skipif(True, reason='x')]"),
            ("a.py", "pytestmark = " + "pytest.mark" + ".xfail"),
            ("a.py", "    " + "pytest.mark" + ".skip(reason='multiline'),"),
            (".github/workflows/ci.yml", "    if" + ": false"),
            (".github/workflows/ci.yml", "  - if" + ": false"),
            (".github/workflows/ci.yml", "    if" + ": 'false'"),
            (".github/workflows/ci.yml", '    if' + ': "false"'),
            (".github/workflows/ci.yml", "    if" + ": ${{ false }}"),
            (".github/workflows/ci.yml", "    if" + ": '${{ false }}'"),
            (".github/workflows/ci.yml", '    if' + ': "${{ false }}"'),
            (".github/workflows/ci.yml", "    if" + ": FALSE  # off"),
            (".github/workflows/ci.yml", '  run: "pytest |' + '| true"'),
            (".github/workflows/ci.yml", "  run: 'pytest |" + "| true'"),
            (".github/workflows/ci.yml", '  run: "pytest |' + '| true"  # ignore'),
        ]
        for path, line in hits:
            with self.subTest(hit=(path, line)):
                self.assertEqual(len(skips.scan([(path, 3, line)])), 1, (path, line))

        misses = [
            (".github/workflows/ci.yml", "  # if" + ": false"),
            (".github/workflows/ci.yml", "  # if" + ": ${{ false }}"),
            (".github/workflows/ci.yml", '  # run: "pytest |' + '| true"'),
            (".github/workflows/ci.yml", "    if" + ": ${{ github.event_name == 'push' }}"),
            (".github/workflows/ci.yml", "    skip_if" + ": false"),
            (".github/workflows/ci.yml", "    if" + ": false_flag"),
        ]
        for path, line in misses:
            with self.subTest(miss=(path, line)):
                self.assertEqual(skips.scan([(path, 1, line)]), [], (path, line))

    def test_comments_quotes_and_js_methods(self):
        hits = [
            ("a.py", "  # " + "noqa"),
            ("a.py", "# " + "type: ignore"),
            ("a.py", 'msg = "ok"  # ' + "noqa"),
            ("a.py", 'msg = "don\'t"  # ' + "noqa"),
            ("a.py", 'msg = "a\\""  # ' + "noqa"),
            ("a.py", "msg = 'ok'  # " + "type: ignore"),
            ("a.py", 'msg = "# ' + 'noqa"  # ' + "noqa"),
            ("app_spec.rb", "# rubo" + "cop:disable all"),
            ("a.js", "// eslint-" + "disable-next-line"),
            ("a_test.go", "// no" + "lint:errcheck"),
            ("AppTests.swift", "// swift" + "lint:disable:next force_cast"),
            ("app_test.dart", "// ig" + "nore: unused_local_variable"),
        ]
        for path, line in hits:
            with self.subTest(hit=(path, line)):
                self.assertEqual(len(skips.scan([(path, 4, line)])), 1, (path, line))

        misses = [
            ("a.py", "# @" + "pytest.mark" + ".skip"),
            ("a.py", "  # pytest." + "skip('x')"),
            ("a.py", "# pytestmark = " + "pytest.mark" + ".skip()"),
            ("app_spec.rb", "  # x" + "it 'later' do"),
            ("a.js", "// it." + "skip('a', fn)"),
            ("a.ts", "  // fit(" + "'a', fn)"),
            ("a_test.go", '// t.' + 'Skip("later")'),
            ("AppTests.swift", '// throw XCT' + 'Skip("later")'),
            ("app_test.dart", "// test('a', () {}, sk" + "ip: true);"),
            ("a.py", 'msg = "# ' + 'noqa"'),
            ("a.py", "msg = 'eval(x) # " + "nosec'"),
            ("a.py", 'msg = "x # ' + 'type: ignore"'),
            ("a.py", "msg = '# " + "pragma: no cover'"),
            ("a.js", 'const s = "// eslint-' + 'disable";'),
            ("a.ts", "const s = '@ts-" + "ignore';"),
            ("a_test.go", 's := "// no' + 'lint"'),
            ("app_spec.rb", 's = "# rubo' + 'cop:disable all"'),
            ("AppTests.swift", 'let s = "// swift' + 'lint:disable all"'),
            ("app_test.dart", "final s = '// ig" + "nore: unused';"),
            ("a.js", "model.fit(" + "data)"),
            ("a.ts", "obj?.fit(" + "x)"),
            ("a.js", "runner.fdescribe(" + "'a')"),
            ("a.js", "client.xit(" + "'a')"),
            ("a.ts", "suite.xdescribe(" + "'a')"),
            ("a.ts", "suite.xtest(" + "'a')"),
        ]
        for path, line in misses:
            with self.subTest(miss=(path, line)):
                self.assertEqual(skips.scan([(path, 1, line)]), [], (path, line))

    def test_own_source_is_clean(self):
        for rel, as_path in (
            ("scripts/crew/skips.py", "scripts/crew/skips.py"),
            ("tests/test_skips.py", "tests/test_skips.py"),
            ("templates/github/crew.yml", ".github/workflows/crew.yml"),
        ):
            lines = (ROOT / rel).read_text(encoding="utf-8").splitlines()
            added = [(as_path, i, line) for i, line in enumerate(lines, 1)]
            self.assertEqual(skips.scan(added), [], rel)


class CheckCommandTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.base),
            "GIT_AUTHOR_NAME": "Tester",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "Tester",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
            "PYTHONUTF8": "1",
        }
        self.git("init", "-qb", "main")
        self.put("tests/test_keep.py", "def test_one():\n    assert 1 == 1\n")
        self.put("src/app.py", "def ok():\n    return 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("switch", "-qc", "feat")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True,
                              check=True).stdout.decode("utf-8", "replace").strip()

    def put(self, rel, content):
        target = self.repo / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, bytes):
            target.write_bytes(content)
        else:
            target.write_text(content, encoding="utf-8")

    def run_check(self, *args):
        return subprocess.run([sys.executable, "-B", str(CLI), "check", *args], cwd=self.repo, env=self.env,
                              capture_output=True, text=True, encoding="utf-8", timeout=15)

    def test_clean_and_base_flag_including_detached_head(self):
        res = self.run_check()
        self.assertEqual((res.returncode, res.stdout), (0, "没有跳过测试或放松检查\n"))

        marker = "pytest." + "skip('x')"
        self.put("src/app.py", "def ok():\n    " + marker + "\n    return 1\n")
        self.git("add", "src/app.py")
        self.git("commit", "-qm", "add skip")

        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        lines = res.stdout.splitlines()
        self.assertEqual(lines[0], "这次改动跳过了测试或放松了检查：")
        self.assertTrue(lines[1].startswith("src/app.py:2 "), lines)

        # Advance main with its own skip after fork; --base main must compare main...HEAD only.
        self.git("switch", "-q", "main")
        self.put("src/main_only.py", "x = 1  # " + "noqa\n")
        self.git("add", "src/main_only.py")
        self.git("commit", "-qm", "main moved")
        base_sha = self.git("rev-parse", "main")
        self.git("switch", "-q", "--detach", "feat")

        # Without --base, detached HEAD fails via Repo.
        self.assertEqual(self.run_check().returncode, 2)
        # With --base, detached HEAD works and ignores main's post-fork commit.
        res = self.run_check("--base", base_sha)
        self.assertEqual(res.returncode, 1)
        self.assertIn("src/app.py:2 ", res.stdout)
        self.assertNotIn("src/main_only.py", res.stdout)

        # Clean commit on detached HEAD passes with --base.
        self.put("src/app.py", "def ok():\n    return 2\n")
        self.git("commit", "-qam", "clean")
        res = self.run_check("--base", base_sha)
        self.assertEqual((res.returncode, res.stdout), (0, "没有跳过测试或放松检查\n"))

    def test_untracked_file_checked_locally_but_not_with_base(self):
        self.put("brand_new.py", "x = 1\ny = 2  # " + "noqa\n")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("brand_new.py:2 ", res.stdout)

        res = self.run_check("--base", "main")
        self.assertEqual((res.returncode, res.stdout), (0, "没有跳过测试或放松检查\n"))

    def test_delete_and_rename_test_file(self):
        # Deleting an existing test file is reported.
        self.git("rm", "-q", "tests/test_keep.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("tests/test_keep.py ", res.stdout)

        # Renaming a test file to another test file is allowed.
        self.git("restore", "--staged", "--worktree", "tests/test_keep.py")
        self.git("mv", "tests/test_keep.py", "tests/test_renamed.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 0, res.stdout)

        # A new name in the tests folder that no test runner picks up is reported.
        self.git("mv", "tests/test_renamed.py", "tests/helpers.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("tests/helpers.py", res.stdout)
        self.git("mv", "tests/helpers.py", "tests/test_renamed.py")

        # Renaming a test file to a non-test file is reported.
        self.git("mv", "tests/test_renamed.py", "src/helper.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("tests/test_keep.py ", res.stdout)

    def test_paths_with_spaces_and_chinese(self):
        self.git("config", "core.quotePath", "true")
        tracked = "带 空格/测试 文件.py"
        untracked = "另一 目录/新 文件.py"
        self.put(tracked, "x = 1\n# " + "nosec\n")
        self.git("add", tracked)
        self.git("commit", "-qm", "cn path")
        self.put(untracked, "pytest." + "xfail('x')\n")

        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn(f"{tracked}:2 ", res.stdout)
        self.assertIn(f"{untracked}:1 ", res.stdout)

    def test_content_lines_starting_with_diff_headers(self):
        moved_comment = "-- # " + "noqa"
        self.git("switch", "-q", "main")
        self.put("src/app.py", f"a = '''\n{moved_comment}\nkeep\n'''\n")
        self.git("commit", "-qam", "with dashes")
        self.git("switch", "-q", "-C", "feat")

        added_plus2 = "++ # " + "nosec"
        added_plus3 = "+++ # " + "type: ignore"
        self.put("src/app.py", f"a = '''\nkeep\n++ normal\n{moved_comment}\n{added_plus2}\n{added_plus3}\n'''\n")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertNotIn("src/app.py:4 ", res.stdout)
        self.assertIn("src/app.py:5 ", res.stdout)
        self.assertIn("src/app.py:6 ", res.stdout)

    def test_binary_and_non_utf8_files(self):
        self.put("bin_tracked.py", b"\x00\xff\xfe" + ("# " + "noqa\n").encode())
        self.git("add", "bin_tracked.py")
        self.git("commit", "-qm", "binary")
        self.put("bin_untracked.py", b"\x00\x01" + ("pytest." + "skip()\n").encode())
        res = self.run_check()
        self.assertEqual((res.returncode, res.stdout), (0, "没有跳过测试或放松检查\n"))

        self.put("latin.py", b"# \xff\xfe\n" + ("x = 1  # " + "noqa\n").encode())
        self.git("add", "latin.py")
        self.git("commit", "-qm", "non-utf8 text")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("latin.py:2 ", res.stdout)

    def test_moved_line_in_git_diff(self):
        marker = "@" + "pytest.mark" + ".skip"
        self.git("switch", "-q", "main")
        self.put("src/app.py", f"{marker}\ndef f():\n    pass\n")
        self.git("commit", "-qam", "existing skip")
        self.git("switch", "-q", "-C", "feat")

        self.put("src/app.py", f"def g():\n    pass\n\n  {marker}\ndef f():\n    pass\n")
        self.assertEqual(self.run_check().returncode, 0)

        self.put("src/app.py", f"  {marker}\ndef g():\n    pass\n\n  {marker}\ndef f():\n    pass\n")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertEqual(len(res.stdout.splitlines()), 2)

    def test_gitattributes_minus_diff_still_scanned(self):
        self.git("switch", "-q", "main")
        self.put(".gitattributes", "*.py -diff\n")
        self.git("add", ".gitattributes")
        self.git("commit", "-qm", "mark py as -diff")
        self.git("switch", "-q", "-C", "feat")

        marker = "pytest." + "skip('x')"
        self.put("src/app.py", f"def ok():\n    {marker}\n    return 1\n")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("src/app.py:2 ", res.stdout)

        self.git("commit", "-qam", "skip in -diff file")
        res = self.run_check("--base", "main")
        self.assertEqual(res.returncode, 1)
        self.assertIn("src/app.py:2 ", res.stdout)

    def test_local_check_catches_staged_only_skip_and_deduplicates(self):
        marker = "pytest." + "skip('x')"
        skipped = f"def ok():\n    {marker}\n    return 1\n"
        clean = "def ok():\n    return 1\n"

        self.put("src/app.py", skipped)
        self.git("add", "src/app.py")
        self.put("src/app.py", clean)
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("src/app.py:2 ", res.stdout)

        self.put("src/app.py", skipped)
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertEqual(len(res.stdout.splitlines()), 2)

    def test_unstaged_test_rename(self):
        (self.repo / "tests/test_keep.py").rename(self.repo / "tests/test_moved.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 0, res.stdout)

        (self.repo / "tests/test_moved.py").rename(self.repo / "tests/helpers.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("tests/test_keep.py ", res.stdout)

        (self.repo / "tests/helpers.py").rename(self.repo / "src/helper.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("tests/test_keep.py ", res.stdout)

        (self.repo / "src/helper.py").unlink()
        self.put("tests/test_moved.py", "def test_one():\n    assert 2 == 2\n")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("tests/test_keep.py ", res.stdout)

        (self.repo / "tests/test_moved.py").unlink()
        self.git("restore", "tests/test_keep.py")
        self.git("switch", "-q", "main")
        self.put("tests/test_pre.py", "@" + "pytest.mark" + ".skip\ndef test_old():\n    pass\n")
        self.git("add", "tests/test_pre.py")
        self.git("commit", "-qm", "pre-existing skip test")
        self.git("switch", "-q", "-C", "feat")
        (self.repo / "tests/test_pre.py").rename(self.repo / "tests/test_pre_moved.py")
        res = self.run_check()
        self.assertEqual(res.returncode, 0, res.stdout)

    def test_hunk_like_content_and_no_trailing_newline(self):
        self.git("switch", "-q", "main")
        self.put("src/app.py", "a = '''\n@@ -1,1 +99,1 @@\n'''\n")
        self.put("src/no_eol.py", "a = 1\nb = 2")
        self.git("add", "src/app.py", "src/no_eol.py")
        self.git("commit", "-qm", "hunk text and no eol")
        self.git("switch", "-q", "-C", "feat")

        self.put("src/app.py", "a = '''\n@@ -1,1 +50,1 @@\nx = 1  # " + "noqa\n'''\n")
        self.put("src/no_eol.py", "a = 1\nb = 2\nc = 3  # " + "nosec")
        self.put("src/new_no_eol.py", "a = 1\nb = 2  # " + "type: ignore")
        res = self.run_check()
        self.assertEqual(res.returncode, 1)
        self.assertIn("src/app.py:3 ", res.stdout)
        self.assertNotIn("src/app.py:50 ", res.stdout)
        self.assertIn("src/no_eol.py:3 ", res.stdout)
        self.assertIn("src/new_no_eol.py:2 ", res.stdout)

    def test_workflow_script_checks_base_commit(self):
        workflow = (ROOT / "templates/github/crew.yml").read_text(encoding="utf-8")
        script = textwrap.dedent(workflow.split("run: |\n", 1)[1])
        py_bin = self.base / "pybin"
        py_bin.mkdir()
        (py_bin / "python3").symlink_to(sys.executable)
        env = dict(self.env, PATH=os.pathsep.join((str(py_bin), self.env["PATH"])), TMPDIR=str(self.base))

        def run_step(base_sha):
            return subprocess.run(["bash", "-e", "-c", script], cwd=self.repo, env=dict(env, BASE=base_sha),
                                  capture_output=True, text=True, encoding="utf-8", timeout=15)

        res = run_step("0" * 40)
        self.assertEqual(res.returncode, 1, (res.stdout, res.stderr))

        base_sha = self.git("rev-parse", "main")
        res = run_step(base_sha)
        self.assertEqual(res.returncode, 0, (res.stdout, res.stderr))

        self.git("switch", "-q", "main")
        shutil.copytree(ROOT / "scripts", self.repo / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        self.git("add", "scripts")
        self.git("commit", "-qm", "install scripts")
        base_sha = self.git("rev-parse", "main")
        self.git("switch", "-q", "-C", "feat")
        self.assertEqual(run_step(base_sha).returncode, 0)

        self.put("src/app.py", "def ok():\n    " + "pytest." + "skip('x')\n")
        self.git("commit", "-qam", "add skip")
        res = run_step(base_sha)
        self.assertEqual(res.returncode, 1, (res.stdout, res.stderr))
        self.assertIn("src/app.py:2 ", res.stdout)


class DispatchSkipsTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "work"
        self.repo.mkdir()
        self.task = self.base / "task"
        self.task.write_text("派活正文", encoding="utf-8")
        self.out = self.base / "result"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.adapters = self.base / "config/ai-crew/engines"
        self.adapters.mkdir(parents=True)
        self.env = dict(PATH=os.pathsep.join((str(self.bin), os.defpath)), HOME=str(self.base),
                        XDG_CONFIG_HOME=str(self.base / "config"), XDG_STATE_HOME=str(self.base / "state"),
                        LC_ALL="C", PYTHONUTF8="1")
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Tester")
        self.git("config", "user.email", "test@example.invalid")
        for path, content in {
            tables.ROSTER: ROSTER, tables.RULES: RULES, tables.RISK: DANGER,
            ".gitignore": ".env*\n进度.md\n",
            "templates/岗位/实现.md": "基准实现卡", "templates/岗位/审查.md": "基准审查卡",
            "templates/岗位/安全审查.md": "基准安全卡",
            "app.py": "def ok():\n    return 1\n", "logic.Spec.TS": "old test\n",
        }.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "feature")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True,
                              check=True).stdout.decode("utf-8", "replace").strip()

    def engine(self, name, body):
        target = self.adapters / name
        target.write_text("#!" + sys.executable + "\n" + HEADER + textwrap.dedent(body), encoding="utf-8")
        target.chmod(0o700)
        return target

    def dispatch(self, role="实现", *args, code=0):
        argv = [sys.executable, "-B", str(CLI), "do", role, str(self.task), str(self.out), *args]
        result = subprocess.run(argv, env=self.env, cwd=self.repo, capture_output=True, timeout=15,
                                text=True, encoding="utf-8")
        diag = self.diagnostic()
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr, diag))
        return diag

    def diagnostic(self):
        path = Path(str(self.out) + ".stderr")
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def test_implementer_blocked_on_skip_and_deleted_test(self):
        skip_code = "pytest." + "skip('x')\n"
        self.engine("alpha", f"Path('new_test.py').write_text({skip_code!r})\nprint('done')")
        diag = self.dispatch("实现", code=3)
        self.assertIn("这次改动跳过了测试或放松了检查：", diag)
        self.assertIn("new_test.py:1 ", diag)

        (self.repo / "new_test.py").unlink()
        # Index-only skip (staged then reverted in working tree) is also blocked.
        staged_skip = "def ok():\n    return 1  # " + "noqa\n"
        self.engine("alpha", f"""
            Path('app.py').write_text({staged_skip!r})
            subprocess.run(['git', 'add', 'app.py'], check=True)
            Path('app.py').write_text('def ok():\\n    return 1\\n')
            print('done')
        """)
        diag = self.dispatch("实现", code=3)
        self.assertIn("app.py:2 ", diag)

        self.git("restore", "--source=HEAD", "--staged", "--worktree", "--", ".")
        # Deleting an existing test file is blocked even when --allow-tests is passed.
        self.engine("alpha", "Path('logic.Spec.TS').unlink()\nprint('done')")
        diag = self.dispatch("实现", "--allow-tests", code=3)
        self.assertIn("这次改动跳过了测试或放松了检查：", diag)
        self.assertIn("logic.Spec.TS ", diag)

    def test_prior_lead_skip_allowed_and_reviewer_not_blocked(self):
        prior = "def ok():\n    return 1  # " + "noqa\n"
        (self.repo / "app.py").write_text(prior, encoding="utf-8")
        self.git("commit", "-qam", "lead wrote\n\nImplemented-By: qwen")

        updated = prior + "x = 2\n"
        self.engine("alpha", f"Path('app.py').write_text({updated!r})\nprint('ok')")
        self.dispatch("实现", code=0)

        self.git("commit", "-qam", "clean edit\n\nImplemented-By: alpha/qwen")
        self.engine("beta", "print('review ok')")
        self.dispatch("审查", "--code", code=0)


class InstallWorkflowTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = Path(tmp.name).resolve()
        self.kit, self.project, self.bin = top / "kit", top / "proj", top / "bin"
        shutil.copytree(ROOT, self.kit, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        table = "\n".join(["| 我有什么 | 每月多少钱 | 每日上限 |", "|---|---|---|",
                           "| Claude 包月 | | |", "| ChatGPT 包月 | | |", ""])
        (self.kit / make_roster.SUBSCRIPTIONS).write_text(table, encoding="utf-8")
        self.bin.mkdir()
        for name in ("claude", "codex"):
            (self.bin / name).write_text("#!/bin/sh\n")
            (self.bin / name).chmod(0o755)
        (self.bin / "git").symlink_to(shutil.which("git"))
        variables = {"PATH": str(self.bin), "HOME": str(top / "home"), "XDG_STATE_HOME": str(top / "state"),
                     "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                     "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid"}
        for patch in (mock.patch.dict(os.environ, variables, clear=True), mock.patch.object(install, "KIT", self.kit)):
            patch.start()
            self.addCleanup(patch.stop)
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.project)], cwd=top, check=True)
        subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "start"], cwd=self.project, check=True)
        subprocess.run(["git", "switch", "-q", "-c", "crew-setup"], cwd=self.project, check=True)

    def test_install_places_workflow_and_detects_clash(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(install.run(self.project, TODAY), 0)
        self.assertIn("\n.github/workflows/crew.yml\n", out.getvalue() + "\n")
        workflow = self.project / ".github/workflows/crew.yml"
        self.assertEqual(workflow.read_bytes(), (ROOT / "templates/github/crew.yml").read_bytes())

        workflow.write_text("name: mine\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, r"\.github/workflows/crew\.yml"):
            install.run(self.project, TODAY)
        self.assertEqual(workflow.read_text(encoding="utf-8"), "name: mine\n")


if __name__ == "__main__":
    unittest.main()
