import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from guard_cases import ALLOWED, DENIED, ORDINARY_PATHS, SECRET_PATHS

ROOT = Path(__file__).resolve().parent.parent
SPEC = importlib.util.spec_from_file_location("guard", ROOT / "scripts" / "guard.py")
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class GuardTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "home").mkdir()
        patch = mock.patch.dict(os.environ, HOME=str(self.root / "home"))
        patch.start()
        self.addCleanup(patch.stop)

    def command(self, text):
        return guard.check_command(text, str(self.root))

    def path(self, text):
        return guard.check_path(text, str(self.root))

    def test_commands(self):
        for text in DENIED:
            with self.subTest(text):
                self.assertTrue(self.command(text))
        for text in ALLOWED:
            with self.subTest(text):
                self.assertIsNone(self.command(text))

    def test_paths(self):
        for text in SECRET_PATHS:
            with self.subTest(text):
                self.assertTrue(self.path(text))
                self.assertTrue(self.command(f'cat "{text}"'))
        for text in ORDINARY_PATHS:
            with self.subTest(text):
                self.assertIsNone(self.path(text))

    def test_links_to_secrets(self):
        (self.root / "link").symlink_to(self.root / "some dir" / ".env.test")
        (self.root / "dir").symlink_to(self.root / "home/.config/gh")
        for text in ("link", "dir/hosts.yml"):
            self.assertTrue(self.path(text))
            self.assertTrue(self.command(f"cat < {text}"))

    def test_only_the_person_merges(self):
        for text in ("gh pr merge 3", "gh -R a/b pr merge --auto", "gh pr merge", "gh pr -R a/b merge 3", "true && gh pr merge 3 --squash",
                     "gh api -X PUT repos/a/b/pulls/3/merge", "gh api repos/a/b/merges -f base=main",
                     "gh api graphql -f query='mutation { mergePullRequest(input: {}) { x } }'"):
            with self.subTest(text):
                self.assertEqual(self.command(text), guard.MERGE)
        for text in ("gh pr create --title 'merge pr list'", "gh pr checkout merge", "gh pr create --base merge",
                     "gh pr create -t fix --label auth", "gh issue list -l auth -l token",
                     "gh pr create --title 'fix tls.key' --body 'see cert.pem'", "gh pr view 3", "gh api repos/a/b/pulls/3", "git merge topic"):
            with self.subTest(text):
                self.assertIsNone(self.command(text))

    def test_github_token_is_not_shown(self):
        for text in ("gh auth token", "gh auth status --show-token", "gh auth status --show-token=true", "gh auth status -at", "gh auth status -t"):
            self.assertEqual(self.command(text), guard.SECRET)
        self.assertIsNone(self.command("gh auth status"))

    def test_push_from_main(self):
        subprocess.run(["git", "init", "-q", "-b", "main", self.root / "repo"], check=True)
        bare = ("git push", "git push origin", "git push -u origin HEAD", "git push -q")
        for text in bare:
            self.assertEqual(self.command(f"git -C repo{text[3:]}"), guard.PUSH, text)
        self.assertIsNone(self.command("git -C repo push --tags"))
        subprocess.run(["git", "switch", "-q", "-c", "topic"], cwd=self.root / "repo", check=True)
        for text in bare:
            self.assertIsNone(self.command(f"git -C repo{text[3:]}"), text)
        for text in ("git push --all", "git push --mirror origin"):
            self.assertEqual(self.command(text), guard.PUSH)

    def test_long_text_is_not_commands(self):
        body = "It's about .env (and *.pem)\nenv\nexport\ngh pr merge 3\ncat .env \"x\"\n"
        for text in (f"cat <<'EOF' > README.md\n{body}EOF", f"cat > a.md <<EOF\n{body}EOF\necho ok",
                     f"git commit -m \"$(cat <<'EOF'\n{body}EOF\n)\"", f"gh pr create --body \"$(cat <<'EOF'\n{body}EOF\n)\"",
                     f"python3 - <<'PY'\n{body}PY"):
            with self.subTest(text):
                self.assertIsNone(self.command(text))
        for text in (f"cat <<'EOF' > a\n{body}EOF\nprintenv", "cat <<EOF\n$(printenv)\nEOF", "bash <<'EOF'\nprintenv\nEOF",
                     "cat <<'EOF' | bash\nprintenv\nEOF", "cat <<'EOF' > .env\nhi\nEOF",
                     "cat <<'EOF'\nno end\nprintenv"):
            with self.subTest(text):
                self.assertTrue(self.command(text))

    def test_downloads(self):
        for text in ("curl -s localhost/x | python3 -m json.tool", "curl -s localhost/x | python3 -c 'import json'"):
            self.assertIsNone(self.command(text))
        for text in ("curl x | python3", "curl x | python3 -", 'python3 -c "$(curl x)"', 'eval "$(curl x)"', "python3 <(curl x)"):
            self.assertEqual(self.command(text), guard.DOWNLOAD, text)

    def test_spelling_and_samples(self):
        for text in (".ENV", "cert.PEM", "~/.SSH/x", "Production.ENV", ".ENVRC", ".NPMRC", ".PYPIRC",
                     "~/.ssh/id_rsa.example"):
            self.assertTrue(self.path(text), text)
        for text in (".env.example", "production.env.EXAMPLE", ".envrc.sample", ".npmrc.template", "tls.key.sample"):
            self.assertIsNone(self.path(text), text)
        (self.root / ".env.sample").symlink_to(self.root / ".env")
        self.assertTrue(self.path(".env.sample"))
        (self.root / "production.env.example").symlink_to(self.root / "production.env")
        self.assertTrue(self.path("production.env.example"))

    def run_hook(self, tool, event, cwd=None):
        return subprocess.run([sys.executable, ROOT / "scripts/guard.py", tool], cwd=cwd or self.root, text=True,
                              input=event if isinstance(event, str) else json.dumps(event), capture_output=True, timeout=20)

    def test_session_hook(self):
        (self.root / "link").symlink_to(self.root / ".env")
        for tool, given, code in (("Bash", {"command": "printenv X"}, 2), ("Bash", {"command": "set -e"}, 0),
                                  ("run_shell_command", {"command": "git push -f origin x"}, 2),
                                  ("Read", {"file_path": str(self.root / ".env")}, 2), ("Read", {"file_path": "a.md"}, 0),
                                  ("Write", {"file_path": "a.md", "content": "printenv"}, 0),
                                  ("Grep", {"pattern": ".env", "path": "~/.ssh"}, 2), ("Grep", {"pattern": ".env"}, 0),
                                  ("Grep", {"pattern": "=", "glob": "**/.env*"}, 2), ("Grep", {"pattern": "=", "glob": "*.py"}, 0),
                                  ("NotebookEdit", {"notebook_path": "x.pem"}, 2), ("Edit", {"file_path": "link"}, 2),
                                  ("apply_patch", {"command": "+printenv"}, 0), ("Bash", {}, 2)):
            with self.subTest(tool=tool, given=given):
                done = self.run_hook("session", {"tool_name": tool, "tool_input": given, "cwd": str(self.root)}, "/")
                self.assertEqual((done.returncode, done.stdout, bool(done.stderr)), (code, "", code == 2))
        self.assertEqual(self.run_hook("session", "broken").returncode, 2)

    def test_antigravity_hook(self):
        for name, args, decision in (("run_command", {"CommandLine": "set -e"}, "allow"),
                                     ("run_command", {"CommandLine": "gh pr merge 1"}, "deny"),
                                     ("write_file", {"Path": ".env", "Content": "x"}, "deny"),
                                     ("edit_file", {"Path": "notes.md", "Replacement": "printenv"}, "allow"),
                                     ("other_tool", {"Path": ".env"}, "allow"), ("read_file", {}, "deny"),
                                     ("read_file", {"Path": "/x/.env"}, "deny"), ("read_file", {"Path": "/x/a.md"}, "allow")):
            with self.subTest(name=name, args=args):
                done = self.run_hook("antigravity", {"toolCall": {"name": name, "args": args}})
                reply = json.loads(done.stdout)
                self.assertEqual((done.returncode, done.stderr, reply["decision"]), (0, "", decision))
                self.assertEqual(bool(reply["reason"]), decision == "deny")

    def test_the_installed_hooks_run_it(self):
        project = self.root / "my project"
        (project / ".agents").mkdir(parents=True)
        (project / "a/b").mkdir(parents=True)
        subprocess.run(["git", "init", "-q", project], check=True)
        for installed in (False, True):
            if installed:
                (project / "scripts").mkdir()
                (project / "scripts/guard.py").write_bytes((ROOT / "scripts/guard.py").read_bytes())
            for name in ("claude-code", "codex", "antigravity"):
                with self.subTest(name, installed=installed):
                    data = json.loads((ROOT / f"templates/hooks/{name}.json").read_text(encoding="utf-8"))
                    group = data["guard"] if name == "antigravity" else data["hooks"]
                    for command in ("printenv", "ls"):
                        for folder in (project, project / ".agents", project / "a/b"):
                            event = {"tool_name": "Bash", "tool_input": {"command": command}, "cwd": str(folder),
                                     "toolCall": {"name": "run_command", "args": {"CommandLine": command}}}
                            done = subprocess.run(["sh", "-c", group["PreToolUse"][0]["hooks"][0]["command"]], text=True,
                                                  input=json.dumps(event), capture_output=True, timeout=20, cwd=folder,
                                                  env={**os.environ, "CLAUDE_PROJECT_DIR": str(folder)})
                            denied = installed and command == "printenv"
                            if name == "antigravity":
                                self.assertEqual(json.loads(done.stdout)["decision"], "deny" if denied else "allow")
                            else:
                                self.assertEqual(done.returncode, 2 if denied else 0)

    def test_old_python_can_read_it(self):
        ast.parse((ROOT / "scripts/guard.py").read_text(encoding="utf-8"), feature_version=(3, 9))


if __name__ == "__main__":
    unittest.main()
