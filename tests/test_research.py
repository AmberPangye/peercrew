import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest

from test_dispatch import DANGER, ROOT, RULES
from crew import engines, research, tables
from crew.choose import Selection
from crew.vendors import resolver

ROSTER = """| 岗位 | 第一位 | 第二位 | 第三位 |
| ---|---|---|--- |
| 实现 | codex/gpt | | |
| 体力活 | codex/gpt | | |
| 危险代码实现 | codex/gpt | | |
| 审查 | claude/claude | | |
| 危险代码审查 | claude/claude | | |
| 查资料 | other/qwen | grok/grok-4@中 | antigravity/gemini |
"""
CARD = "templates/岗位/查资料.md"
GROK = "print(json.dumps(dict(result='grok 查到的', subtype='success', is_error=False)))"
GEMINI = "print(json.dumps(dict(response='gemini 查到的', status='SUCCESS')))"
QUOTA = "sys.exit('You have hit your usage limit. Try again in 3 hours.')"


class ResearchTest(unittest.TestCase):
    """The kit sits in its own folder, and the person is in a folder that is not a repository."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.kit, self.cwd, self.bin = (self.base / name for name in ("kit", "folder", "bin"))
        self.cwd.mkdir()
        self.bin.mkdir()
        shutil.copytree(ROOT / "scripts", self.kit / "scripts", ignore=shutil.ignore_patterns("__pycache__"))
        self.write(self.kit, {tables.ROSTER: ROSTER, tables.RULES: RULES, CARD: "套件岗位卡"})
        self.task, self.out = self.base / "task", self.base / "result"
        self.task.write_text("要查的问题")
        self.env = dict(PATH=os.pathsep.join((str(self.bin), os.defpath)), HOME=str(self.base),
                        XDG_CONFIG_HOME=str(self.base / "config"), XDG_STATE_HOME=str(self.base / "state"),
                        LC_ALL="C", PYTHONUTF8="1", GIT_CEILING_DIRECTORIES=str(self.base))
        self.engine("grok", GROK)
        self.engine("agy", GEMINI)

    def write(self, root, files):
        for path, content in files.items():
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)

    def engine(self, name, body, folder=None):
        target = (folder or self.bin) / name
        target.write_text(f"#!{sys.executable}\nimport json, os, sys\nfrom pathlib import Path\n" + textwrap.dedent(body))
        target.chmod(0o700)

    def cli(self, *args, code=0):
        result = subprocess.run([sys.executable, "-B", str(self.kit / "scripts/crew-cli.py"), *map(str, args)],
                                env=self.env, cwd=self.cwd, capture_output=True, timeout=15, text=True)
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr))
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def look_up(self, *args, code=0):
        return self.cli("do", "查资料", self.task, self.out, *args, code=code)

    def project(self, files):
        def git(*args):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", *args],
                           cwd=self.cwd, env=self.env, check=True, capture_output=True)
        self.write(self.cwd, files)
        git("init", "-qb", "main")
        git("add", ".")
        git("commit", "-qm", "base")

    def test_without_a_project(self):
        self.engine("grok", """
            prompt = Path(sys.argv[sys.argv.index('--prompt-file') + 1]).read_text()
            assert os.listdir() == [] and os.environ['CREW_CHILD'] == '1' and 'MY_TOKEN' not in os.environ
            print(json.dumps(dict(result=prompt, subtype='success', is_error=False)))
        """)
        self.env["MY_TOKEN"] = "x"
        self.assertIn("grok/grok-4@medium 已完成", self.look_up())
        text = self.out.read_text()
        self.assertTrue(text.startswith("> 下面是从网上查来的"))
        self.assertIn("要查的问题", text)
        self.assertIn("套件岗位卡", text)
        row, = map(json.loads, (self.base / "state/ai-crew/usage.jsonl").read_text().splitlines())
        self.assertEqual((row["role"], row["pool"], row["wrote"]), ("researcher", "grok", False))
        self.assertEqual(os.listdir(self.cwd), [])

    def test_git_not_installed(self):
        self.env["PATH"] = str(self.bin)
        self.look_up()

    def test_who(self):
        output = self.cli("who", "查资料")
        self.assertIn("other/qwen：还不能只上网", output)
        self.assertIn("按顺序可派给 grok/grok-4@medium、antigravity/gemini", output)
        self.assertNotIn("grok/", self.cli("who", "查资料", "--only", "gemini"))

    def test_quota_moves_on(self):
        self.engine("grok", QUOTA)
        self.assertIn("antigravity/gemini 已完成", self.look_up())
        self.look_up("--only", "grok", code=6)
        self.engine("agy", QUOTA)
        self.look_up(code=1)
        self.look_up(code=6)

    def test_named(self):
        self.look_up("--only", "Gemini")
        self.assertIn("gemini 查到的", self.out.read_text())
        self.assertIn("没有 claude", self.look_up("--only", "claude", code=2))
        self.assertIn("点名", self.cli("do", "审查", self.task, self.out, "--only", "grok", code=2))

    def test_writing_does_not_stop_anyone(self):
        # An uncommitted change with no stated author would stop a review.
        self.project({tables.ROSTER: ROSTER.replace("grok/grok-4@中 |", "|"),
                      tables.RULES: RULES, tables.RISK: DANGER, CARD: "项目岗位卡"})
        (self.cwd / "new").write_text("x")
        (self.cwd / CARD).write_text("没合并的岗位卡")
        self.engine("agy", "print(json.dumps(dict(response=sys.argv[-1], status='SUCCESS')))")
        self.assertIn("antigravity/gemini 已完成", self.look_up())
        self.assertIn("项目岗位卡", self.out.read_text())

    def test_unrelated_repository_uses_the_kit(self):
        self.project({"README": "x"})
        self.assertIn("grok/grok-4@medium 已完成", self.look_up())

    def test_project_from_before_this_role(self):
        self.project({tables.ROSTER: ROSTER})
        self.look_up()
        (self.cwd / tables.ROSTER).write_text(ROSTER[:ROSTER.index("| 查资料")])
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid", "commit", "-qam", "x"],
                       cwd=self.cwd, env=self.env, check=True)
        self.look_up(code=5)

    def test_engine_inside_the_project_is_not_run(self):
        self.project({"README": "x"})
        self.engine("grok", GROK, self.cwd)
        self.env["PATH"] = os.pathsep.join((str(self.cwd), self.env["PATH"]))
        (self.bin / "grok").unlink()
        self.assertIn("antigravity/gemini 已完成", self.look_up())

    def test_only_a_question(self):
        for args in (["--with-file", self.task], ["--allow-cmd", "ls"], ["--allow-tests"], ["--risky"],
                     ["--lead", "qwen"], ["--doc", "--lead", "qwen"]):
            with self.subTest(args=args):
                self.assertIn("只上网", self.look_up(*args, code=2))
        self.task.write_text("长" * 40000)
        self.assertIn("太长", self.look_up(code=2))

    def test_no_row_or_no_card(self):
        (self.kit / tables.ROSTER).write_text(ROSTER[:ROSTER.index("| 查资料")])
        self.look_up(code=5)
        self.assertIn("由主导自己查", Path(str(self.out) + ".stderr").read_text())
        (self.kit / CARD).unlink()
        self.assertIn("缺少岗位卡", self.look_up(code=2))

    def log_engine(self, name, mark, kind):
        if kind == "grok":
            body = f'''
                prompt = Path(sys.argv[sys.argv.index("--prompt-file") + 1]).read_text()
                assert os.listdir() == []
                with (Path(os.environ["HOME"]) / "seen").open("a") as handle:
                    handle.write(prompt + "\\n---END---\\n")
                print(json.dumps(dict(result={mark!r}, subtype="success", is_error=False)))
            '''
        else:
            body = f'''
                prompt = next(arg[3:] for arg in sys.argv if arg.startswith("-p="))
                assert os.listdir() == []
                with (Path(os.environ["HOME"]) / "seen").open("a") as handle:
                    handle.write(prompt + "\\n---END---\\n")
                print(json.dumps(dict(response={mark!r}, status="SUCCESS")))
            '''
        self.engine(name, body)

    def prompts(self):
        return (self.base / "seen").read_text().split("\n---END---\n")[:-1]

    def test_decide_two_vendors_cannot_see_each_other(self):
        self.log_engine("grok", "GROK_MARK", "grok")
        self.log_engine("agy", "GEMINI_MARK", "agy")
        self.assertIn("两家各自查完了", self.look_up("--decide"))
        first, second = self.prompts()
        self.assertNotIn("GROK_MARK", first + second)
        self.assertNotIn("GEMINI_MARK", first + second)
        self.assertNotIn("第二轮", first + second)
        self.assertIn("GROK_MARK", self.out.read_text())
        other = Path(str(self.out) + ".对照")
        self.assertIn("GEMINI_MARK", other.read_text())
        self.assertNotIn("GROK_MARK", other.read_text())
        self.assertNotIn("GEMINI_MARK", self.out.read_text())

    def test_decide_named_vendor_runs_two_rounds(self):
        self.log_engine("grok", "ROUND_MARK", "grok")
        self.engine("agy", "raise SystemExit('第二家不该被点名叫来')")
        self.assertIn("同家两轮", self.look_up("--decide", "--only", "grok"))
        first, second = self.prompts()
        self.assertNotIn("第二轮", first)
        self.assertIn("第二轮", second)
        self.assertNotIn("ROUND_MARK", second)
        other = Path(str(self.out) + ".对照")
        self.assertIn("第 1 轮", self.out.read_text())
        self.assertIn("第 2 轮", other.read_text())
        self.assertIn("ROUND_MARK", other.read_text())

    def test_decide_one_success_is_not_enough(self):
        self.engine("grok", QUOTA)
        self.log_engine("agy", "GEMINI_MARK", "agy")
        said = self.look_up("--decide", code=1)
        self.assertIn("不能只凭", said)
        self.assertNotIn("两家各自查完了", said)
        self.assertFalse(self.out.exists())
        self.assertFalse(Path(str(self.out) + ".对照").exists())

    def test_decide_stops_when_the_second_lookup_fails(self):
        self.log_engine("grok", "GROK_MARK", "grok")
        self.engine("agy", QUOTA)
        self.assertIn("不能只凭", self.look_up("--decide", code=1))
        self.assertFalse(self.out.exists())
        self.assertFalse(Path(str(self.out) + ".对照").exists())

    def test_decide_waits_when_another_vendor_is_cooling(self):
        cooled = self.base / "state/ai-crew/cooldown"
        cooled.mkdir(parents=True)
        (cooled / "grok").write_text("2999-01-01T00:00:00+00:00")
        self.engine("agy", "raise SystemExit('另一家还在，不该先查')")
        said = self.look_up("--decide", code=6)
        self.assertIn("不能改成同家两轮", said)
        self.assertIn("额度池", said)
        self.assertNotIn("同家两轮检索都完成了", said)
        self.assertFalse(self.out.exists())

    def test_decide_refuses_to_overwrite_the_question(self):
        covered = Path(str(self.out) + ".对照")
        covered.write_text("ORIGINAL")
        said = self.cli("do", "查资料", covered, self.out, "--decide", code=2)
        self.assertIn("盖住", said)
        self.assertEqual(covered.read_text(), "ORIGINAL")

    def test_decide_refuses_to_mix_previous_results(self):
        old = Path(str(self.out) + ".对照")
        old.write_text("旧结果")
        self.assertIn("新的输出文件名", self.look_up("--decide", code=2))
        self.assertEqual(old.read_text(), "旧结果")
        self.assertFalse(self.out.exists())

    def test_ordinary_lookup_cannot_reuse_a_decision_pair(self):
        self.look_up("--decide")
        original = self.out.read_text()
        self.assertIn("对照文件", self.look_up(code=2))
        self.assertEqual(self.out.read_text(), original)

    def test_never_overwrites_the_ledger(self):
        ledger = self.base / "state/ai-crew/usage.jsonl"
        self.write(ledger.parent, {ledger.name: "旧记录"})
        self.assertIn("状态目录外", self.cli("do", "查资料", self.task, ledger, "--decide", code=2))
        self.assertEqual(ledger.read_text(), "旧记录")

    def test_decide_rejects_model_pool_vendor_mismatch(self):
        wrong = ROSTER.replace("antigravity/gemini", "antigravity/grok")
        self.write(self.kit, {tables.ROSTER: wrong})
        self.assertIn("不是同一厂商", self.look_up("--decide", code=2))

    def test_decide_never_tries_a_third_vendor_after_a_stop(self):
        candidates = ["grok/grok-4", "antigravity/gemini", "claude/claude"]
        for code in (2, 3, 4):
            with self.subTest(code=code):
                attempted = []

                def lookup(selection, *_):
                    attempted.extend(selection.candidates)
                    return 0 if len(attempted) == 1 else code

                result = research._decision_attempts(
                    Selection(candidates, [], None), "问题", lambda: None,
                    resolver(), candidates, lookup,
                )
                self.assertEqual(result, code)
                self.assertEqual(attempted, candidates[:2])

    def test_ordinary_lookup_does_not_count_the_second_round(self):
        suffix = "\n\n--- 查资料.md ---\n套件岗位卡"
        room = engines.SEARCH_PROMPT_CAP - len(suffix.encode()) - 20
        self.task.write_text("x" * room)
        self.assertIn("grok", self.look_up())
        self.assertIn("太长", self.look_up("--decide", code=2))

    def test_decide_is_only_for_lookup(self):
        self.assertIn("只有查资料", self.cli("do", "审查", self.task, self.out, "--decide", "--code", "--lead", "gpt", code=2))


class SearchCommandTest(unittest.TestCase):
    def argv(self, engine):
        with tempfile.TemporaryDirectory() as temp:
            prompt = Path(temp) / "prompt"
            prompt.write_text("task")
            return engines.command(engines.Candidate(engine, "model", "medium"), "search", Path(temp), prompt,
                                   Path(temp) / "out", ["git log"])

    def test_web_tools_only(self):
        for engine in ("claude", "grok"):
            with self.subTest(engine=engine):
                argv = self.argv(engine)
                self.assertEqual(argv[argv.index("--tools") + 1], "WebSearch,WebFetch")
                self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
                for tool in ("Read", "Write", "Edit", "Bash"):
                    self.assertNotIn(tool, " ".join(argv))
        claude, grok = self.argv("claude"), self.argv("grok")
        self.assertLessEqual({"--safe-mode", "--restricted", "--strict-mcp-config"}, set(claude))
        self.assertEqual(claude[claude.index("--allowedTools") + 1], "WebSearch,WebFetch")
        self.assertIn("--no-memory", grok)
        for flag, rules in (("--allow", ["WebSearch", "WebFetch"]), ("--deny", ["MCPTool", "mcp__*"])):
            self.assertEqual([grok[i + 1] for i, a in enumerate(grok) if a == flag], rules)
        agy = self.argv("antigravity")
        permissions = json.loads(agy[agy.index("--settings") + 1])["permissions"]
        self.assertEqual((list(permissions), agy[-1]), (["deny"], "-p=task"))
        self.assertLessEqual({"read_file(*)", "write_file(*)", "edit_file(*)", "file(*)", "command(*)", "mcp(*)"},
                             set(permissions["deny"]))

        codex = self.argv("codex")
        self.assertLessEqual({"--ignore-user-config", "--ignore-rules"}, set(codex))
        self.assertNotIn("--sandbox", codex)  # it would replace the stricter permissions below
        for flag, values in (
            ("--disable", ["shell_tool", "unified_exec", "view_image", "apps", "plugins", "hooks", "multi_agent",
                           "browser_use", "computer_use", "image_generation"]),
            ("-c", ['default_permissions="web"', 'permissions.web.filesystem={":minimal"="read"}',
                    'web_search="live"', 'model_reasoning_effort="medium"'])):
            self.assertEqual([codex[i + 1] for i, a in enumerate(codex) if a == flag], values)

    def test_sealed_cannot_read_files(self):
        def argv(engine):
            with tempfile.TemporaryDirectory() as temp:
                prompt = Path(temp) / "prompt"
                prompt.write_text("task")
                return engines.command(engines.Candidate(engine, "model", "medium"), "sealed", Path(temp), prompt,
                                       Path(temp) / "out", ["git log"])

        grok = argv("grok")
        self.assertEqual(grok[grok.index("--tools") + 1], "")
        self.assertIn("--disable-web-search", grok)
        self.assertNotIn("--allow", grok)
        self.assertEqual([grok[i + 1] for i, item in enumerate(grok) if item == "--deny"],
                         ["Read", "Grep", "Glob", "Edit", "Write", "Bash", "WebSearch", "WebFetch", "MCPTool", "mcp__*"])
        claude = argv("claude")
        self.assertEqual(claude[claude.index("--tools") + 1], "")
        self.assertNotIn("Read", claude)
        codex = argv("codex")
        self.assertNotIn("--sandbox", codex)
        self.assertNotIn('web_search="live"', codex)
        self.assertIn('web_search="disabled"', codex)
        self.assertIn('permissions.web.filesystem={":minimal"="read"}', codex)
        with self.assertRaises(ValueError):
            argv("antigravity")

    def test_untested_engines_are_refused(self):
        with self.assertRaises(ValueError):
            self.argv("other")
