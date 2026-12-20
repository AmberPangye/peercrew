import json
import os
from pathlib import Path
import subprocess
import tempfile
import tomllib
import unittest
from unittest import mock

import test_dispatch  # noqa: F401 - puts scripts/ onto sys.path
from crew import engines
from crew.private import private_paths


class PrivatePathsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.repo = self.base / "project"
        self.repo.mkdir()
        for patcher in (mock.patch.dict(os.environ, HOME=str(self.home)),
                        mock.patch.object(Path, "home", return_value=self.home)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def put(self, path, text="fixture-secret"):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def git(self, cwd, *args):
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-c", "user.name=Tester", "-c", "user.email=test@example.invalid", *args],
                       cwd=cwd, env=env, check=True, capture_output=True)

    def test_folder_above_is_a_link(self):
        self.put(self.base / "dotfiles/config/gh/hosts.yml")
        (self.home / ".config").symlink_to(self.base / "dotfiles/config")
        self.assertLessEqual({self.home / ".config/gh", self.base / "dotfiles/config/gh"}, set(private_paths(self.repo)))

    def test_finds_project_home_and_symlink_secrets(self):
        expected = [
            self.put(self.repo / ".env"),
            self.put(self.repo / "a/b/c/.env.local"),
            self.put(self.repo / "certs/tls.key"),
            self.put(self.repo / "deep/server.pem"),
            self.home / ".ssh",
            self.home / ".gnupg",
            self.home / ".config/gh",
            self.put(self.home / ".netrc"),
            self.put(self.home / ".codex/auth.json"),
            self.put(self.home / ".bash_history"),
            self.put(self.home / ".env"),
        ]
        self.put(self.home / ".ssh/id_ed25519")
        self.put(self.home / ".gnupg/secring.gpg")
        self.put(self.home / ".config/gh/hosts.yml")
        expected.append(self.put(self.home / ".grok/auth.json.old"))

        outside = self.base / "outside"
        plain_target = self.put(outside / "actual.txt", "target")
        secret_target = self.put(outside / "secret.key", "target")
        named_link = self.repo / "linked.pem"
        named_link.symlink_to(plain_target)
        alias_link = self.repo / "alias"
        alias_link.symlink_to(secret_target)
        expected += [named_link, plain_target, alias_link, secret_target]

        dangling = self.repo / "dangling.key"
        dangling.symlink_to(outside / "missing.key")

        dir_outside = self.base / "linked_dir"
        outside_nested = self.put(dir_outside / ".env")
        (self.repo / "ext").symlink_to(dir_outside)
        expected += [self.repo / "ext/.env", outside_nested]

        excluded = [
            dangling,
            outside / "missing.key",
            self.put(self.home / "sub/.env"),
            self.put(self.repo / "node_modules/pkg/.env"),
            self.put(self.repo / ".venv/.env"),
            self.put(self.repo / "venv/.env"),
            self.put(self.repo / "__pycache__/cached.key"),
            self.put(self.repo / ".env.example"),
            self.put(self.repo / ".env.sample"),
            self.put(self.repo / ".env.template"),
            self.put(self.repo / "README.md", "docs"),
            self.put(self.repo / "src/app.py", "print(1)"),
            self.home / ".aws",
            self.home / ".git-credentials",
            self.home / ".grok/auth.json",
        ]

        found = private_paths(self.repo)
        self.assertEqual(found, sorted(set(found)))
        self.assertTrue(all(isinstance(p, Path) and p.is_absolute() for p in found))
        for path in expected:
            self.assertIn(path, found)
        for path in excluded:
            self.assertNotIn(path, found)

    def test_linked_worktree_includes_main_worktree(self):
        self.git(self.repo, "init", "-qb", "main")
        self.put(self.repo / "README.md", "start")
        self.git(self.repo, "add", "README.md")
        self.git(self.repo, "commit", "-qm", "base")
        wt = self.base / "wt"
        self.git(self.repo, "worktree", "add", "-qb", "topic", str(wt))

        main_env = self.put(self.repo / ".env")
        main_key = self.put(self.repo / "nested/main.key")
        wt_env = self.put(wt / "sub/.env.local")
        skipped = self.put(self.repo / "node_modules/x/.env")

        found = private_paths(wt)
        for path in (main_env, main_key, wt_env):
            self.assertIn(path, found)
        self.assertNotIn(skipped, found)

        # A bare repository's common dir is not named .git, so its parent is not walked.
        bare = self.base / "bare.git"
        self.git(self.base, "clone", "--bare", "-q", str(self.repo), str(bare))
        bwt = self.base / "bare-wt"
        self.git(bare, "worktree", "add", "-qb", "bwt", str(bwt))
        parent_env = self.put(self.base / ".env")
        bwt_env = self.put(bwt / ".env")
        found_bare = private_paths(bwt)
        self.assertIn(bwt_env, found_bare)
        self.assertNotIn(parent_env, found_bare)

    def test_unreadable_directory_is_skipped(self):
        visible = self.put(self.repo / ".env")
        locked = self.repo / "locked"
        hidden = self.put(locked / ".env")
        locked.chmod(0o000)
        self.addCleanup(locked.chmod, 0o700)

        found = private_paths(self.repo)
        self.assertIn(visible, found)
        if os.geteuid() != 0:
            self.assertNotIn(hidden, found)

    def test_directory_symlinks_dedup_and_boundaries(self):
        a = self.repo / "a"
        a.mkdir()
        (a / "loop").symlink_to(a)
        d1, d2 = self.base / "d1", self.base / "d2"
        d1.mkdir()
        d2.mkdir()
        cycle_secret = self.put(d1 / "production.env")
        (d1 / "to_d2").symlink_to(d2)
        (d2 / "to_d1").symlink_to(d1)
        (self.repo / "ext_cycle").symlink_to(d1)

        parent_secret = self.put(self.base / ".env")
        home_nested = self.put(self.home / "sub/.env")
        (self.repo / "up").symlink_to(self.base)
        (self.repo / "to_home").symlink_to(self.home)
        (self.repo / "to_root").symlink_to(Path("/"))

        found = private_paths(self.repo)
        self.assertIn(cycle_secret, found)
        self.assertIn(self.repo / "ext_cycle/production.env", found)
        self.assertNotIn(parent_secret, found)
        self.assertNotIn(home_nested, found)


class PrivateCommandTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.home = self.base / "home"
        self.home.mkdir()
        self.root = self.base / "proj"
        self.root.mkdir()
        self.prompt = self.base / "prompt"
        self.prompt.write_text("task", encoding="utf-8")
        self.output = self.base / "out"
        self.secret_file = self.root / "sub/.env"
        self.secret_file.parent.mkdir(parents=True)
        self.secret_file.write_text("TOKEN=fake", encoding="utf-8")
        self.secret_dir = self.home / ".ssh"
        self.secret_dir.mkdir()
        for patcher in (mock.patch.dict(os.environ, HOME=str(self.home)),
                        mock.patch.object(Path, "home", return_value=self.home)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def cmd(self, engine, mode, private=()):
        return engines.command(engines.Candidate(engine, "model", "medium"), mode,
                               self.root, self.prompt, self.output, ["git status"], private)

    def codex_config(self, argv):
        return tomllib.loads("\n".join(argv[i + 1] for i, a in enumerate(argv) if a == "-c"))

    def test_builtin_engines_write_and_read(self):
        private = [self.secret_file, self.secret_dir]
        for mode in ("write", "read"):
            with self.subTest(mode=mode):
                claude = self.cmd("claude", mode, private)
                self.assertIn("--settings", claude)
                deny = json.loads(claude[claude.index("--settings") + 1])["permissions"]["deny"]
                self.assertEqual(deny, [
                    f"Read(/{self.secret_file})", f"Edit(/{self.secret_file})",
                    f"Read(/{self.secret_dir}/**)", f"Edit(/{self.secret_dir}/**)",
                ])
                self.assertTrue(all(rule.startswith(("Read(//", "Edit(//")) for rule in deny))
                self.assertNotIn("--settings", self.cmd("claude", mode))

                grok = self.cmd("grok", mode, private)
                grok_denies = [grok[i + 1] for i, a in enumerate(grok) if a == "--deny"]
                self.assertEqual(grok_denies, [
                    "MCPTool", "mcp__*",
                    f"Read({self.secret_file})", f"Grep({self.secret_file})", f"Edit({self.secret_file})",
                    f"Read({self.secret_dir}/**)", f"Grep({self.secret_dir}/**)", f"Edit({self.secret_dir}/**)",
                ])

                codex = self.cmd("codex", mode, private)
                self.assertNotIn("--sandbox", codex)
                parsed = self.codex_config(codex)
                self.assertEqual(parsed["default_permissions"], "crew")
                self.assertEqual(parsed["permissions"]["crew"]["extends"],
                                 ":read-only" if mode == "read" else ":workspace")
                self.assertEqual(parsed["permissions"]["crew"]["filesystem"],
                                 {str(self.secret_file): "deny", str(self.secret_dir): "deny"})
                self.assertIn("--sandbox", self.cmd("codex", mode))

                agy = self.cmd("antigravity", mode, private)
                agy_deny = json.loads(agy[agy.index("--settings") + 1])["permissions"]["deny"]
                for path in private:
                    self.assertIn(f"read_file({path})", agy_deny)
                    self.assertEqual(f"write_file({path})" in agy_deny, mode == "write")
                    self.assertEqual(f"edit_file({path})" in agy_deny, mode == "write")

        for removed in (".env", ".env.*", "**/.env", "**/.env.*", "*.pem", "*.key"):
            self.assertNotIn(removed, engines.AGY_DENY_READ)

    def test_search_has_no_private_rules(self):
        private = [self.secret_file, self.secret_dir]
        for engine in ("claude", "grok", "codex", "antigravity"):
            with self.subTest(engine=engine):
                argv = self.cmd(engine, "search", private)
                joined = " ".join(argv)
                self.assertNotIn(str(self.secret_file), joined)
                self.assertNotIn(str(self.secret_dir), joined)
        self.assertNotIn("--settings", self.cmd("claude", "search", private))
        grok = self.cmd("grok", "search", private)
        self.assertEqual([grok[i + 1] for i, a in enumerate(grok) if a == "--deny"], ["MCPTool", "mcp__*"])
        self.assertEqual(self.codex_config(self.cmd("codex", "search", private))["default_permissions"], "web")

    def test_special_filenames(self):
        sub = self.root / "sub"
        grok_only = sub / "a(1),b'c\"d.pem"
        grok_only.write_text("fake", encoding="utf-8")

        for mode in ("write", "read"):
            with self.subTest(mode=mode):
                claude = self.cmd("claude", mode, [grok_only])
                deny = json.loads(claude[claude.index("--settings") + 1])["permissions"]["deny"]
                self.assertEqual(deny, [f"Read(/{grok_only})", f"Edit(/{grok_only})"])

                agy = self.cmd("antigravity", mode, [grok_only])
                agy_deny = json.loads(agy[agy.index("--settings") + 1])["permissions"]["deny"]
                self.assertIn(f"read_file({grok_only})", agy_deny)
                self.assertNotIn(f"read_file({sub})", agy_deny)
                self.assertEqual(f"write_file({grok_only})" in agy_deny, mode == "write")
                self.assertEqual(f"edit_file({grok_only})" in agy_deny, mode == "write")

                codex = self.cmd("codex", mode, [grok_only])
                self.assertEqual(self.codex_config(codex)["permissions"]["crew"]["filesystem"],
                                 {str(grok_only): "deny"})

                with self.assertRaisesRegex(
                        engines.PrivatePathError,
                        "grok 认不了这个密钥文件的路径，没法保证它读不到，跳过："):
                    self.cmd("grok", mode, [grok_only])

        for ch in ("*", "?", "[", "]", "{", "}", "\\", "\n", "\r"):
            bad = sub / f"bad{ch}key.pem"
            for mode in ("write", "read"):
                for engine in ("claude", "grok", "antigravity", "codex"):
                    with self.subTest(engine=engine, mode=mode, ch=repr(ch)):
                        with self.assertRaisesRegex(
                                engines.PrivatePathError,
                                f"{engine} 认不了这个密钥文件的路径，没法保证它读不到，跳过："):
                            self.cmd(engine, mode, [bad])

        for ch in ("(", ")", ",", "'", '"'):
            path = sub / f"ok{ch}key.pem"
            with self.subTest(ch=repr(ch)):
                with self.assertRaises(engines.PrivatePathError):
                    self.cmd("grok", "write", [path])
                for engine in ("claude", "antigravity", "codex"):
                    self.cmd(engine, "write", [path])

    def test_private_path_limit_and_run_engine_skip(self):
        exact = [self.root / f"k{i}.key" for i in range(engines.PRIVATE_LIMIT)]
        too_many = [*exact, self.root / "extra.key"]
        for engine in ("claude", "grok", "antigravity", "codex"):
            with self.subTest(engine=engine):
                self.cmd(engine, "write", exact)
                with self.assertRaisesRegex(engines.PrivatePathError, "密钥文件太多"):
                    self.cmd(engine, "write", too_many)

        long = [self.root / ("d" * 200) / f"k{i}.key" for i in range(engines.PRIVATE_BYTES // 200)]
        self.assertLess(len(long), engines.PRIVATE_LIMIT)
        for engine in ("claude", "grok", "antigravity", "codex"):
            self.assertLess(max(len(arg.encode()) for arg in self.cmd(engine, "write", long[:100])), 128 * 1024)
            with self.assertRaisesRegex(engines.PrivatePathError, "密钥文件太多"):
                self.cmd(engine, "write", long)

        scratch = self.base / "scratch"
        scratch.mkdir()
        odd = self.root / "sub/a(1).key"
        odd.write_text("fake", encoding="utf-8")
        with mock.patch.object(engines, "executable") as exe, mock.patch.object(engines, "capture") as cap:
            res = engines.run_engine(engines.Candidate("grok", "grok-4", ""), "write", self.root, scratch,
                                     "prompt", ["git status"], 10, self.root, lambda: None)
            self.assertEqual(res.kind, "skipped")
            self.assertIn(f"grok 认不了这个密钥文件的路径，没法保证它读不到，跳过：{odd}", res.diagnostic)
            exe.assert_not_called()
            cap.assert_not_called()

        with mock.patch.object(engines, "private_paths", return_value=too_many), \
                mock.patch.object(engines, "executable") as exe, mock.patch.object(engines, "capture") as cap:
            res = engines.run_engine(engines.Candidate("claude", "claude-sonnet", ""), "write", self.root, scratch,
                                     "prompt", ["git status"], 10, self.root, lambda: None)
            self.assertEqual(res.kind, "skipped")
            self.assertIn("密钥文件太多", res.diagnostic)
            exe.assert_not_called()
            cap.assert_not_called()

    def test_non_builtin_engine_unchanged(self):
        self.assertEqual(self.cmd("custom", "write", [self.secret_file]), ["custom"])

    def test_run_engine_passes_private_except_search(self):
        scratch = self.base / "scratch"
        scratch.mkdir()
        person = engines.Candidate("claude", "model", "medium")
        for mode, has_settings in (("write", True), ("read", True), ("search", False)):
            with self.subTest(mode=mode):
                seen = {}

                def fake_capture(argv, *_args, **_kwargs):
                    seen["argv"] = argv
                    return 0, b'{"result":"ok","is_error":false}', b""

                with mock.patch.object(engines, "executable", return_value="/bin/claude"), \
                        mock.patch.object(engines, "capture", side_effect=fake_capture):
                    result = engines.run_engine(person, mode, self.root, scratch, "prompt",
                                                ["git status"], 10, self.root, lambda: None)
                self.assertEqual(result.kind, "ok")
                self.assertEqual("--settings" in seen["argv"], has_settings)
                if has_settings:
                    deny = json.loads(seen["argv"][seen["argv"].index("--settings") + 1])["permissions"]["deny"]
                    self.assertIn(f"Read(/{self.secret_file})", deny)
                    self.assertIn(f"Read(/{self.secret_dir}/**)", deny)


if __name__ == "__main__":
    unittest.main()
