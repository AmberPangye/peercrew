from contextlib import redirect_stdout
from datetime import date
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

from test_dispatch import ROOT
from crew import demo, install, make_roster

HEADER = "import json, os, sys\nfrom pathlib import Path\nprompt = sys.stdin.read()\n"


class DemoTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.kit = self.top / "kit"
        self.bin = self.top / "bin"
        self.home = self.top / "home"
        self.demo = self.top / "演示"
        self.results = self.top / "演示-结果"
        shutil.copytree(ROOT, self.kit, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        self.subscriptions("Claude 包月", "ChatGPT 包月")
        self.bin.mkdir()
        self.home.mkdir()
        (self.bin / "git").symlink_to(shutil.which("git"))
        self.env = {
            "PATH": str(self.bin),
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.top / "config"),
            "XDG_STATE_HOME": str(self.top / "state"),
            "LC_ALL": "C",
            "PYTHONUTF8": "1",
        }
        self.fake("codex", """
            Path("index.html").write_text("<html>fixed</html>", encoding="utf-8")
            Path(sys.argv[sys.argv.index("-o") + 1]).write_text("改好了", encoding="utf-8")
        """)
        self.fake("claude", """
            assert "检查这次改动有没有做到任务里要求的" in prompt
            assert "fixed" in prompt
            print(json.dumps({"result": "结论：通过\\n没有大问题"}))
        """)

    def subscriptions(self, *names):
        rows = [f"| {name} | | |" for name in names]
        table = "\n".join(["| 我有什么 | 每月多少钱 | 每日上限 |", "|---|---|---|", *rows, ""])
        (self.kit / make_roster.SUBSCRIPTIONS).write_text(table, encoding="utf-8")

    def fake(self, name, body):
        target = self.bin / name
        target.write_text("#!" + sys.executable + "\n" + HEADER + textwrap.dedent(body), encoding="utf-8")
        target.chmod(0o755)
        return target

    def run_demo(self, folder=None, code=0):
        done = subprocess.run(
            [sys.executable, "-B", str(self.kit / "scripts/crew-cli.py"), "demo", str(folder or self.demo)],
            cwd=self.kit, env=self.env, capture_output=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(done.returncode, code, (done.stdout, done.stderr))
        self.assertNotIn("Traceback", done.stderr)
        return done.stdout, done.stderr

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.demo, env=self.env,
                              check=True, capture_output=True, encoding="utf-8").stdout.strip()

    def rows(self):
        path = self.top / "state/ai-crew/usage.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def test_full_demo_passes(self):
        out, _ = self.run_demo()
        rows = self.rows()
        self.assertEqual([(r["role"], r["pool"], r["model"], r["wrote"], r["result"]) for r in rows], [
            ("implementer", "codex", "gpt-6.2-astra", True, "ok"),
            ("reviewer", "claude", "claude-opus-5-5", False, "ok"),
        ])
        self.assertNotEqual(rows[0]["pool"], rows[1]["pool"])
        self.assertEqual(self.git("branch", "--show-current"), "demo")
        self.assertEqual(self.git("remote"), "")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("Implemented-By: codex/gpt-6.2-astra", self.git("log", "-1", "--format=%B"))
        self.assertEqual(self.git("diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"), "index.html")
        self.assertEqual((self.demo / "index.html").read_text(encoding="utf-8"), "<html>fixed</html>")
        review_out = self.results / "审查.md"
        self.assertIn("结论：通过", review_out.read_text(encoding="utf-8"))
        for phrase in (
            "第 1 步：一家 AI 在改，大概要几分钟",
            "gpt-6.2-astra 改好了",
            "第 2 步：另一家 AI 在检查",
            "claude-opus-5-5 检查过，没有大问题。",
            f"它说了什么：{review_out}",
            f"打开 {self.demo / 'index.html'}",
            "看完了，这两个文件夹可以删掉",
            str(self.demo),
            str(self.results),
        ):
            self.assertIn(phrase, out)

    def test_empty_folder_and_reviewer_excludes_writer_company(self):
        # Claude is first for both implementing and reviewing when paired with Grok.
        self.subscriptions("Claude 包月", "Grok 包月")
        self.fake("claude", """
            Path("index.html").write_text("<html>claude-fixed</html>", encoding="utf-8")
            print(json.dumps({"result": "改好了"}))
        """)
        self.fake("grok", """
            assert "claude-fixed" in prompt
            print(json.dumps({"subtype": "success", "is_error": False, "result": "结论：通过"}))
        """)
        self.demo.mkdir()
        out, _ = self.run_demo()
        self.assertEqual([(r["role"], r["pool"], r["model"]) for r in self.rows()], [
            ("implementer", "claude", "claude-opus-5-5"),
            ("reviewer", "grok", "grok-4.7"),
        ])
        self.assertIn("Implemented-By: claude/claude-opus-5-5", self.git("log", "-1", "--format=%B"))
        self.assertIn("claude-opus-5-5 改好了", out)
        self.assertIn("grok-4.7 检查过，没有大问题。", out)

    def test_single_company_demo_passes(self):
        self.subscriptions("Claude 包月")
        self.fake("claude", """
            if "--restricted" in sys.argv:
                assert "claude-solo-fixed" in prompt
                print(json.dumps({"result": "结论：通过"}))
            else:
                Path("index.html").write_text("<html>claude-solo-fixed</html>", encoding="utf-8")
                print(json.dumps({"result": "改好了"}))
        """)
        out, _ = self.run_demo()
        rows = self.rows()
        self.assertEqual([(r["role"], r["pool"], r["effort"], r["result"]) for r in rows], [
            ("implementer", "claude", "medium", "ok"),
            ("reviewer", "claude", "high", "ok"),
        ])
        self.assertIn("第 2 步：同一家 AI 另开干净窗口在检查", out)
        self.assertIn("claude-opus-5-5 检查过，没有大问题。", out)

    def test_review_requests_changes(self):
        self.fake("claude", """
            print(json.dumps({"result": "结论：要改\\nHigh：人数为 0 没处理"}))
        """)
        out, _ = self.run_demo()
        self.assertIn("claude-opus-5-5 挑出了毛病，真正干活时会改好再查一遍。", out)
        self.assertIn(f"它说了什么：{self.results / '审查.md'}", out)
        self.assertIn("你可以这样试", out)
        self.assertIn("看完了，这两个文件夹可以删掉", out)

    def test_review_without_verdict(self):
        self.fake("claude", """
            print(json.dumps({"result": "看了一遍，页面能打开"}))
        """)
        out, _ = self.run_demo()
        self.assertIn("claude-opus-5-5 这次没给出明确结论。", out)
        self.assertNotIn("挑出了毛病", out)
        self.assertNotIn("没有大问题", out)
        self.assertIn(f"它说了什么：{self.results / '审查.md'}", out)
        self.assertIn("看完了，这两个文件夹可以删掉", out)

    def test_writer_must_only_edit_index_html(self):
        marker = self.top / "reviewed"
        self.fake("claude", f"Path({str(marker)!r}).touch()\nprint(json.dumps({{'result': '结论：通过'}}))")
        cases = (
            ("no_edit", 'Path(sys.argv[sys.argv.index("-o") + 1]).write_text("改好了", encoding="utf-8")'),
            ("extra_file", """
                Path("index.html").write_text("<html>fixed</html>", encoding="utf-8")
                Path("extra.txt").write_text("oops", encoding="utf-8")
                Path(sys.argv[sys.argv.index("-o") + 1]).write_text("改好了", encoding="utf-8")
            """),
            ("deleted", """
                Path("index.html").unlink()
                Path(sys.argv[sys.argv.index("-o") + 1]).write_text("改好了", encoding="utf-8")
            """),
        )
        for name, body in cases:
            with self.subTest(case=name):
                self.fake("codex", body)
                folder = self.top / name
                out, _ = self.run_demo(folder, code=1)
                self.assertIn("这次没改成", out)
                self.assertFalse(marker.exists())
                self.assertEqual(self.git("log", "-1", "--format=%s", cwd=folder), "准备演示")

    def test_dispatches_with_repo_root(self):
        alias = self.top / "DemoCase"
        real_repo = demo.Repo
        seen = []

        def fake_repo(path):
            repo = real_repo(path)
            alias.symlink_to(repo.root)
            repo.root = alias
            return repo

        def fake_dispatch(args):
            seen.append(args.workdir)
            return 1

        with (patch.dict(os.environ, self.env, clear=True),
              patch.object(install, "KIT", self.kit),
              patch.object(demo, "Repo", side_effect=fake_repo),
              patch.object(demo.dispatch, "run", side_effect=fake_dispatch),
              redirect_stdout(io.StringIO())):
            code = demo.run(self.demo, date(2026, 12, 7))
        self.assertEqual(code, 1)
        self.assertEqual(seen, [alias])
        self.assertNotEqual(alias, self.demo)

    def test_setup_precheck_and_mid_failure(self):
        self.subscriptions("DeepSeek 按量付费")
        _, err = self.run_demo(code=2)
        self.assertIn("至少要有一家", err)
        self.assertFalse(self.demo.exists())
        self.assertFalse(self.results.exists())

        self.subscriptions("Claude 包月", "ChatGPT 包月")
        (self.bin / "codex").unlink()
        _, err = self.run_demo(code=2)
        self.assertIn("codex", err)
        self.assertFalse(self.demo.exists())
        self.assertFalse(self.results.exists())

        self.fake("codex", "")
        real_git = shutil.which("git")
        git_bin = self.bin / "git"
        git_bin.unlink()
        git_bin.write_text(
            f"#!{sys.executable}\nimport os, sys\n"
            f"if 'commit' in sys.argv[1:]: sys.exit(1)\n"
            f"os.execv({real_git!r}, [{real_git!r}, *sys.argv[1:]])\n",
            encoding="utf-8",
        )
        git_bin.chmod(0o755)
        out, err = self.run_demo(code=2)
        self.assertIn("停在准备阶段", out)
        self.assertIn(str(self.demo), out)
        self.assertIn("重跑请换个新名字", out)
        self.assertNotIn(str(self.results), out)
        self.assertIn("Git 无法完成", err)
        self.assertTrue(self.demo.is_dir())
        self.assertFalse(self.results.exists())

    def test_writer_failure_returns_code_and_skips_review(self):
        marker = self.top / "reviewed"
        self.fake("codex", "print('HTTP 401', file=sys.stderr)\nsys.exit(1)")
        self.fake("claude", f"Path({str(marker)!r}).touch()\nprint(json.dumps({{'result': '结论：通过'}}))")
        out, _ = self.run_demo(code=4)
        self.assertFalse(marker.exists())
        self.assertEqual([(r["role"], r["result"]) for r in self.rows()], [("implementer", "auth")])
        self.assertIn("停在第 1 步", out)
        self.assertTrue(self.demo.is_dir())
        self.assertTrue(self.results.is_dir())

    def test_refuses_bad_targets_without_writing(self):
        self.demo.mkdir()
        keep = self.demo / "keep.txt"
        keep.write_text("mine", encoding="utf-8")
        _, err = self.run_demo(self.demo, code=2)
        self.assertIn("已经有东西了，请换一个新名字", err)
        self.assertNotIn("删", err)
        self.assertEqual(keep.read_text(encoding="utf-8"), "mine")
        self.assertFalse((self.demo / ".git").exists())
        self.assertFalse(self.results.exists())

        plain = self.top / "plain"
        plain.write_text("x", encoding="utf-8")
        _, err = self.run_demo(plain, code=2)
        self.assertIn("已经有东西了，请换一个新名字", err)
        self.assertNotIn("删", err)
        self.assertEqual(plain.read_text(encoding="utf-8"), "x")
        self.assertFalse((self.top / "plain-结果").exists())

        clash = self.top / "clash"
        clash_results = self.top / "clash-结果"
        clash_results.mkdir()
        mine = clash_results / "mine.txt"
        mine.write_text("keep", encoding="utf-8")
        _, err = self.run_demo(clash, code=2)
        self.assertIn("已经有东西了，请换一个新名字", err)
        self.assertNotIn("删", err)
        self.assertFalse(clash.exists())
        self.assertEqual(mine.read_text(encoding="utf-8"), "keep")

        for bad, word in (
            (self.kit, "套件"),
            (self.kit / "inside", "套件"),
            (self.kit.parent, "套件"),
            (self.home, "家目录"),
        ):
            with self.subTest(bad=bad):
                _, err = self.run_demo(bad, code=2)
                self.assertIn(word, err)
        self.assertFalse((self.kit / "inside").exists())
        self.assertEqual(list(self.home.iterdir()), [])

        shutil.rmtree(self.kit / "examples")
        fresh = self.top / "fresh"
        _, err = self.run_demo(fresh, code=2)
        self.assertIn("请在套件文件夹里跑", err)
        self.assertFalse(fresh.exists())
        self.assertFalse((self.top / "fresh-结果").exists())

    def test_manual_plan_skips_first_and_cancels_fallback(self):
        self.subscriptions("阿里 Token Plan 个人版（有 Qwen 和 DeepSeek，一份就够互审）")
        m1 = self.top / "m1"
        out, _ = self.run_demo(m1, code=8)
        self.assertIn("演示要能自动干活的会员，你的这家要手动粘贴，这次先不演示", out)
        self.assertIn("停在第 1 步", out)
        self.assertNotIn("这一步要你帮忙", out)
        self.assertNotIn("已取消", out)
        self.assertFalse((self.top / "m1-结果/实现.md.stderr").exists())
        self.assertEqual(list((self.top / "state/ai-crew/manual").glob("*.json")), [])
        self.assertFalse((self.top / "m1-结果/实现.md.手动").exists())
        self.assertTrue(m1.is_dir())

        self.subscriptions("Claude 包月", "阿里 Coding Plan（有 Qwen，没有 DeepSeek）")
        self.fake("claude", """
            Path("index.html").write_text("<html>ok</html>", encoding="utf-8")
            print(json.dumps({"result": "改好了"}))
        """)
        m2 = self.top / "m2"
        out, _ = self.run_demo(m2, code=8)
        self.assertIn("claude-opus-5-5 改好了", out)
        self.assertIn("演示要能自动干活的会员，你的这家要手动粘贴，这次先不演示", out)
        self.assertIn("停在第 2 步", out)
        self.assertNotIn("这一步要你帮忙", out)
        self.assertNotIn("已取消", out)
        self.assertFalse((self.top / "m2-结果/审查.md.stderr").exists())
        self.assertEqual(list((self.top / "state/ai-crew/manual").glob("*.json")), [])
        self.assertFalse((self.top / "m2-结果/审查.md.手动").exists())
        self.assertTrue(m2.is_dir())

        self.fake("claude", "print('HTTP 429 rate limit', file=sys.stderr)\nsys.exit(1)")
        m3 = self.top / "m3"
        out, _ = self.run_demo(m3, code=8)
        self.assertIn("这一步要你帮忙", out)
        self.assertIn("演示要能自动干活的会员，你的这家要手动粘贴，这次先不演示", out)
        self.assertIn("已取消", out)
        self.assertIn("停在第 1 步", out)
        self.assertEqual(list((self.top / "state/ai-crew/manual").glob("*.json")), [])
        self.assertFalse((self.top / "m3-结果/实现.md.手动").exists())
        self.assertTrue((self.top / "state/ai-crew/cooldown/claude").is_file())
        self.assertTrue(m3.is_dir())


if __name__ == "__main__":
    unittest.main()
