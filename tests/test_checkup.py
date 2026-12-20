from pathlib import Path
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parent.parent
PRIVATE = "someone@private.example"
BASICS = "bash sh cat grep sleep mktemp rm".split()
# Every program the checkup may run, and what it does on a computer that has everything.
GOOD = {
    "uname": "echo Linux",
    "git": f'case "$1" in --version) echo "git version 2.39.5 (Apple Git-154)";; *) echo {PRIVATE};; esac',
    "python3": f'exec "{sys.executable}" "$@"',
    "gh": f"echo {PRIVATE}",
    "claude": f'[ "$*" = "auth status" ] && echo {PRIVATE}',
    "codex": f'[ "$*" = "login status" ] && echo {PRIVATE}',
    "agy": f'[ "$*" = models ] && echo {PRIVATE}',
    "grok": f'[ "$*" = whoami ] && echo {PRIVATE}',
    "qwen": "exit 1",
}
TOOLS = ("claude", "codex", "antigravity", "grok", "qwen")


class CheckupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home, self.bin = Path(tmp.name, "my home"), Path(tmp.name, "bin")
        self.home.mkdir()
        self.bin.mkdir()
        # The real folders may hold a real Python or tool.
        self.script = Path(tmp.name, "checkup.sh")
        self.script.write_text((ROOT / "scripts/checkup.sh").read_text(encoding="utf-8").replace(
            " /opt/homebrew/bin /usr/local/bin)", ")"), encoding="utf-8")
        for name in BASICS:
            (self.bin / name).symlink_to(shutil.which(name))
        for name, body in GOOD.items():
            self.fake(name, body)

    def fake(self, name, body, folder=None):
        folder = folder or self.bin
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(f"#!/bin/sh\n{body}\n")
        (folder / name).chmod(0o755)

    def check(self, *tools, code=1, path=None, **extra):
        done = subprocess.run(["bash", self.script, *tools], capture_output=True, text=True, timeout=60,
                              env={"PATH": path or str(self.bin), "HOME": str(self.home), "LANG": "C.UTF-8", **extra})
        self.assertEqual(done.returncode, code, done)
        self.assertNotIn(PRIVATE, done.stdout + done.stderr)
        if code != 2:
            self.assertEqual(done.stderr, "")
        rows = [line.strip("| ").split(" | ") for line in done.stdout.splitlines() if line.startswith("| ")][1:]
        return {"": done.stdout.splitlines()[-1:], **{name.split("（")[0]: state for name, state in rows}}

    def test_everything_is_there(self):
        rows = self.check(*TOOLS, code=0)
        self.assertEqual(rows.pop(""), ["都齐了"])
        self.assertTrue(rows.pop("Qwen Code").startswith("？"))
        self.assertEqual(set(rows.values()), {"✓ 有了"})
        self.assertEqual(len(rows), 9)

    def test_only_the_named_tools_are_checked(self):
        rows = self.check("codex", code=0)
        self.assertIn("Codex", rows)
        self.assertNotIn("Claude Code", rows)

    def test_nothing_is_there(self):
        for name in GOOD:
            if name != "uname":
                (self.bin / name).unlink()
        rows = self.check(*TOOLS)
        self.assertEqual(rows.pop(""), ["还差 10 样"])
        self.assertEqual(rows.pop("git 的署名"), "✗ 先装好 git")
        self.assertEqual(rows.pop("GitHub 登录"), "✗ 先装好 gh")
        self.assertEqual(set(rows.values()), {"✗ 没装"})

    def test_old_versions(self):
        self.fake("git", "echo git version 2.25.1")
        self.fake("python3", "echo 3.9")
        rows = self.check()
        self.assertEqual(rows["git"], "✗ 太旧，你的是 2.25")
        self.assertEqual(rows["Python"], "✗ 太旧，你的是 3.9")

    def test_a_newer_python_beside_the_old_one(self):
        self.fake("python3", "echo 3.9")
        self.fake("python3.13", "echo 3.13", self.home / ".local/bin")
        self.assertEqual(self.check(code=0)["Python"], "✓ 有了")
        (self.home / ".local/bin/python3.13").unlink()
        self.fake("python3.13", "exit 127")  # a pyenv shim for a version that is not installed
        self.assertEqual(self.check()["Python"], "✗ 太旧，你的是 3.9")

    def test_not_logged_in(self):
        for name in ("gh", "claude", "codex", "agy"):
            self.fake(name, "exit 1")
        self.fake("grok", "echo Not logged in")
        rows = self.check(*TOOLS)
        for name in ("GitHub 登录", "Claude Code", "Codex", "Antigravity CLI", "Grok CLI"):
            self.assertEqual(rows[name], "✗ 没登录", name)
        self.assertEqual(rows["gh"], "✓ 有了")

    def test_a_key_in_the_environment_is_not_a_login(self):
        self.fake("claude", '[ -n "$ANTHROPIC_API_KEY" ]')
        self.assertEqual(self.check("claude", ANTHROPIC_API_KEY="made-up")["Claude Code"], "✗ 没登录")

    def test_no_network(self):
        self.fake("gh", "echo error connecting to api.github.com; exit 1")
        self.assertEqual(self.check()["GitHub 登录"], "✗ 连不上，看看网络")

    def test_a_stuck_tool_is_ended(self):
        mark = self.home / "still-running"
        self.fake("codex", f'(sleep 3; : > "{mark}") & sleep 30')
        start = time.monotonic()
        self.assertIn("等太久", self.check("codex", CHECKUP_WAIT="1")["Codex"])
        self.assertLess(time.monotonic() - start, 10)
        time.sleep(max(0, 5 - (time.monotonic() - start)))
        self.assertFalse(mark.exists())

    def test_broken_programs(self):
        self.fake("git", "echo agree to the Xcode 16.2 license first; exit 69")
        self.fake("python3", "exit 1")
        rows = self.check()
        self.assertEqual(rows["git"], "✗ 装了，但跑不起来")
        self.assertEqual(rows["Python"], "✗ 太旧，你的是 未知版本")

    def test_no_signature(self):
        self.fake("git", 'case "$*" in --version) echo git version 2.40.0;; *name) echo me;; *) exit 1;; esac')
        self.assertEqual(self.check()["git 的署名"], "✗ 还没设")

    def test_installed_where_this_window_cannot_see(self):
        (self.bin / "agy").unlink()
        self.fake("agy", "", self.home / ".local/bin")
        self.assertIn("关掉窗口重开", self.check("antigravity")["Antigravity CLI"])

    @unittest.skipUnless(os.access("/usr/bin/git", os.X_OK), "needs /usr/bin/git")
    def test_placeholder_on_a_mac_is_not_run(self):
        (self.bin / "git").unlink()
        self.fake("uname", "echo Darwin")
        path = f"{self.bin}:/usr/bin"
        self.fake("xcode-select", "exit 1")
        self.assertEqual(self.check(path=path)["git"], "✗ 没装")
        self.fake("xcode-select", "exit 0")
        self.assertEqual(self.check(path=path)["git"], "✓ 有了")

    def test_wrong_use(self):
        self.check("cluade", code=2)
        self.fake("uname", "echo MINGW64_NT")
        self.check(code=2)


if __name__ == "__main__":
    unittest.main()
