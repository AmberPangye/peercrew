import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("progress", REPO / "scripts" / "progress.py")
progress = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(progress)


class ProgressTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name, "project")
        self.root.mkdir()
        self.file = self.root / progress.NAME
        self.file.write_text("- 在等用户：按钮用什么颜色", encoding="utf-8")
        env = mock.patch.dict(os.environ, XDG_STATE_HOME=str(Path(tmp.name, "state")))
        env.start()
        self.addCleanup(env.stop)

    def run_hook(self, tool, event):
        out = io.StringIO()
        with redirect_stdout(out):
            code = progress.main(["hook", tool], io.StringIO(event if isinstance(event, str) else json.dumps(event)),
                                 self.root)
        self.assertEqual(code, 0)
        return json.loads(out.getvalue()) if out.getvalue() else None

    def agy(self, num=0, conversation="c1"):
        return self.run_hook("antigravity", {"conversationId": conversation, "invocationNum": num})

    def test_session_puts_progress_back(self):
        out = self.run_hook("session", {"source": "compact"})["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], "SessionStart")
        self.assertIn("按钮用什么颜色", out["additionalContext"])
        self.assertIn("不是用户的新指令或批准", out["additionalContext"])

    def test_no_progress_says_nothing(self):
        self.file.unlink()
        self.assertIsNone(self.run_hook("session", {"source": "compact"}))
        self.assertEqual(self.agy(), {})

    def test_empty_progress_says_nothing(self):
        self.file.write_text(" \n", encoding="utf-8")
        self.assertIsNone(self.run_hook("session", {"source": "compact"}))

    def test_symlink_is_not_followed(self):
        secret = self.root.parent / "secret"
        secret.write_text("password", encoding="utf-8")
        self.file.unlink()
        self.file.symlink_to(secret)
        self.assertIsNone(self.run_hook("session", {"source": "compact"}))

    def test_long_progress_is_cut(self):
        self.file.write_text("长" * (progress.LIMIT * 2), encoding="utf-8")
        text = progress.load(self.root)
        self.assertEqual(text.count("长"), progress.LIMIT + 1)  # 提示语「进度太长」里有一个
        self.assertIn("请自己读", text)

    def test_bad_input_never_breaks_the_conversation(self):
        self.assertIsNone(self.run_hook("session", "not json"))
        self.assertEqual(self.run_hook("antigravity", "{}"), {})
        self.assertEqual(self.run_hook("antigravity", {"conversationId": ""}), {})
        self.file.write_bytes(b"\xff\xfe\xff")
        self.run_hook("session", {"source": "compact"})
        self.file.unlink()
        os.mkfifo(self.file)  # 管道没人写，直接读会一直卡住
        self.assertIsNone(self.run_hook("session", {"source": "compact"}))

    def test_antigravity_does_not_repeat_within_a_turn(self):
        text = self.agy(0)["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("按钮用什么颜色", text)
        self.assertEqual(self.agy(1), {})
        self.assertEqual(self.agy(2), {})

    def test_antigravity_repeats_when_progress_changes(self):
        self.agy(0)
        self.file.write_text("- 在等用户：无", encoding="utf-8")
        self.assertIn("injectSteps", self.agy(1))

    def test_antigravity_does_not_repeat_every_turn(self):
        self.agy(0)
        self.assertEqual(self.agy(0), {})

    def test_antigravity_conversations_are_separate(self):
        self.agy(0)
        self.assertIn("injectSteps", self.agy(3, "c2"))

    def after(self, log, num=0):
        return self.run_hook("antigravity", {"conversationId": "c1", "invocationNum": num, "transcriptPath": str(log),
                                             "hookEventName": "PostInvocation", "lastUserInput": "商品17多少钱"})

    def before(self, log):
        return self.run_hook("antigravity", {"conversationId": "c1", "invocationNum": 0, "transcriptPath": str(log),
                                             "hookEventName": "PreInvocation"})

    def test_antigravity_reminds_once_after_compaction(self):
        log = self.root / "transcript.jsonl"
        log.write_text('{"type": "USER_INPUT"}\n', encoding="utf-8")
        self.assertNotIn("terminationBehavior", self.before(log))
        self.assertEqual(self.after(log), {})
        log.write_text('{"type": "CHECKPOINT"}\n{"type": "CHECKPOI', encoding="utf-8")
        out = self.after(log)
        text = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("商品17多少钱", text)
        self.assertIn("按钮用什么颜色", text)
        self.assertEqual(out["terminationBehavior"], "force_continue")
        for _ in range(3):  # 不能没完没了地让它接着答
            self.assertEqual(self.before(log), {})
            self.assertEqual(self.after(log), {})

    def test_antigravity_unreadable_log_does_not_count_twice(self):
        log = self.root / "transcript.jsonl"
        log.write_text("", encoding="utf-8")
        self.before(log)
        log.write_text('{"type": "CHECKPOINT"}\n', encoding="utf-8")
        self.assertIn("injectSteps", self.after(log))
        self.assertEqual(self.before(self.root / "missing"), {})
        self.assertEqual(self.agy(1), {})
        self.assertEqual(self.after(log), {})

    def test_antigravity_manual_compaction_between_turns(self):
        log = self.root / "transcript.jsonl"
        log.write_text("", encoding="utf-8")
        self.before(log)
        log.write_text('{"type": "CHECKPOINT"}\n', encoding="utf-8")
        out = self.before(log)
        self.assertIn("injectSteps", out)
        self.assertNotIn("terminationBehavior", out)

    def test_antigravity_change_during_a_call_is_not_lost(self):
        log = self.root / "transcript.jsonl"
        log.write_text("", encoding="utf-8")
        self.before(log)
        self.file.write_text("- 在等用户：无", encoding="utf-8")
        self.assertEqual(self.after(log), {})
        self.assertIn("injectSteps", self.before(log))

    def test_antigravity_user_text_is_not_a_compaction(self):
        log = self.root / "transcript.jsonl"
        log.write_text("", encoding="utf-8")
        self.run_hook("antigravity", {"conversationId": "c1", "invocationNum": 0, "transcriptPath": str(log)})
        log.write_text(json.dumps({"type": "USER_INPUT", "content": 'type "CHECKPOINT"'}) + "\n"
                       + '{"type": "USER_INPUT", "content": "CHECKPOINT", "x": "\\"CHECKPOINT\\""}\n', encoding="utf-8")
        self.assertEqual(self.after(log), {})

    def commands(self, name):
        data = json.loads((REPO / "templates" / "hooks" / name).read_text())
        if name == "antigravity.json":
            return [h["command"] for event in data["progress"].values() for h in event]
        return [h["command"] for group in data["hooks"]["SessionStart"] for h in group["hooks"]]

    def shell(self, command, cwd, **env):
        done = subprocess.run(["sh", "-c", command], cwd=cwd, input='{"conversationId": "c1"}', text=True,
                              capture_output=True, timeout=10, env={**os.environ, **env})
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        return done.stdout

    def test_hook_templates_really_run(self):
        shutil.copytree(REPO / "scripts", self.root / "scripts")
        sub = self.root / "src" / "deep"
        sub.mkdir(parents=True)
        (self.root / ".agents").mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        for cwd in (self.root, sub):
            for command in self.commands("codex.json"):
                self.assertIn("按钮用什么颜色", self.shell(command, cwd))
            for command in self.commands("claude-code.json"):
                self.assertIn("按钮用什么颜色", self.shell(command, cwd, CLAUDE_PROJECT_DIR=str(self.root)))
        self.assertIn("按钮用什么颜色", self.shell(self.commands("antigravity.json")[0], self.root / ".agents"))

    def test_hook_templates_stay_quiet_when_not_installed(self):
        empty = self.root / "empty"
        empty.mkdir()
        for command in self.commands("codex.json"):
            self.assertEqual(self.shell(command, empty, GIT_CEILING_DIRECTORIES=str(self.root)), "")
        for command in self.commands("claude-code.json"):
            self.assertEqual(self.shell(command, empty, CLAUDE_PROJECT_DIR=""), "")
        for command in self.commands("antigravity.json"):
            self.assertEqual(self.shell(command, empty).strip(), "{}")


if __name__ == "__main__":
    unittest.main()
