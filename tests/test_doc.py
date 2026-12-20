import fcntl
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from test_dispatch import ROOT, RULES
from crew import tables

ROSTER = """| 岗位 | 第一位 |
| --- | --- |
| 实现 | claude/claude-opus |
| 体力活 | claude/claude-opus |
| 危险代码实现 | claude/claude-opus |
| 审查 | grok/grok-4 |
| 危险代码审查 | grok/grok-4 |
| 查资料 | grok/grok-4 |
"""
SINGLE = ROSTER.replace("claude/claude-opus", "grok/grok-4")
SUBS = "| 我有什么 | 每月多少钱 |\n|---|---|\n| Grok 包月 | |\n"
MANUAL = ROSTER.replace("| 审查 | grok/grok-4 |", "| 审查 | manual/qwen |").replace(
    "| 危险代码审查 | grok/grok-4 |", "| 危险代码审查 | manual/qwen |")
PASS = "print(json.dumps(dict(result='结论：通过', subtype='success', is_error=False)))"


class DocReviewTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.kit, self.cwd, self.bin = (self.base / name for name in ("kit", "folder", "bin"))
        self.cwd.mkdir()
        self.bin.mkdir()
        shutil.copytree(ROOT / "scripts", self.kit / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        self.write(self.kit, {
            tables.ROSTER: ROSTER, tables.RULES: RULES,
            "templates/岗位/审查.md": "审查岗位卡", "templates/岗位/安全审查.md": "安全岗位卡",
        })
        self.task, self.out = self.base / "材料.md", self.base / "result"
        self.task.write_text("要审的材料 UNIQUE_DOC")
        (self.cwd / "旁边.txt").write_text("UNIQUE_NEIGHBOR")
        self.env = dict(PATH=os.pathsep.join((str(self.bin), os.defpath)), HOME=str(self.base),
                        XDG_CONFIG_HOME=str(self.base / "config"), XDG_STATE_HOME=str(self.base / "state"),
                        LC_ALL="C", PYTHONUTF8="1", GIT_CEILING_DIRECTORIES=str(self.base))
        self.engine("grok", f'''
            prompt = Path(sys.argv[sys.argv.index("--prompt-file") + 1]).read_text()
            assert os.listdir() == [] and "UNIQUE_NEIGHBOR" not in prompt and "UNIQUE_DOC" in prompt
            Path(os.environ["HOME"], "prompt").write_text(prompt)
            {PASS}
        ''')

    def write(self, root, files):
        for path, content in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

    def engine(self, name, body):
        target = self.bin / name
        target.write_text(f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n" + textwrap.dedent(body))
        target.chmod(0o700)

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, "-B", str(self.kit / "scripts/crew-cli.py"), *map(str, args)],
                                env=self.env, cwd=self.cwd, capture_output=True, timeout=15, text=True)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def review(self, *args, code=0):
        return self.cli("do", "审查", self.task, self.out, "--doc", *args, code=code)

    def row(self):
        return json.loads((self.base / "state/ai-crew/usage.jsonl").read_text().splitlines()[-1])

    def test_other_vendor_without_a_repository(self):
        said = self.review("--lead", "claude/claude-opus")
        self.assertIn("grok/grok-4 已完成", said)
        self.assertNotIn("单家模式", said)
        text = (self.base / "prompt").read_text()
        self.assertIn("审查岗位卡", text)
        self.assertNotIn("安全岗位卡", text)
        self.assertNotIn("UNIQUE_NEIGHBOR", text)
        row = self.row()
        self.assertEqual((row["role"], row["pool"], row["doc_review"], row["verdict"], row["wrote"]),
                         ("reviewer", "grok", True, True, False))
        self.assertNotIn("head", row)
        self.assertNotIn("single_vendor_review", row)
        self.assertEqual(row["branch"], "doc")
        self.assertEqual(os.listdir(self.cwd), ["旁边.txt"])

    def test_single_vendor_clean_window(self):
        self.write(self.kit, {tables.ROSTER: SINGLE, "tables/1-我的订阅.md": SUBS})
        said = self.review("--lead", "grok/grok-4")
        self.assertIn("单家模式", said)
        row = self.row()
        self.assertTrue(row["single_vendor_review"])
        self.assertTrue(row["doc_review"])
        self.assertNotIn("head", row)

    def test_same_vendor_is_refused_when_another_exists(self):
        self.assertIn("排不出", self.review("--lead", "grok/grok-4", code=5))

    def test_risky_includes_the_security_card(self):
        self.review("--lead", "claude/claude-opus", "--risky")
        self.assertIn("安全岗位卡", (self.base / "prompt").read_text())
        self.assertEqual(self.row()["role"], "risky_reviewer")

    def test_flags_and_secrets(self):
        self.assertIn("--lead", self.review(code=2))
        self.assertIn("不要加", self.review("--lead", "claude/claude-opus", "--code", code=2))
        self.assertIn("同一个文件", self.cli("do", "审查", self.task, self.task, "--doc", "--lead", "claude/claude-opus", code=2))
        secret = self.base / ".env"
        secret.write_text("TOKEN=x")
        self.assertIn("密钥", self.cli("do", "审查", secret, self.out, "--doc", "--lead", "claude/claude-opus", code=2))

    def test_diagnostic_cannot_replace_an_attachment(self):
        attachment = Path(str(self.out) + ".stderr")
        attachment.write_text("仍保留的附件")
        self.assertIn("不能是同一个文件",
                      self.review("--lead", "claude/claude-opus", "--with-file", attachment, code=2))
        self.assertEqual(attachment.read_text(), "仍保留的附件")

    def test_no_repository_cannot_overwrite_the_kit(self):
        card = self.kit / "templates/岗位/审查.md"
        self.assertIn("岗位说明目录外",
                      self.cli("do", "审查", self.task, card, "--doc", "--lead", "claude/claude-opus", code=2))
        self.assertEqual(card.read_text(), "审查岗位卡")

    def test_manual_done_respects_the_no_repository_lock(self):
        self.write(self.kit, {tables.ROSTER: MANUAL})
        self.review("--lead", "claude/claude-opus", code=8)
        state = self.base / "state/ai-crew"
        fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.assertIn("正在交接", self.cli("done", "--cancel", code=2))
        self.assertTrue((self.out.parent / (self.out.name + ".手动")).exists())

    def test_inside_a_repository_does_not_read_or_merge_as_code(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                           cwd=self.cwd, env=self.env, check=True, capture_output=True)
        git("init", "-qb", "main")
        git("add", ".")
        git("commit", "-qm", "base")
        (self.cwd / "未提交.txt").write_text("UNIQUE_DIRTY")
        self.review("--lead", "claude/claude-opus")
        self.assertNotIn("UNIQUE_DIRTY", (self.base / "prompt").read_text())
        self.assertNotIn("head", self.row())
        self.assertIn("工作树", self.cli("do", "审查", self.task, self.cwd / "out", "--doc", "--lead", "claude/claude-opus", code=2))

    def test_table_mismatch_stops_before_dispatch(self):
        two = "| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n| Grok 包月 | |\n"
        self.write(self.kit, {tables.ROSTER: SINGLE, "tables/1-我的订阅.md": two})
        self.assertIn("不一致", self.review("--lead", "grok/grok-4", code=2))
        self.assertFalse((self.base / "prompt").exists())

    def test_hardlinked_secret_is_refused(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                           cwd=self.cwd, env=self.env, check=True, capture_output=True)
        git("init", "-qb", "main")
        secret = self.cwd / ".env"
        secret.write_text("TOKEN=x")
        git("add", ".")
        git("commit", "-qm", "base")
        notes = self.cwd / "notes.md"
        os.link(secret, notes)
        said = self.cli("do", "审查", notes, self.out, "--doc", "--lead", "claude/claude-opus", code=2)
        self.assertIn("密钥", said)
        self.assertFalse((self.base / "prompt").exists())

    def test_repository_without_main_stops(self):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                           cwd=self.cwd, env=self.env, check=True, capture_output=True)
        git("init", "-qb", "master")
        git("add", ".")
        git("commit", "-qm", "base")
        said = self.review("--lead", "claude/claude-opus", code=2)
        self.assertIn("main", said)
        self.assertFalse((self.base / "prompt").exists())

    def test_replaced_handoff_folder_is_refused(self):
        self.write(self.kit, {tables.ROSTER: MANUAL})
        self.review("--lead", "claude/claude-opus", code=8)
        folder = self.out.parent / (self.out.name + ".手动")
        folder.rename(self.out.parent / "挪走")
        folder.mkdir()
        (folder / "结果.md").write_text("结论：通过\n")
        self.assertIn("换过", self.cli("done", "--model", "qwen", code=2))
        self.assertFalse(self.out.exists())

    def test_manual_handoff_without_git(self):
        self.write(self.kit, {tables.ROSTER: MANUAL})
        said = self.review("--lead", "claude/claude-opus", code=8)
        self.assertIn("审这份材料", said)
        folder = self.out.parent / (self.out.name + ".手动")
        task = (folder / "任务.md").read_text()
        self.assertIn("UNIQUE_DOC", task)
        self.assertNotIn("UNIQUE_NEIGHBOR", task)
        (folder / "结果.md").write_text("结论：通过\n")
        self.assertIn("manual/qwen 已完成", self.cli("done", "--model", "qwen"))
        self.assertEqual(self.out.read_text(), "结论：通过\n")
        row = self.row()
        self.assertEqual((row["pool"], row["model"], row["doc_review"], row["verdict"]), ("manual", "qwen", True, True))
        self.assertNotIn("head", row)
        self.assertEqual(list((self.base / "state/ai-crew/manual").glob("*.json")), [])

    def test_fallback_is_marked_and_not_a_code_review(self):
        cooled = self.base / "state/ai-crew/cooldown"
        cooled.mkdir(parents=True)
        (cooled / "claude").write_text("2999-01-01T00:00:00+00:00")
        self.engine("claude", "raise SystemExit('冷却中的那家不该被叫来')")
        both = """| 岗位 | 第一位 | 第二位 |
| --- | --- | --- |
| 实现 | claude/claude-opus | |
| 体力活 | claude/claude-opus | |
| 危险代码实现 | claude/claude-opus | |
| 审查 | claude/claude-opus | grok/grok-4 |
| 危险代码审查 | claude/claude-opus | grok/grok-4 |
| 查资料 | grok/grok-4 | |
"""
        self.write(self.kit, {tables.ROSTER: both})
        self.assertIn("冷却", self.review("--lead", "grok/grok-4", code=6))
        said = self.review("--lead", "grok/grok-4", "--allow-same-vendor")
        self.assertIn("临时降级", said)
        row = self.row()
        self.assertTrue(row["same_vendor_fallback"])
        self.assertTrue(row["doc_review"])
        self.assertNotIn("head", row)
        self.assertNotIn("single_vendor_review", row)
