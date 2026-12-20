from datetime import UTC, datetime
import fcntl
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_dispatch import ROOT, DANGER, RULES
from crew import make_roster, research, tables

CLI = ROOT / "scripts/crew-cli.py"
ROSTER = """岗位 | 第一位 | 第二位
---|---|---
实现 | alpha/gpt | manual/deepseek@高
体力活 | alpha/gpt | |
危险代码实现 | alpha/gpt | manual/deepseek |
审查 | manual/qwen@很高 | manual/deepseek
危险代码审查 | manual/qwen | manual/deepseek
"""


class ManualTest(unittest.TestCase):
    """alpha is not installed unless a test says so, which leaves the by-hand candidates."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "work"
        self.repo.mkdir()
        self.task = self.base / "task"
        self.task.write_text("派活正文")
        self.out = self.base / "result"
        self.here = self.base / "result.手动"
        self.env = dict(PATH=os.defpath, HOME=str(self.base), XDG_CONFIG_HOME=str(self.base / "config"),
                        XDG_STATE_HOME=str(self.base / "state"), LC_ALL="C", PYTHONUTF8="1")
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Tester")
        self.git("config", "user.email", "test@example.invalid")
        for path, content in {
            tables.ROSTER: ROSTER, tables.RULES: RULES, tables.RISK: DANGER, ".gitignore": ".env*\n进度.md\n",
            "templates/岗位/实现.md": "基准实现卡", "templates/岗位/审查.md": "基准审查卡",
            "templates/岗位/安全审查.md": "基准安全卡", "README": "start", "logic.spec.ts": "old test",
        }.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "feature")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True,
                              check=True).stdout.decode().strip()

    def cli(self, *args, code, cwd=None):
        result = subprocess.run([sys.executable, "-B", str(CLI), *args], env=self.env, cwd=cwd or self.repo,
                                capture_output=True, timeout=15, text=True)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr, self.diagnostic()))
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def do(self, role="实现", *args, code=8, **kwargs):
        return self.cli("do", role, str(self.task), str(self.out), *args, code=code, **kwargs)

    def done(self, model="deepseek-v4", code=0, **kwargs):
        return self.cli("done", "--model", model, code=code, **kwargs)

    def finish(self, text="做好了"):
        (self.here / "结果.md").write_text(text)

    def alpha(self, body):
        target = self.base / "config/ai-crew/engines/alpha"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"#!{sys.executable}\nfrom pathlib import Path\n{body}\n")
        target.chmod(0o700)

    def diagnostic(self):
        path = Path(str(self.out) + ".stderr")
        return path.read_text() if path.exists() else ""

    def rows(self):
        """What the ledger says about the work done by hand."""
        path = self.base / "state/ai-crew/usage.jsonl"
        rows = [json.loads(row) for row in path.read_bytes().splitlines()] if path.exists() else []
        return [(r["role"], r["model"], r["result"], r["wrote"]) for r in rows if r["pool"] == "manual"]

    def waiting(self):
        return bool(list(self.base.glob("state/ai-crew/manual/*.json")))

    def assert_kept(self):
        self.assertTrue(self.waiting())
        self.assertTrue((self.here / "任务.md").exists())
        self.assertEqual(self.rows(), [])
        self.assertFalse(self.out.exists())

    def assert_closed(self):
        self.assertFalse(self.waiting())
        self.assertFalse(self.here.exists())

    def wrote_by(self, model):
        self.git("commit", "-q", "--allow-empty", "-m", f"x\n\nImplemented-By: {model}")

    def test_write(self):
        said = self.do()
        for phrase in ("deepseek", "「高」", f"文件夹：{self.repo}\n", f"读 {self.here / '任务.md'}，照着做", "哪个型号"):
            self.assertIn(phrase, said)
        prompt = (self.here / "任务.md").read_text()
        for phrase in ("派活正文", "基准实现卡", f"写到 {self.here / '结果.md'}"):
            self.assertIn(phrase, prompt)
        self.assertEqual([p.name for p in self.here.iterdir()], ["任务.md"])
        self.assertEqual(self.here.stat().st_mode & 0o777, 0o700)
        self.assert_kept()
        (self.repo / "README").write_text("by hand")
        self.finish()
        self.assertIn("已完成", self.done("manual/Qwen3-Max@高"))  # not the one it was meant for
        self.assertEqual(self.out.read_text(), "做好了")
        self.assertEqual(self.rows(), [("implementer", "Qwen3-Max", "ok", True)])
        self.assertIn("Implemented-By: manual/Qwen3-Max\n", self.diagnostic())
        self.assertIn("alpha/gpt missing", self.diagnostic())  # what happened before is still there
        self.assertEqual((self.repo / "README").read_text(), "by hand")
        self.assert_closed()
        self.assertIn("没有等着交的", self.done(code=2))
        self.git("restore", ".")
        self.assertIn("能用 deepseek 的", self.do("审查", "--code"))  # Qwen wrote

    def test_write_nothing(self):
        self.do()
        self.finish()
        self.done()
        self.assertEqual(self.rows(), [("implementer", "deepseek-v4", "ok", False)])

    def test_review(self):
        (self.repo / "README").write_text("changed line")
        self.git("commit", "-qam", "edit\n\nImplemented-By: gpt")
        said = self.do("审查", "--code")
        copy = self.here / "项目"
        self.assertIn(f"文件夹：{copy}\n", said)
        self.assertIn("「很高」", said)
        self.assertEqual((copy / "README").read_text(), "changed line")
        self.assertFalse((copy / "README").stat().st_mode & 0o222)
        self.assertFalse(copy.stat().st_mode & 0o222)
        prompt = (self.here / "任务.md").read_text()
        for phrase in ("派活正文", "基准审查卡", "+changed line", "只读副本", str(self.here / "结果.md")):
            self.assertIn(phrase, prompt)
        self.finish("没问题")
        self.done("qwen")
        self.assertEqual(self.out.read_text(), "没问题")
        self.assertEqual(self.rows(), [("reviewer", "qwen", "ok", False)])
        self.assert_closed()

    def test_review_is_recorded_for_merging(self):
        head = self.git("rev-parse", "HEAD")
        for said, verdict in (("结论：通过", True), ("结论：要改", False), ("看完了", None)):
            self.do("审查", "--code", "--lead", "gpt")
            self.finish(said)
            self.done("qwen")
            row = json.loads((self.base / "state/ai-crew/usage.jsonl").read_text().splitlines()[-1])
            self.assertEqual((row["head"], row["clean"], row["verdict"]), (head, True, verdict))
        (self.repo / "README").write_text("not committed")
        self.assertIn("审查只看存档好的版本", self.do("审查", "--code", code=2))
        self.do("审查", "--plan", "--lead", "gpt")
        self.cli("done", "--cancel", code=0)

    def test_single_vendor_manual_review_locks_candidate_vendor(self):
        self.git("switch", "-q", "main")
        (self.repo / "tables/1-我的订阅.md").write_text(
            "| 我有什么 | 每月多少钱 |\n|---|---|\n"
            "| 阿里 Coding Plan（有 Qwen，没有 DeepSeek） | |\n",
            encoding="utf-8",
        )
        (self.repo / tables.ROSTER).write_text(
            "| 岗位 | 第 1 个 |\n|---|---|\n"
            "| 实现 | manual/qwen@中 |\n"
            "| 危险代码实现 | manual/qwen@高 |\n"
            "| 审查 | manual/qwen@高 |\n"
            "| 危险代码审查 | manual/qwen@很高 |\n"
            "| 体力活 | manual/qwen@中 |\n",
            encoding="utf-8",
        )
        self.git("add", "tables/1-我的订阅.md", tables.ROSTER)
        self.git("commit", "-qm", "single manual roster")
        self.git("switch", "-qC", "feature")
        self.wrote_by("qwen")
        # Single-vendor implementer hand-in also locks candidate vendor.
        self.do("实现")
        self.finish("做好了")
        self.assertIn("不是同一厂商", self.done("grok-4.7", code=2))
        self.done("qwen")
        self.assert_closed()
        # Single-vendor review hand-in locks candidate vendor and records single_vendor_review=True.
        self.do("审查", "--code")
        self.finish("结论：通过")
        err = self.done("grok-4.7", code=2)
        self.assertIn("不是同一厂商", err)
        self.done("qwen")
        last = json.loads((self.base / "state/ai-crew/usage.jsonl").read_text().splitlines()[-1])
        self.assertTrue(last.get("single_vendor_review"))
        self.assert_closed()

    def test_manual_review_hides_secrets_and_keeps_repo_untouched(self):
        self.git("switch", "-q", "main")
        (self.repo / "tls").mkdir()
        (self.repo / "tls/server.key").write_text("BASE-KEY-BODY")
        (self.repo / ".env").write_text("BASE-ENV-BODY")
        (self.repo / "tls/base_real").write_text("BASE-LINK-BODY")
        (self.repo / "tls/base.pem").symlink_to("base_real")
        self.git("add", "-f", "tls/server.key", ".env", "tls/base_real", "tls/base.pem")
        self.git("commit", "-qm", "base secrets")
        self.git("switch", "-qC", "feature")
        (self.repo / "tls/server.key").write_text("HEAD-KEY-BODY")
        (self.repo / ".env").write_text("HEAD-ENV-BODY")
        (self.repo / "tls/head_real").write_text("HEAD-LINK-BODY")
        (self.repo / "tls/head.key").symlink_to("head_real")
        (self.repo / "alias").symlink_to("tls/server.key")
        (self.repo / "README").write_text("visible-manual")
        self.git("add", "-f", "tls/server.key", ".env", "tls/head_real", "tls/head.key", "alias", "README")
        self.git("commit", "-qm", "head secrets\n\nImplemented-By: gpt")

        objects_before = self.git("cat-file", "--batch-all-objects", "--batch-check")
        refs_before = self.git("for-each-ref")
        self.do("审查", "--code")
        copy = self.here / "项目"
        run_copy = lambda *a: subprocess.run(["git", *a], cwd=copy, env=self.env, capture_output=True)
        self.assertEqual(run_copy("rev-list", "--count", "--all").stdout.strip(), b"2")
        markers = ("BASE-KEY-BODY", "HEAD-KEY-BODY", "BASE-ENV-BODY", "HEAD-ENV-BODY", "BASE-LINK-BODY", "HEAD-LINK-BODY")
        prompt = (self.here / "任务.md").read_text()
        for marker in markers:
            self.assertNotIn(marker, prompt)
            self.assertEqual(run_copy("grep", "--cached", "-F", marker).returncode, 1)
        all_git = b"".join(run_copy(*cmd).stdout for cmd in (
            ("log", "-p", "--all"), ("diff",), ("diff", "--cached"),
            ("diff", "origin/main...HEAD"), ("cat-file", "--batch-all-objects", "--batch"),
        ))
        for marker in markers:
            self.assertNotIn(marker.encode(), all_git)
        self.assertIn("改动里还有密钥或环境文件，内容不给看，请判断该不该提交：", prompt)
        self.assertEqual(self.git("cat-file", "--batch-all-objects", "--batch-check"), objects_before)
        self.assertEqual(self.git("for-each-ref"), refs_before)
        self.cli("done", "--cancel", code=0)

    def test_manual_review_pins_commit_despite_concurrent_changes(self):
        from argparse import Namespace
        from crew import dispatch as crew_dispatch, guard
        (self.repo / "README").write_text("pinned-v1\n")
        self.git("commit", "-qam", "v1\n\nImplemented-By: gpt")
        real_full_prompt, real_copy = crew_dispatch.full_prompt, guard.review_copy

        def run_once():
            args = Namespace(role="审查", task=self.task, output=self.out, workdir=self.repo, with_file=[],
                             spec=None, no_spec=None, spec_only=False, code=True, plan=False, allow_tests=False,
                             allow_cmd=None, timeout=15, risky=False, lead=None, only=None)
            with patch.dict(os.environ, self.env, clear=True):
                return crew_dispatch.run(args)

        def around(real, before_fn, after_fn):
            def call(*a, **kw):
                before_fn()
                try:
                    return real(*a, **kw)
                finally:
                    after_fn()
            return call

        for before_p, after_p, before_c, after_c in (
            (lambda: (self.repo / "README").write_text("dirty-p\n"), lambda: (self.repo / "README").write_text("pinned-v1\n"),
             lambda: (self.repo / "README").write_text("dirty-c\n"), lambda: (self.repo / "README").write_text("pinned-v1\n")),
            (lambda: self.git("switch", "-q", "main"), lambda: self.git("switch", "-q", "feature"),
             lambda: self.git("switch", "-q", "main"), lambda: self.git("switch", "-q", "feature")),
        ):
            with patch.object(crew_dispatch, "full_prompt", around(real_full_prompt, before_p, after_p)), \
                 patch.object(guard, "review_copy", around(real_copy, before_c, after_c)):
                self.assertEqual(run_once(), 8)
            self.assertEqual((self.here / "项目/README").read_text(), "pinned-v1\n")
            prompt = (self.here / "任务.md").read_text()
            self.assertIn("+pinned-v1", prompt)
            self.assertNotIn("dirty-", prompt)
            self.cli("done", "--cancel", code=0)

        def commit_newer():
            (self.repo / "README").write_text("newer-v2\n")
            self.git("commit", "-qam", "v2\n\nImplemented-By: gpt")

        with patch.object(crew_dispatch, "full_prompt", around(real_full_prompt, commit_newer, lambda: None)):
            self.assertEqual(run_once(), 8)
        self.assertEqual((self.here / "项目/README").read_text(), "pinned-v1\n")
        prompt = (self.here / "任务.md").read_text()
        self.assertIn("+pinned-v1", prompt)
        self.assertNotIn("newer-v2", prompt)
        self.finish("结论：通过")
        self.done("qwen", code=3)

    def test_plan(self):
        plan = self.base / "plan"
        plan.write_text("说明第一版")
        self.here = self.base / "result.说明审查.手动"
        args = ("危险代码实现", "--spec", str(plan), "--lead", "qwen")
        said = self.do(*args)
        self.assertIn("能用 deepseek 的", said)  # Qwen wrote the plan
        prompt = (self.here / "任务.md").read_text()
        self.assertIn("说明第一版", prompt)
        self.assertNotIn("--- 改动 ---", prompt)
        self.assertNotIn("基准安全卡", prompt)
        self.finish("结论：通过")
        self.assertIn("写过", self.done("qwen", code=2))
        self.finish("结论：要改\nHigh：漏了")
        self.assertIn("说明要改", self.done(code=7))
        self.assertIn("漏了", (self.base / "result.说明审查").read_text())
        self.assert_closed()
        self.do(*args)
        self.finish("我看完了")
        self.assertIn("没给出结论", self.done(code=1))
        self.do(*args, "--spec-only")
        self.finish("结论：通过")
        self.assertIn("再派一次", self.done())
        self.assert_closed()
        self.assertEqual(self.rows(), [("risky_reviewer", "deepseek-v4", "ok", False)] * 3)
        self.assertNotIn('"head"', (self.base / "state/ai-crew/usage.jsonl").read_text())  # a plan is not the code
        self.do(*args, "--spec-only", code=0)
        self.here = self.base / "result.手动"
        self.alpha("print('写好了')")
        self.do(*args, code=0)

    def test_only_a_plan_review_approves_a_plan(self):
        plan = self.base / "plan"
        plan.write_text("说明")
        self.do("危险代码审查", "--code", "--spec", str(plan))
        self.finish("结论：通过")
        self.done("qwen")
        self.assertIn("还没审过", self.do("危险代码实现", "--spec", str(plan), "--lead", "gpt"))

    def test_plan_review_by_hand(self):
        (self.repo / "src/key").mkdir(parents=True)
        (self.repo / "src/key/code.py").write_text("secret = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "risky\n\nImplemented-By: gpt")
        self.do("危险代码审查", "--plan", "--lead", "gpt")
        prompt = (self.here / "任务.md").read_text()
        self.assertIn("派活正文", prompt)
        self.assertIn("基准审查卡", prompt)
        self.assertNotIn("基准安全卡", prompt)
        self.assertNotIn("--- 改动 ---", prompt)
        self.finish("结论：通过")
        self.done("qwen")
        row = json.loads((self.base / "state/ai-crew/usage.jsonl").read_text().splitlines()[-1])
        self.assertEqual((row["role"], row["model"], row["result"]), ("risky_reviewer", "qwen", "ok"))
        for key in ("head", "clean", "verdict"):
            self.assertNotIn(key, row)
        self.do("审查", "--plan", "--lead", "gpt")
        self.assertNotIn("--- 改动 ---", (self.here / "任务.md").read_text())
        self.finish("结论：通过")
        self.done("qwen")
        row = json.loads((self.base / "state/ai-crew/usage.jsonl").read_text().splitlines()[-1])
        for key in ("head", "clean", "verdict"):
            self.assertNotIn(key, row)
        self.do("实现", "--plan", code=2)
        self.do("实现", "--code", code=2)
        self.assertIn("请写明审什么", self.do("审查", code=2))

    def test_company_that_may_not_review(self):
        self.do("审查", "--code", "--lead", "gpt")
        self.finish()
        self.assertIn("不能审", self.done("gpt-9", code=2))  # only --lead says so
        self.assertIn("认不出", self.done("kimi", code=2))
        self.assert_kept()
        self.done("qwen")

    def test_company_that_may_not_write(self):
        self.wrote_by("deepseek")
        self.do()
        (self.repo / "README").write_text("by hand")
        self.finish()
        self.assertIn("没有其他厂商能审", self.done("qwen", code=2))
        self.assert_kept()
        self.assertEqual((self.repo / "README").read_text(), "by hand")
        self.done("deepseek")

    def test_model_checked_before_publication(self):
        self.do("审查", "--code", "--lead", "deepseek")
        self.finish()
        old_log = self.diagnostic()
        self.assertIn("不能审", self.done("manual/qwen/deepseek", code=2))
        self.done("Qwen Max", code=2)
        self.assert_kept()
        self.assertEqual(self.diagnostic(), old_log)
        self.done("manual/deepseek/qwen@高")
        self.assertEqual(self.rows(), [("reviewer", "qwen", "ok", False)])

    def test_incomplete_handoff_cannot_be_closed(self):
        self.do("审查", "--code")
        path = next(self.base.glob("state/ai-crew/manual/*.json"))
        original = json.loads(path.read_bytes())
        for key in ("folder_id", "parent_id", "copy_id", "ts", "base", "ignored"):
            for missing in (True, False):
                with self.subTest(key=key, missing=missing):
                    job = original.copy()
                    if missing:
                        del job[key]
                    else:
                        job[key] = None
                    path.write_text(json.dumps(job))
                    self.assertIn("记录读不全", self.cli("done", "--cancel", code=2))
                    self.assert_kept()
        path.write_text(json.dumps(original))
        self.cli("done", "--cancel", code=0)

    def test_no_result(self):
        self.do()
        self.assertIn("没有结果", self.done(code=2))
        self.finish(" \n")
        self.assertIn("没有结果", self.done(code=2))
        self.assert_kept()
        self.finish()
        self.done()

    def test_result_is_a_link(self):
        self.do()
        result, secret = self.here / "结果.md", self.base / "secret"
        secret.write_text("secret")
        for link in (result.symlink_to, result.hardlink_to):
            link(secret)
            self.assertIn("普通文件", self.done(code=2))
            self.assert_kept()
            result.unlink()
        result.mkdir()
        self.assertIn("普通文件", self.done(code=2))

    def test_linked_folder_is_not_emptied(self):
        self.do()
        victim = self.base / "victim"
        (victim / "inner").mkdir(parents=True)
        (victim / "inner").chmod(0o500)
        self.here.rename(self.base / "moved")
        self.here.symlink_to(victim)
        self.finish()
        self.assertIn("文件夹被换过", self.done(code=2))
        self.cli("done", "--cancel", code=0)
        self.assertEqual((victim / "inner").stat().st_mode & 0o777, 0o500)

    def touched(self, change, *args):
        with self.subTest(args):
            self.do("实现", *args)
            change()
            self.finish("写了不少")
            self.assertIn("越界", self.done(code=3))
            self.assertEqual(self.rows()[-1], ("implementer", "deepseek-v4", "touched", True))
            self.assertIn("写了不少", self.diagnostic())
            self.assertFalse(self.out.exists())
            self.assert_closed()

    def test_existing_test(self):
        self.touched(lambda: (self.repo / "logic.spec.ts").write_text("new"))
        self.assertEqual((self.repo / "logic.spec.ts").read_text(), "new")  # left for a look
        self.git("restore", ".")
        self.do("实现", "--allow-tests")
        (self.repo / "logic.spec.ts").write_text("new")
        self.finish()
        self.done()

    def test_skip_marker_blocked(self):
        skip_code = "pytest." + "skip('x')\n"
        self.touched(lambda: (self.repo / "app.py").write_text(skip_code))
        self.assertIn("这次改动跳过了测试或放松了检查：", self.diagnostic())
        self.assertIn("app.py:1 ", self.diagnostic())

    def test_risky_file(self):
        def change():
            (self.repo / "src/key").mkdir(parents=True)
            (self.repo / "src/key/code").touch()
        self.touched(change)
        self.git("clean", "-fdq")
        self.do("危险代码实现", "--no-spec", "修 bug")
        change()
        self.finish()
        self.done()
        self.assertEqual(self.rows()[-1], ("risky_implementer", "deepseek-v4", "ok", True))

    def test_ignored_file(self):
        (self.repo / ".env").write_text("old")
        self.touched(lambda: (self.repo / ".env").write_text("newer"))

    def test_commit(self):
        self.touched(lambda: self.git("commit", "-q", "--allow-empty", "-m", "no trailer"))

    def test_missing_main_is_checked_against_the_start(self):
        self.touched(lambda: self.git("branch", "-D", "main"))
        self.assertIn("分支", self.diagnostic())

    def test_danger_list_is_the_one_from_the_start(self):
        self.touched(lambda: (self.repo / tables.RISK).write_text("broken"))
        self.assertIn("动了受保护的文件", self.diagnostic())

    def test_review_touched_the_project(self):
        self.do("审查", "--code", "--lead", "gpt")
        (self.repo / "README").write_text("after")
        self.finish("审好了")
        self.done("qwen", code=3)
        self.assertEqual(self.rows(), [("reviewer", "qwen", "touched", True)])
        self.assertIn("原工作树", self.diagnostic())
        self.assertIn("审好了", self.diagnostic())
        self.assert_closed()

    def test_other_branch(self):
        for role in ("实现", "审查"):
            with self.subTest(role):
                self.do(role, *(["--code"] if role == "审查" else []))
                self.finish()
                for switch in (("-c", "other-" + ("a" if role == "实现" else "b")), ("--detach",)):
                    self.git("switch", "-q", *switch)
                    self.assertIn("分支", self.done(code=2))
                    self.assertIn("分支", self.cli("done", "--cancel", code=2))
                    self.assert_kept()
                self.git("switch", "-q", "feature")
                self.cli("done", "--cancel", code=0)

    def test_one_at_a_time(self):
        self.do("审查", "--code")
        self.git("worktree", "add", "-qb", "elsewhere", str(self.base / "other"))
        self.alpha("print('ok')")
        for cwd in (self.repo, self.base / "other"):
            for role in ("实现", "审查"):
                said = self.do(role, *(["--code"] if role == "审查" else []), code=2, cwd=cwd)
                for phrase in ("手动的「审查」", "done --model", "done --cancel", str(self.here)):
                    self.assertIn(phrase, said)
        self.finish()
        self.done("qwen", cwd=self.base / "other")  # the job knows which folder it belongs to
        self.do(code=0)

    def test_handed_over_meanwhile(self):
        # Another dispatch got there first, while this one was still trying an engine.
        self.do("审查", "--code")
        record = next(self.base.glob("state/ai-crew/manual/*.json"))
        record.rename(self.base / "aside")
        self.alpha(f"Path({str(self.base / 'aside')!r}).rename({str(record)!r})\nraise SystemExit(1)")
        self.out = self.base / "second"
        self.assertIn("没交", self.do(code=2) + self.diagnostic())
        self.assertFalse((self.base / "second.手动").exists())
        self.done("qwen", code=2)  # the first one is still there, waiting for its result

    def test_left_over_folder(self):
        self.here.mkdir()
        self.finish("上次的")
        self.assertIn("已经有了", self.do(code=2))
        self.assertFalse(self.waiting())
        self.assertEqual((self.here / "结果.md").read_text(), "上次的")

    def test_cancel_write(self):
        self.do()
        (self.repo / "README").write_text("half")
        (self.repo / "new").write_text("half")
        self.assertIn("已取消", self.cli("done", "--cancel", code=0))
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.rows(), [])
        self.assert_closed()
        self.git("apply", str(self.out) + ".wip-1.patch")
        self.assertEqual([(self.repo / n).read_text() for n in ("README", "new")], ["half", "half"])

    def test_cancel_untouched_and_review(self):
        for role in ("实现", "审查"):
            with self.subTest(role):
                self.do(role, *(["--code"] if role == "审查" else []))
                self.cli("done", "--cancel", code=0)
                self.assert_closed()
        self.assertEqual(list(self.base.glob("*.patch")), [])
        self.assertIn("没有等着交的", self.cli("done", "--cancel", code=2))

    def test_cancelled_review_keeps_the_project(self):
        (self.repo / "README").write_text("mine")
        self.do("审查", "--plan", "--lead", "gpt")
        self.cli("done", "--cancel", code=0)
        self.assertEqual((self.repo / "README").read_text(), "mine")

    def test_cancel_after_a_commit_or_switch(self):
        self.do()
        (self.repo / "README").write_text("half")
        self.git("switch", "-qc", "other")
        self.assertIn("feature", self.cli("done", "--cancel", code=2))
        self.git("switch", "-q", "feature")
        self.wrote_by("qwen")
        self.assertIn("提交", self.cli("done", "--cancel", code=2))
        self.assertEqual((self.repo / "README").read_text(), "half")
        self.assert_kept()
        self.git("reset", "-q", "--soft", "HEAD^")
        self.cli("done", "--cancel", code=0)

    def test_cancel_requires_the_original_worktree(self):
        other = self.base / "other"
        self.git("worktree", "add", "-qb", "elsewhere", str(other))
        self.do(cwd=other)
        self.git("worktree", "remove", str(other))
        self.cli("done", "--cancel", code=2)
        self.assert_kept()
        self.git("worktree", "add", "-q", str(other), "elsewhere")
        self.cli("done", "--cancel", code=0)
        self.assert_closed()

    def test_write_lock(self):
        self.do()
        self.finish()
        fd = os.open(self.repo / ".git", os.O_RDONLY)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            self.assertIn("有人在写", self.done(code=2))
            self.assertIn("有人在写", self.cli("done", "--cancel", code=2))
        finally:
            os.close(fd)
        self.assert_kept()
        self.done()

    def test_engine_may_not_hand_in(self):
        self.do()
        self.finish()
        self.env["CREW_CHILD"] = "1"
        self.done(code=2)
        self.assert_kept()

    def test_done_needs_exactly_one_choice(self):
        self.cli("done", code=2)
        self.cli("done", "--cancel", "--model", "qwen", code=2)
        self.do()
        self.finish()
        self.done("", code=2)
        self.assert_kept()

    def test_no_cooldown_or_program_for_manual(self):
        cooldown = self.base / "state/ai-crew/cooldown/manual"
        cooldown.parent.mkdir(parents=True)
        cooldown.write_text("2099-01-01T00:00:00+00:00")
        marker = self.base / "ran"
        self.alpha(f"Path({str(marker)!r}).touch()")
        adapter = self.base / "config/ai-crew/engines/alpha"
        adapter.rename(adapter.with_name("manual"))
        self.assertIn("manual/qwen", self.cli("who", "审查", code=0))
        self.do("审查", "--code")
        self.assertFalse(marker.exists())
        self.assertEqual(self.rows(), [])

    def test_failed_publication_then_repeat(self):
        self.do()
        (self.repo / "README").write_text("半成品")
        self.finish("交付正文")
        self.out.mkdir()
        self.done(code=2)
        self.assertEqual(self.rows(), [])
        self.assertEqual((self.here / "结果.md").read_text(), "交付正文")
        self.assertEqual((self.repo / "README").read_text(), "半成品")
        self.out.rmdir()
        self.done()
        self.done(code=2)
        self.cli("done", "--cancel", code=2)
        self.assertEqual(self.rows(), [("implementer", "deepseek-v4", "ok", True)])
        self.assertEqual(self.out.read_text(), "交付正文")
        self.assertEqual((self.repo / "README").read_text(), "半成品")

    def test_cancel_keeps_both_patches_and_draft(self):
        old = self.base / "result.wip-1.patch"
        old.write_text("上一次的")
        self.do()
        (self.repo / "README").write_text("已暂存")
        self.git("add", "README")
        (self.repo / "README").write_text("又改了一点")
        self.finish("还没写完")
        self.cli("done", "--cancel", code=0)
        self.cli("done", "--cancel", code=2)
        self.assert_closed()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.git("apply", "--cached", str(self.out) + ".wip-2.index.patch")
        self.git("apply", str(self.out) + ".wip-2.patch")
        self.assertEqual(self.git("show", ":README"), "已暂存")
        self.assertEqual((self.repo / "README").read_text(), "又改了一点")
        self.assertEqual(old.read_text(), "上一次的")
        drafts = self.base.glob("result.手动.草稿-*/结果.md")
        self.assertEqual([file.read_text() for file in drafts], ["还没写完"])

    def test_retry_after_review_cleanup_failure(self):
        self.do("审查", "--code")
        self.finish("结论：通过")
        task = self.here / "任务.md"
        task.unlink()
        task.mkdir()
        self.done("qwen", code=2)
        self.assertTrue(self.waiting())
        task.rmdir()
        self.done("qwen")
        self.assert_closed()
        self.assertEqual(len(self.rows()), 1)
        self.assertIn("通过", self.cli("status", code=0))

    def test_cancel_review_cleanup_can_be_retried(self):
        self.do("审查", "--code")
        task = self.here / "任务.md"
        task.unlink()
        task.mkdir()
        self.cli("done", "--cancel", code=2)
        task.rmdir()
        self.cli("done", "--cancel", code=0)
        self.assert_closed()
        self.assertIn("挂起", self.cli("status", code=0))

    def test_retry_after_cleanup_failure_is_not_a_new_delivery(self):
        self.do()
        self.finish()
        task = self.here / "任务.md"
        task.unlink()
        task.mkdir()  # cannot unlink the task while cleaning up
        self.done(code=2)
        self.assertTrue(self.waiting())
        self.assertEqual(self.out.read_text(), "做好了")
        self.assertEqual(len(self.rows()), 1)
        (self.repo / "README").write_text("交完以后才动的")
        self.finish("交完以后才写的草稿")
        task.rmdir()
        self.cli("done", "--cancel", code=0)
        self.assert_closed()
        self.assertEqual(self.rows(), [("implementer", "deepseek-v4", "ok", False)])
        self.assertEqual((self.repo / "README").read_text(), "交完以后才动的")
        drafts = self.base.glob("result.手动.草稿-*/结果.md")
        self.assertEqual([file.read_text() for file in drafts], ["交完以后才写的草稿"])

    def test_cancel_with_changed_ignore_rules_keeps_the_new_file(self):
        self.do()
        (self.repo / ".gitignore").write_text("draft.txt\n")
        draft = self.repo / "draft.txt"
        draft.write_text("未进补丁的草稿")
        self.assertIn(".gitignore 被改过", self.cli("done", "--cancel", code=2))
        self.assert_kept()
        self.assertEqual((self.repo / ".gitignore").read_text(), "draft.txt\n")
        self.git("restore", ".gitignore")
        self.cli("done", "--cancel", code=0)
        self.assert_closed()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.git("apply", str(self.base / "result.wip-1.patch"))
        self.assertEqual(draft.read_text(), "未进补丁的草稿")

    def test_cancel_stops_while_ignore_rules_are_changed(self):
        sub = self.repo / "notes"
        sub.mkdir()
        (sub / ".gitignore").write_text("private.txt\n")
        self.git("add", "notes/.gitignore")
        self.git("commit", "-qm", "local rules\n\nImplemented-By: gpt")
        private = [self.repo / ".env", self.repo / "进度.md", sub / "private.txt"]
        for path in private:
            path.write_text("private-marker-" + path.name)
        self.do()
        (self.repo / ".gitignore").unlink()
        (sub / ".gitignore").write_text("draft.txt\n")
        (sub / "draft.txt").write_text("recoverable draft")
        self.cli("done", "--cancel", code=2)
        self.assert_kept()
        self.assertEqual(list(self.base.glob("*.patch")), [])
        self.git("restore", ".gitignore", "notes/.gitignore")
        self.cli("done", "--cancel", code=0)
        patches = b"".join(p.read_bytes() for p in self.base.glob("*.patch"))
        self.assertNotIn(b"private-marker", patches)
        self.assertIn(b"recoverable draft", patches)
        for path in private:
            self.assertEqual(path.read_text(), "private-marker-" + path.name)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_changed_info_exclude_stops_cancel_without_leaking(self):
        exclude = self.repo / ".git/info/exclude"
        exclude.write_text("private.txt\n")
        private = self.repo / "private.txt"
        private.write_text("private-content")
        self.do()
        exclude.write_text("draft.txt\n")
        (self.repo / "draft.txt").write_text("hidden draft")
        self.assertIn("private.txt 可能是密钥", self.cli("done", "--cancel", code=2))
        self.assert_kept()
        self.assertEqual(list(self.base.glob("*.patch")), [])
        self.assertEqual(private.read_text(), "private-content")
        self.assertEqual((self.repo / "draft.txt").read_text(), "hidden draft")
        exclude.write_text("private.txt\n")
        self.cli("done", "--cancel", code=0)

    def test_staged_private_file_stops_cancel_before_patch(self):
        private = self.repo / ".env"
        private.write_text("private-content")
        self.do()
        self.git("add", "-f", ".env")
        self.cli("done", "--cancel", code=2)
        self.assert_kept()
        self.assertEqual(list(self.base.glob("*.patch")), [])
        self.assertEqual(private.read_text(), "private-content")
        self.assertEqual(self.git("show", ":.env"), "private-content")

    def test_lost_local_ignore_rules_stop_cancel(self):
        local = self.repo / "local"
        local.mkdir()
        (local / ".gitignore").write_text("*\n")  # ignores itself, so Git has no copy of it
        (local / "deep").mkdir()
        private = local / "deep/private.txt"
        private.write_text("private-content")
        self.do()
        (local / ".gitignore").unlink()
        self.assertIn("private.txt", self.cli("done", "--cancel", code=2))
        self.assert_kept()
        self.assertEqual(list(self.base.glob("*.patch")), [])
        self.assertEqual(private.read_text(), "private-content")

    def test_failed_engine_that_changed_ignore_rules_stops(self):
        self.alpha("import sys\nPath('.gitignore').write_text('draft.txt\\n')\n"
                   "Path('draft.txt').write_text('root draft')\nPath('sub').mkdir(exist_ok=True)\n"
                   "Path('sub/.gitignore').write_text('notes.txt\\n')\n"
                   "Path('sub/notes.txt').write_text('nested draft')\n"
                   "print('quota exceeded', file=sys.stderr)\nraise SystemExit(1)")
        self.do(code=3)
        self.assertFalse(self.waiting())
        self.assertIn("alpha/gpt touched", self.diagnostic())
        self.assertEqual(list(self.base.glob("*.patch")), [])
        self.assertEqual((self.repo / "draft.txt").read_text(), "root draft")
        self.assertEqual((self.repo / "sub/notes.txt").read_text(), "nested draft")

    def test_review_handoff_and_delivery_use_the_repo_lock(self):
        fd = os.open(self.repo / ".git", os.O_RDONLY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.do("审查", "--code", code=2)
        self.assertFalse(self.waiting())
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.do("审查", "--code")
        self.finish()
        fcntl.flock(fd, fcntl.LOCK_EX)
        self.done("qwen", code=2)
        self.assert_kept()
        fcntl.flock(fd, fcntl.LOCK_UN)
        self.done("qwen")

    def test_replaced_output_directory_cannot_receive_a_patch(self):
        parent = self.base / "out"
        self.out = parent / "result"
        self.here = parent / "result.手动"
        self.do()
        self.finish()
        (self.repo / "README").write_text("半成品")
        parent.rename(self.base / "original")
        parent.symlink_to(self.repo)
        self.cli("done", "--cancel", code=2)
        self.assertTrue(self.waiting())
        self.assertEqual((self.repo / "README").read_text(), "半成品")
        parent.unlink()
        (self.base / "original").rename(parent)
        self.done()

    def test_automatic_first(self):
        attachment = self.base / "补充"
        attachment.write_text("也要做这件事")
        args = ("实现", "--with-file", str(attachment), "--allow-cmd", "git status")
        prompt = self.base / "自动提示词"
        self.alpha(f"import sys\nPath({str(prompt)!r}).write_bytes(sys.stdin.buffer.read())\nprint('auto')")
        self.do(*args, code=0)
        self.assertEqual(self.out.read_text(), "auto\n")
        self.assertFalse(self.here.exists() or self.waiting())
        self.alpha("Path('README').write_text('half')\nraise SystemExit(7)")
        self.do(*args)
        expected = prompt.read_bytes() + f"\n\n做完把要交的内容写到 {self.here / '结果.md'}\n".encode()
        self.assertEqual((self.here / "任务.md").read_bytes(), expected)
        self.assertEqual((self.repo / "README").read_text(), "start")
        self.git("apply", "--check", str(self.out) + ".wip-1.patch")
        self.assertIn("+half", (self.base / "result.wip-1.patch").read_text())
        self.finish()
        self.done()  # what alpha left and we put back does not count against the person

    def test_looking_things_up_is_never_by_hand(self):
        roster = ROSTER + "查资料 | manual/qwen | |\n"
        result = research.select({tables.ROSTER: roster}.get, None, self.base, datetime.now(UTC))
        self.assertEqual((result.candidates, len(result.reasons)), ([], 1))
        self.assertIn("还不能只上网", result.reasons[0])


class RosterTest(unittest.TestCase):
    TOKEN = "阿里 Token Plan 个人版（有 Qwen 和 DeepSeek，一份就够互审）"
    CODING = "阿里 Coding Plan（有 Qwen，没有 DeepSeek）"
    WORK = ("implementer", "risky_implementer", "reviewer", "risky_reviewer", "chores")

    def make(self, *names, old=""):
        rows = "".join(f"| {name} | |\n" for name in names)
        return make_roster.make("| 我有什么 | 每日上限 |\n|---|---|\n" + rows, old, None, "2026-12-07")

    def by_hand(self, text):
        """The by-hand models at the end of each row; anything before them must be automatic."""
        found = {}
        for role, cells in tables.roster(text).items():
            models = [c.split("@")[0].removeprefix("manual/") for c in cells if c.startswith("manual/")]
            self.assertTrue(all(c.startswith("manual/") for c in cells[len(cells) - len(models):]), cells)
            found[role] = models
        return found

    def test_last_in_every_row_but_one(self):
        for plan, models in ((self.TOKEN, ["qwen", "deepseek"]), (self.CODING, ["qwen"])):
            text, notes = self.make(plan, "Claude 包月", "Grok 包月")
            self.assertEqual(notes, [f"「{plan}」不许自动调用，轮到它时要你帮忙粘贴一下"])
            self.assertEqual(self.by_hand(text), {**dict.fromkeys(self.WORK, models), "researcher": []})
        text, _ = self.make(self.CODING, self.TOKEN, "Claude 包月")
        self.assertEqual(self.by_hand(text)["reviewer"], ["qwen", "deepseek"])
        self.assertIn("manual/qwen@很高", text)

    def test_counted_by_company(self):
        self.assertEqual(self.by_hand(self.make(self.TOKEN)[0]), dict.fromkeys(self.WORK, ["qwen", "deepseek"]))
        self.make(self.CODING, "Claude 包月")
        single_text, single_notes = self.make(self.CODING)
        self.assertTrue(any("当前只有一家会员" in n for n in single_notes))
        self.assertEqual(tables.roster(single_text)["implementer"], ["manual/qwen@medium"])
        self.assertEqual(tables.roster(single_text)["reviewer"], ["manual/qwen@high"])
        # Two tools carrying the same company's model still count as one company (single-vendor gradient).
        with patch.dict(make_roster.PLANS, codex=(("chatgpt",), "qwen-next")):
            same_text, same_notes = self.make(self.CODING, "ChatGPT 包月")
            self.assertTrue(any("当前只有一家会员" in n for n in same_notes))
            self.assertEqual(tables.roster(same_text)["implementer"][0].partition("@")[2], "medium")
        with self.assertRaisesRegex(ValueError, "至少要有一家"):
            self.make()

    def test_pay_as_you_go_is_not_one_of_them(self):
        for plan in ("阿里 按量付费（Qwen）", "阿里 Token Plan 按量", "别家 Token Plan", "某平台（阿里 Token Plan + Claude）"):
            text, notes = self.make(plan, "Claude 包月", "Grok 包月")
            self.assertNotIn("manual/", text)
            self.assertEqual(notes, [f"「{plan}」还没接好，这次没排进去"])

    def test_hand_edits(self):
        def edited(row):
            old, _ = self.make(self.TOKEN, "Claude 包月")
            line = next(line for line in old.splitlines() if line.startswith("| 实现 |"))
            return old.replace(line, f"| 实现 | {row} | | |")
        again, notes = self.make(self.TOKEN, "Claude 包月", old=edited("manual/qwen3-max"))
        self.assertIn("「实现」你改过，照旧", notes)
        self.assertEqual(tables.roster(again)["implementer"], ["manual/qwen3-max"])
        for row, gone in (("manual/deepseek@高", "deepseek"), ("manual/deepseek-v4", "deepseek")):
            again, notes = self.make(self.CODING, "Claude 包月", old=edited(row))
            self.assertIn(f"「实现」你改过，但里面的 {gone} 已经没有了，重新排了一次", notes)
            self.assertNotIn("deepseek", again)
        # Something we know nothing about is the person's own business.
        again, _ = self.make("Claude 包月", "Grok 包月", old=edited("manual/gpt-6"))
        self.assertIn("manual/gpt-6", again)
        _, notes = self.make("Claude 包月", "Grok 包月", old=edited("manual/qwen"))
        self.assertIn("已经没有了", "".join(notes))
