import ast
from datetime import date
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

from test_dispatch import ROOT
from crew import install, make_roster, tables

TODAY = date(2026, 12, 7)


class InstallTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = Path(tmp.name).resolve()
        self.kit, self.project, self.bin = top / "kit", top / "项 目", top / "bin"
        shutil.copytree(ROOT, self.kit, ignore=shutil.ignore_patterns(".git", "__pycache__"))
        self.subscriptions("Claude 包月", "ChatGPT 包月")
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
        self.git("init", "-q", "-b", "main", self.project, cwd=top)
        self.git("commit", "-q", "--allow-empty", "-m", "start")
        self.git("switch", "-q", "-c", "crew-setup")

    def subscriptions(self, *names):
        rows = [f"| {name} | | |" for name in names]
        table = "\n".join(["| 我有什么 | 每月多少钱 | 每日上限 |", "|---|---|---|", *rows, ""])
        (self.kit / make_roster.SUBSCRIPTIONS).write_text(table, encoding="utf-8")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.project, check=True, capture_output=True, text=True).stdout

    def put(self, path, text):
        file = self.project / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def read(self, path):
        return (self.project / path).read_text(encoding="utf-8")

    def files(self):
        return {str(p.relative_to(self.project)): (p.read_bytes() if p.is_file() else None, p.lstat().st_mode)
                for p in self.project.rglob("*") if ".git" not in p.relative_to(self.project).parts}

    def install(self):
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(install.run(self.project, TODAY), 0)
        return out.getvalue()

    def refuses(self, words, project=None):
        before = self.files()
        with self.assertRaisesRegex(ValueError, words):
            install.run(project or self.project, TODAY)
        self.assertEqual(self.files(), before)

    def test_new_project_can_send_out_work(self):
        out = self.install()
        self.assertIn("\nAGENTS.md\n", out)
        self.assertNotIn("进度.md", out)
        self.assertTrue((self.project / "进度.md").exists())
        for name in install.PROGRAMS:
            self.assertTrue(os.access(self.project / name, os.X_OK), name)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "crew")
        # What it lists is exactly what there is to commit.
        self.assertEqual(sorted(out.splitlines()[1:]), sorted(self.git("ls-files", "-z").split("\0")[:-1]))
        self.git("branch", "-f", "main")
        for role in ("实现", "审查"):
            done = subprocess.run([sys.executable, "scripts/crew-cli.py", "who", role], cwd=self.project,
                                  capture_output=True, text=True)
            self.assertEqual(done.returncode, 0, done)

    def installed_commit(self):
        self.install()
        self.git("add", "-A")
        self.git("commit", "-qm", "installed")

    def test_upgrade_rejects_unsafe_manifest_and_package_links(self):
        from crew import upgrade
        self.installed_commit()
        data = json.loads(self.read(upgrade.MANIFEST))
        for path in ("../escape", "/tmp/escape", "scripts/crew/../../outside", ".git/config"):
            with self.subTest(path=path):
                bad = dict(data, files={**data["files"], path: "0"*64})
                self.put(upgrade.MANIFEST, json.dumps(bad))
                before = self.files()
                with self.assertRaisesRegex(ValueError, "路径"):
                    upgrade.upgrade(self.project)
                self.assertEqual(self.files(), before)
        self.git("restore", "--", upgrade.MANIFEST)
        (self.kit / "scripts/crew/link.py").symlink_to(self.kit / "README.md")
        with self.assertRaisesRegex(ValueError, "普通文件|链接"):
            upgrade.upgrade(self.project)

    def test_upgrade_refuses_modified_retired_file(self):
        from crew import upgrade
        self.installed_commit()
        name = "scripts/crew/demo.py"
        (self.kit / name).unlink()
        self.put(name, "personalized")
        self.git("add", "-A")
        self.git("commit", "-qm", "custom")
        before = self.files()
        with self.assertRaisesRegex(ValueError, "冲突"):
            upgrade.upgrade(self.project, True)
        self.assertEqual(self.files(), before)

    def test_upgrade_refuses_in_progress_git_and_dirty_tree(self):
        from crew import upgrade
        self.installed_commit()
        (self.kit / "scripts/progress.py").write_text("update")
        for name in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply"):
            marker = self.project / ".git" / name
            marker.touch()
            before = self.files()
            with self.assertRaisesRegex(ValueError, "Git"):
                upgrade.upgrade(self.project, True)
            self.assertEqual(self.files(), before)
            marker.unlink()
        self.put("dirty", "unfinished")
        before = self.files()
        with self.assertRaisesRegex(ValueError, "干净"):
            upgrade.upgrade(self.project, True)
        self.assertEqual(self.files(), before)

    def test_upgrade_interruption_and_manual_recovery(self):
        from crew import upgrade
        self.installed_commit()
        before = self.files()
        name = "scripts/crew/new_module.py"
        (self.kit / name).write_text("new")
        (self.kit / "scripts/progress.py").write_text("updated")
        real = upgrade.write

        def interrupt(path, data):
            if path == self.project / upgrade.MANIFEST:
                raise OSError("interrupted")
            real(path, data)

        with redirect_stdout(io.StringIO()), mock.patch.object(upgrade, "write", interrupt):
            with self.assertRaisesRegex(OSError, "interrupted"):
                upgrade.upgrade(self.project, True)
        self.assertEqual(self.read(name), "new")
        self.put(name, "later edits")
        changed = self.files()
        with self.assertRaisesRegex(ValueError, "冲突"):
            upgrade.upgrade(self.project, True)
        self.assertEqual(self.files(), changed)
        (self.project / name).rename(self.project.parent / "saved")
        self.git("restore", "--", "scripts/progress.py")
        # Git tracks the execute bit but not group write permissions.
        (self.project / "scripts/progress.py").chmod(before["scripts/progress.py"][1] & 0o777)
        self.assertEqual(self.files(), before)
        upgrade.upgrade(self.project, True)
        self.assertEqual(self.read(name), "new")
        self.assertEqual((self.project.parent / "saved").read_text(), "later edits")

    def test_upgrade_preview_apply_conflict_and_rollback(self):
        from crew import upgrade
        self.install()
        self.git("add", "-A")
        self.git("commit", "-qm", "installed")
        path = "scripts/progress.py"
        original = self.read(path)
        (self.kit / path).write_text("new")
        before = self.files()
        with redirect_stdout(io.StringIO()):
            upgrade.upgrade(self.project)
            self.assertEqual(self.files(), before)
            upgrade.upgrade(self.project, True)
            self.assertEqual(self.read(path), "new")
            self.git("restore", "--", path, upgrade.MANIFEST)
            self.assertEqual(self.read(path), original)
            self.put(path, "mine")
            self.git("add", "-A")
            self.git("commit", "-qm", "local")
            before = self.files()
            with self.assertRaisesRegex(ValueError, "冲突"):
                upgrade.upgrade(self.project, True)
            self.assertEqual(self.files(), before)

    def test_upgrade_preserves_custom_settings_and_rejects_bad_manifest(self):
        from crew import upgrade
        self.install()
        self.put("AGENTS.md", self.read("AGENTS.md").replace("<一句话>", "自定义项目"))
        mine = self.read(tables.RULES).replace("3 轮", "4 轮")
        self.put(tables.RULES, mine)
        self.git("add", "-A")
        self.git("commit", "-qm", "custom")
        upstream = self.kit / tables.RULES
        addition = "\n| 新增规则 | 需要确认 | 不可关闭 |\n"
        upstream.write_text(upstream.read_text() + addition)
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "冲突"):
            upgrade.upgrade(self.project, True)
        mine += addition
        self.put(tables.RULES, mine)
        self.git("add", "-A")
        self.git("commit", "-qm", "include new rule")
        (self.kit / "scripts/progress.py").write_text("update")
        with redirect_stdout(io.StringIO()):
            upgrade.upgrade(self.project, True)
        self.assertEqual(self.read(tables.RULES), mine)
        self.assertIn("自定义项目", self.read("AGENTS.md"))
        legacy = json.loads(self.read(upgrade.MANIFEST))
        del legacy["rule_lines"]
        self.put(upgrade.MANIFEST, json.dumps(legacy))
        with self.assertRaisesRegex(ValueError, "人工比对"):
            upgrade.upgrade(self.project, True)
        self.put(upgrade.MANIFEST, "invalid")
        with self.assertRaisesRegex(ValueError, "清单损坏"):
            upgrade.upgrade(self.project)

    def test_changed_policy(self):
        self.install()
        self.put("AGENTS.md", self.read("AGENTS.md") + "\n项目自定义约束\n")
        self.git("add", "-A")
        self.git("commit", "-qm", "custom")
        template = self.kit / "templates/AGENTS.md"
        template.write_text(template.read_text() + "\n新增底线\n")
        before = self.files()
        from crew import upgrade
        out = io.StringIO()
        with redirect_stdout(out), self.assertRaisesRegex(ValueError, "AGENTS"):
            upgrade.upgrade(self.project, True)
        self.assertIn("新增底线", out.getvalue())
        self.assertEqual(self.files(), before)

    def test_upgrade_protects_rules(self):
        from crew import upgrade
        self.install()
        self.git("add", "-A")
        self.git("commit", "-qm", "installed")
        (self.kit / "templates/AGENTS.md").write_text("新规则")
        before = self.files()
        with redirect_stdout(io.StringIO()), self.assertRaisesRegex(ValueError, "AGENTS"):
            upgrade.upgrade(self.project, True)
        self.assertEqual(self.files(), before)
        (self.project / upgrade.MANIFEST).unlink()
        with self.assertRaisesRegex(ValueError, "没有清单"):
            upgrade.upgrade(self.project, True)

    def test_second_run_changes_nothing(self):
        self.install()
        before = self.files()
        self.assertEqual(self.install(), "已经是装好的样子\n")
        self.assertEqual(self.files(), before)

    def test_stopped_halfway(self):
        self.put(".claude/settings.json", "{}")
        (self.project / ".claude/settings.json").chmod(0o600)
        with mock.patch.object(os, "replace", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            install.run(self.project, TODAY)
        self.assertEqual(self.read(".claude/settings.json"), "{}")
        self.install()
        self.assertEqual((self.project / ".claude/settings.json").stat().st_mode & 0o777, 0o600)
        self.assertEqual(list(self.project.rglob("*.crew-tmp")), [])
        (self.project / "scripts/guard.py").chmod(0o644)
        self.install()
        self.assertTrue(os.access(self.project / "scripts/guard.py", os.X_OK))

    def test_empty_vendor_table(self):
        self.put(tables.VENDORS, "")
        self.refuses("请补上")

    def test_only_the_notes_were_missing(self):
        self.install()
        (self.project / "进度.md").unlink()
        self.assertEqual(self.install(), "已经是装好的样子\n")
        self.assertTrue((self.project / "进度.md").exists())

    def test_tables_have_no_examples_or_dead_links(self):
        self.install()
        danger = self.read(tables.RISK)
        self.assertEqual(tables.danger(danger), {"code": set(), "tests": set(), "person": set()})
        self.assertNotIn("例子", danger)
        for path in (make_roster.SUBSCRIPTIONS, tables.ROSTER, tables.RULES, tables.RISK):
            self.assertNotIn("../docs", self.read(path))
        self.assertIn("放手到哪一步", self.read(tables.RULES))
        tables.rules(self.read(tables.RULES))

    def test_what_the_person_has_is_kept(self):
        self.put("CLAUDE.md", "用英文写代码")  # no newline at the end
        self.put("AGENTS.md", "我的规矩")
        self.put(".gitignore", "node_modules\n.DS_Store\n")
        mine = {"model": "x", "hooks": {"SessionStart": [{"hooks": []}], "Stop": [1]}}
        self.put(".claude/settings.json", json.dumps(mine))
        out = self.install()
        self.assertIn("AGENTS.md，没动", out)
        self.assertEqual(self.read("AGENTS.md"), "我的规矩")
        self.assertEqual(self.read("CLAUDE.md"), "用英文写代码\n@AGENTS.md\n")
        ignored = self.read(".gitignore").splitlines()
        self.assertEqual(ignored[:2], ["node_modules", ".DS_Store"])
        self.assertIn("/进度.md", ignored)
        self.assertEqual(len(ignored), len(set(ignored)))
        merged = json.loads(self.read(".claude/settings.json"))
        self.assertEqual((merged["model"], merged["hooks"]["Stop"]), ("x", [1]))
        self.assertEqual(len(merged["hooks"]["SessionStart"]), 2)
        before = self.files()
        self.install()
        self.assertEqual(self.files(), before)

    def test_own_tables_win(self):
        self.install()
        self.subscriptions("Claude 包月", "Gemini 包月")
        self.put(tables.RISK, self.read(tables.RISK).replace("|---|---|\n", "|---|---|\n| `pay/` | 钱 |\n", 1))
        self.install()
        self.assertIn("ChatGPT", self.read(make_roster.SUBSCRIPTIONS))
        self.assertIn("codex/", self.read(tables.ROSTER))
        self.assertEqual(tables.danger(self.read(tables.RISK))["code"], {"pay/"})

    def test_refuses_the_wrong_place(self):
        self.refuses("没有", self.project / "nowhere")
        (self.project / "src").mkdir()
        self.refuses("最上层", self.project / "src")
        self.refuses("套件", self.kit)
        self.refuses("套件", self.kit.parent)
        self.refuses("套件", self.kit / "docs")
        with mock.patch.object(Path, "home", return_value=self.project):
            self.refuses("家目录")
        self.git("switch", "-q", "main")
        self.refuses("开一个分支")
        self.git("switch", "-q", "--detach")
        self.refuses("分支")
        self.git("switch", "-q", "crew-setup")
        self.git("branch", "-m", "main", "master")
        self.refuses("main")

    def test_refuses_memberships_that_cannot_work(self):
        self.subscriptions("DeepSeek 按量付费")
        self.refuses("至少要有一家")
        self.subscriptions("Claude 包月", "Gemini 包月")
        self.refuses("agy")
        self.subscriptions("Claude 包月")
        out = self.install()
        self.assertIn("当前只有一家会员", out)
        self.assertEqual(tables.roster(self.read(tables.ROSTER))["implementer"], ["claude/claude-opus-5-5@medium"])

    def test_refuses_to_overwrite(self):
        self.put("scripts/progress.py", "print('mine')")
        self.refuses("scripts/progress.py")

    def test_refuses_links_and_odd_files(self):
        outside = self.project.parent / "outside"
        outside.mkdir()
        (self.project / "tables").symlink_to(outside)
        self.refuses("普通文件夹")
        (self.project / "tables").unlink()
        (self.project / ".gitignore").symlink_to(outside / "x")
        self.refuses("普通文件")
        (self.project / ".gitignore").unlink()
        self.put("scripts", "a file")
        self.refuses("普通文件夹")
        self.assertEqual(list(outside.iterdir()), [])

    def test_refuses_settings_it_cannot_read(self):
        for text in ("{oops", "[]", '{"hooks": []}'):
            with self.subTest(text):
                self.put(".claude/settings.json", text)
                self.refuses("settings.json")


class OldPythonTest(unittest.TestCase):
    def test_old_python_can_at_least_read_the_file(self):
        ast.parse((ROOT / "scripts/crew-cli.py").read_text(encoding="utf-8"), feature_version=(3, 9))

    def test_switches_to_a_newer_python(self):
        source = (ROOT / "scripts/crew-cli.py").read_text(encoding="utf-8").split("\nimport argparse")[0]
        source = source.replace('"/opt/homebrew/bin", "/usr/local/bin", ', "")  # may hold a real Python
        with tempfile.TemporaryDirectory() as home:
            script = Path(home, "crew-cli.py")
            script.write_text("import sys\nif 'again' not in sys.argv: sys.version_info = (3, 9)\n" + source +
                              "\nprint('new', sys.argv[1:])\n", encoding="utf-8")

            def run():
                return subprocess.run([sys.executable, script, "who"], env={"HOME": home, "PATH": home},
                                      capture_output=True, text=True, timeout=30)
            self.assertEqual(run().returncode, 2)
            newer = Path(home, ".local/bin/python3.19")
            newer.parent.mkdir(parents=True)
            newer.write_text(f'#!/bin/sh\n[ "$1" = -c ] && exit 0\nexec "{sys.executable}" "$@" again\n')
            newer.chmod(0o755)
            self.assertEqual(run().stdout, "new ['who', 'again']\n")
            for broken in ("#!/bin/sh\nexit 127\n", "#!/no/such/program\n"):
                newer.write_text(broken)
                self.assertEqual(run().returncode, 2)


if __name__ == "__main__":
    unittest.main()
