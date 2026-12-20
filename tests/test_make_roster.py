from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from test_dispatch import ROOT
from crew import make_roster, tables
from crew.engines import SEARCHERS

TWO = ["Claude 包月", "ChatGPT 包月"]


def table(*names):
    return "\n".join(["| 我有什么 | 每月多少钱 | 每日上限 |", "|---|---|---|", *(f"| {n} | | |" for n in names)])


def make(names, old="", vendors=None):
    return make_roster.make(table(*names), old, vendors, "2026-12-07")


class MakeRosterTest(unittest.TestCase):
    def test_every_pair_can_work(self):
        names = ["Claude Max", "ChatGPT Plus", "Google AI Pro（Gemini）", "Grok 包月"]
        for a in range(4):
            for b in range(a):
                with self.subTest(names[a], other=names[b]):
                    text, notes = make([names[a], names[b]])
                    roster = tables.roster(text)
                    self.assertEqual(notes, [])
                    for role in ("implementer", "risky_implementer", "reviewer", "risky_reviewer", "chores"):
                        self.assertEqual(len({c.split("/")[0] for c in roster[role]}), 2)

    def test_everything(self):
        roster = tables.roster(make([*TWO, "Gemini 包月", "Grok 包月"])[0])
        pools = [c.split("/")[0] for c in roster["researcher"]]
        self.assertEqual(pools[:2], ["grok", "antigravity"])
        self.assertLessEqual(set(pools), SEARCHERS)
        self.assertEqual(roster["implementer"][0].partition("@")[2], "high")

    def test_single_company_uses_gradient_and_zero_refused(self):
        for names in ([], ["DeepSeek 按量付费"], ["Kimi"]):
            with self.subTest(names=names), self.assertRaisesRegex(ValueError, "至少要有一家"):
                make(names)
        for names in (["Claude 包月"], ["Claude Pro", "Claude Max"], ["Claude 包月", "DeepSeek 按量付费"]):
            with self.subTest(names=names):
                text, notes = make(names)
                roster = tables.roster(text)
                self.assertTrue(any("当前只有一家会员" in n for n in notes))
                self.assertEqual(roster["implementer"], ["claude/claude-opus-5-5@medium"])
                self.assertEqual(roster["reviewer"], ["claude/claude-opus-5-5@high"])
                self.assertEqual(roster["risky_implementer"], ["claude/claude-opus-5-5@high"])
                self.assertEqual(roster["risky_reviewer"], ["claude/claude-opus-5-5@xhigh"])
                self.assertEqual(roster["chores"], ["claude/claude-opus-5-5@medium"])
                self.assertEqual(roster["researcher"], ["claude/claude-opus-5-5@medium"])
        # Upgrading from 1 company to 2 companies automatically restores cross-vendor effort levels.
        single_text, _ = make(["Claude 包月"])
        upgraded, notes = make(TWO, single_text)
        self.assertEqual(notes, [])
        upgraded_roster = tables.roster(upgraded)
        self.assertEqual(upgraded_roster["implementer"][0].partition("@")[2], "high")
        self.assertEqual(upgraded_roster["risky_implementer"][0].partition("@")[2], "xhigh")

    def test_plans_we_cannot_use_yet(self):
        text, notes = make([*TWO, "Gemini API", "谷歌API充值", "某平台（Claude + Gemini）", "阿里 Token Plan 个人版（有 Qwen）", "Kimi"])
        self.assertEqual(notes, [f"「{name}」还没接好，这次没排进去"
                                 for name in ("Gemini API", "谷歌API充值", "某平台（Claude + Gemini）")]
                         + ["「阿里 Token Plan 个人版（有 Qwen）」不许自动调用，轮到它时要你帮忙粘贴一下",
                            "「Kimi」还没接好，这次没排进去"])
        self.assertIn("manual/deepseek", text)
        self.assertNotIn("gemini", text)

    def test_hand_edits_stay(self):
        text, _ = make(TWO)
        role = next(line for line in text.splitlines() if line.startswith("| 实现 |"))
        edited = text.replace(role, "| 实现 | claude/claude-opus-5-5@最高 | |")
        again, notes = make([*TWO, "Grok 包月"], edited)
        self.assertEqual(notes, ["「实现」你改过，照旧"])
        self.assertEqual(tables.roster(again)["implementer"], ["claude/claude-opus-5-5@max"])
        self.assertIn("grok", again)  # the other rows follow the new plans
        third, notes = make([*TWO, "Grok 包月"], again)
        self.assertEqual((third, len(notes)), (again, 1))
        gone, notes = make(["ChatGPT 包月", "Grok 包月"], edited)
        self.assertNotIn("claude", gone)
        self.assertIn("已经没有了", notes[0])

    def test_hand_edits_survive_anything_short_of_deleting_them(self):
        text, _ = make([*TWO, "Grok 包月"])
        role = next(line for line in text.splitlines() if line.startswith("| 实现 |"))
        edited = text.replace(role, "| 实现 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 | |")
        same, _ = make(TWO, edited)  # what we would have generated anyway
        self.assertNotIn("grok", "".join(tables.roster(make([*TWO, "Grok 包月"], same)[0])["implementer"]))
        comment = edited.index("<!--")
        for old in (edited[:comment], edited[:comment] + edited[comment:].replace(" ", "\n")):
            with self.subTest(old=old[comment:]):
                self.assertIn("「实现」你改过，照旧", make(TWO, old)[1])

    def test_a_hand_edit_that_nobody_could_review_is_refused(self):
        text, _ = make(TWO)
        for role in ("审查", "实现"):
            line = next(line for line in text.splitlines() if line.startswith(f"| {role} |"))
            text = text.replace(line, f"| {role} | claude/claude-opus-5-5 | |")
        with self.assertRaisesRegex(ValueError, "没人能审"):
            make(TWO, text)
        # Even shrinking EVERY row to one company is refused when Table 1 still has two companies.
        shrunk = "\n".join(
            f"| {role} | claude/claude-opus-5-5@高 | |"
            for role in ("实现", "危险代码实现", "审查", "危险代码审查", "体力活", "查资料")
        )
        with self.assertRaisesRegex(ValueError, "表 1 有多家会员"):
            make(TWO, "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n" + shrunk + "\n")
        # Single subscription must NOT keep hand-edited candidates from another vendor or unknown pool (e.g. puppet/*).
        for smuggled_cell in ("puppet/grok-4.7@高", "puppet/claude-opus-5-5@高"):
            smuggled = (
                "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n"
                f"| 审查 | claude/claude-opus-5-5@高 | {smuggled_cell} |\n"
            )
            with self.subTest(cell=smuggled_cell), self.assertRaisesRegex(ValueError, "表 1 只有一家会员"):
                make(["Claude 包月"], smuggled)

    def test_own_vendor_table(self):
        text, _ = make(TWO)
        line = next(line for line in text.splitlines() if line.startswith("| 体力活 |"))
        edited = text.replace(line, "| 体力活 | mine/kimi | |")
        with self.assertRaises(ValueError):
            make(TWO, edited)
        again, _ = make(TWO, edited, "型号开头 | 厂商\n---|---\nkimi | moonshot\n")
        self.assertIn("mine/kimi", again)

    def test_command(self):
        with tempfile.TemporaryDirectory() as temp:
            def run():
                return subprocess.run([sys.executable, "-B", str(ROOT / "scripts/crew-cli.py"), "roster"], cwd=temp,
                                      capture_output=True, text=True)
            result = run()
            self.assertEqual((result.returncode, "项目文件夹" in result.stderr), (2, True))
            target = Path(temp) / "tables"
            target.mkdir()
            for name in (make_roster.SUBSCRIPTIONS, tables.ROSTER):  # the kit's own: a list of plans, and an example
                (Path(temp) / name).write_text((ROOT / name).read_text())
            mine = Path(temp) / make_roster.SUBSCRIPTIONS
            mine.write_text(mine.read_text().replace("| Grok 包月 | |\n", "| Grok 包月 | |\n| DeepSeek 按量付费 | |\n"))
            result = run()
            self.assertEqual(result.returncode, 0)
            self.assertIn("「DeepSeek 按量付费」还没接好", result.stdout)
            self.assertIn("合并进主分支后生效", result.stdout)
            made = (Path(temp) / tables.ROSTER).read_text()
            tables.roster(made)
            (Path(temp) / make_roster.SUBSCRIPTIONS).write_text(table("Claude 包月"))
            single_res = run()
            self.assertEqual(single_res.returncode, 0)
            self.assertIn("当前只有一家会员", single_res.stdout)
            single_made = (Path(temp) / tables.ROSTER).read_text()
            self.assertEqual(tables.roster(single_made)["implementer"], ["claude/claude-opus-5-5@medium"])
            (Path(temp) / make_roster.SUBSCRIPTIONS).write_text(table("DeepSeek 按量付费"))
            self.assertEqual(run().returncode, 2)
            self.assertEqual((Path(temp) / tables.ROSTER).read_text(), single_made)
