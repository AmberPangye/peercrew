from contextlib import chdir, redirect_stderr, redirect_stdout
from datetime import timedelta
import hashlib
import io
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_dispatch import ROOT, ROSTER, RULES, DANGER, NOW, HOUR
from crew import ledger, tables
from crew.repo import Repo
from crew.vendors import resolver

main = runpy.run_path(str(ROOT / "scripts/crew-cli.py"))["main"]


class RepoTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.repo = root / "project"
        self.repo.mkdir()
        home = root / "home"
        home.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "PATH": os.environ["PATH"], "XDG_CONFIG_HOME": str(home / ".config"),
            "XDG_STATE_HOME": str(root / "state"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": NOW.isoformat(), "GIT_COMMITTER_DATE": NOW.isoformat(),
        }, clear=True))
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Test")
        self.git("config", "user.email", "test@example.invalid")
        self.write(tables.ROSTER, ROSTER)
        self.write(tables.RULES, RULES)
        self.write(tables.RISK, DANGER)
        self.write(tables.VENDORS, "| 型号开头 | 厂商 |\n|---|---|\n| other | alibaba |")
        self.commit("base")
        self.git("switch", "-qc", "work")
        self.state = ledger.state_dir()

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, check=True, text=True, capture_output=True).stdout.strip()

    def write(self, path, content):
        target = self.repo / path
        target.parent.mkdir(exist_ok=True, parents=True)
        target.write_text(content, encoding="utf-8")

    def commit(self, message, trailer=None):
        self.git("add", "-A")
        body = ["-m", trailer] if trailer else []
        self.git("commit", "-q", "--allow-empty", "-m", message, *body)

    def who(self, *args, code=0):
        with chdir(self.repo), redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            result = main(["who", *args], NOW)
        message = out.getvalue() + err.getvalue()
        self.assertEqual(result, code, message)
        return message

    def test_base_and_environment(self):
        self.assertIn("本地 main", self.who("reviewer"))
        self.git("remote", "add", "offline", str(self.repo.parent / "remote"))
        self.git("branch", "refs/remotes/origin/main")
        self.assertIn("先 git fetch origin", self.who("reviewer", code=2))
        self.git("branch", "-D", "refs/remotes/origin/main")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.commit("on branch", "Implemented-By: qwen")
        self.git("branch", "-f", "main", "HEAD")
        expected_base = self.git("rev-parse", "refs/remotes/origin/main")
        with patch.dict(os.environ, GIT_DIR="/missing", GIT_INDEX_FILE="/missing", GIT_WORK_TREE="/missing",
                        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.bare", GIT_CONFIG_VALUE_0="true"):
            repo = Repo(self.repo)
            self.assertFalse(repo.local)
            self.assertEqual(repo.base, expected_base)
            self.assertEqual(repo.authors(self.state, resolver()), {"alibaba"})

    def test_common_dir_and_linked_worktree(self):
        other = self.repo.parent / "other"
        self.git("worktree", "add", "-qb", "other", str(other))
        common = str((self.repo / ".git").resolve())
        identity = hashlib.sha256(os.fsencode(common.casefold() if sys.platform == "darwin" else common)).hexdigest()[:16]
        self.assertEqual(Repo(self.repo).id, identity)
        self.assertEqual(Repo(other).id, identity)
        self.assertEqual(Repo(other).branch, "other")

    def test_darwin_casefold(self):
        renamed = self.repo.with_name("Project")
        with patch.object(sys, "platform", "darwin"):
            before = Repo(self.repo).id
            self.repo.rename(renamed)
            self.assertEqual(Repo(renamed).id, before)

    def test_detached_head(self):
        self.git("switch", "--detach")
        self.assertIn("切换到工作分支", self.who("reviewer", code=2))

    def test_branch_cannot_edit_own_rules(self):
        self.write(tables.VENDORS, "| 型号开头 | 厂商 |\n|---|---|\n| other | deepseek |")
        self.write(tables.ROSTER, ROSTER.replace("sub/deepseek", "evil/grok"))
        self.write(tables.RULES, "坏表")
        self.commit("branch settings", "Implemented-By: claimed/other-model")
        self.write(tables.VENDORS, "broken")
        message = self.who("reviewer", "--lead", "other-model")
        self.assertIn("按顺序可派给 sub/deepseek\n", message)
        self.assertNotIn("evil", message)
        self.assertIn("sub/qwen：alibaba", message)

    def test_danger_union(self):
        self.write(tables.RISK, DANGER.replace("src/key/", "head/"))
        self.commit("change list", "Implemented-By: gpt")
        self.write(tables.RISK, DANGER.replace("src/key/", "work/"))
        repo = Repo(self.repo)
        self.assertEqual(repo.danger()["code"], {"src/key/", "head/", "work/"})
        (self.repo / tables.RISK).unlink()
        self.assertEqual(repo.danger()["code"], {"src/key/", "head/"})
        self.commit("delete list", "Implemented-By: gpt")
        self.assertEqual(repo.danger()["code"], {"src/key/"})
        self.write(tables.RISK, DANGER.replace("src/key/", "../"))
        self.assertIn("危险文件.md 第 4 行", self.who("实现", "--lead", "gpt", code=2))
        self.commit("broken list", "Implemented-By: gpt")
        self.write(tables.RISK, DANGER)
        self.assertIn("危险文件.md 第 4 行", self.who("实现", "--lead", "gpt", code=2))

    def test_invalid_encoding_gives_file_and_line(self):
        target = self.repo / tables.RISK
        target.write_bytes(DANGER.encode() + b"\xff")
        line = len(DANGER.splitlines()) + 1
        self.assertIn(f"{tables.RISK} 第 {line} 行", self.who("reviewer", code=2))
        self.commit("bad bytes", "Implemented-By: qwen")
        target.unlink()
        self.assertIn(f"{tables.RISK} 第 {line} 行", self.who("reviewer", code=2))

    def test_cli_reads_worktree_and_git_tables_in_c_locale(self):
        renamed = self.repo.with_name("项目")
        self.repo.rename(renamed)
        self.repo = renamed
        self.write(tables.RISK, DANGER.replace("src/key/", "文件/"))
        self.write("文件/修改", "change")
        result = subprocess.run([sys.executable, "-B", str(ROOT / "scripts/crew-cli.py"), "who", "审查",
                                 "--lead", "gpt"], cwd=self.repo, capture_output=True,
                                env=dict(os.environ, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("按顺序可派给 c/claude\n", result.stdout.decode("utf-8"))

    def test_git_path_bytes_round_trip(self):
        # 只在 Git 树中构造文件名，也能覆盖不接受非法 UTF-8 文件名的文件系统。
        blob = self.git("rev-parse", "HEAD:" + tables.RULES).encode()
        name = "文件".encode() + b"\xff"
        tree = subprocess.check_output(["git", "mktree", "-z"], cwd=self.repo,
                                       input=b"100644 blob " + blob + b"\t" + name + b"\x00")
        repo = Repo(self.repo)
        tree = tree.decode().strip()
        entry = repo.git("ls-tree", "-z", "--name-only", tree).removesuffix("\0")
        self.assertEqual(entry, "文件\udcff")
        self.assertEqual(repo.file_at(tree, entry), RULES)
        renamed = self.repo.with_name("项目")
        self.repo.rename(renamed)
        script = ("import json, sys\nfrom crew.repo import Repo\n"
                  "root, path = json.loads(sys.argv[1])\n"
                  "sys.stdout.buffer.write(Repo(root).file_at(sys.argv[2], path).encode('utf-8'))")
        result = subprocess.run([sys.executable, "-B", "-c", script, json.dumps([str(renamed), entry]), tree],
                                env=dict(os.environ, LC_ALL="C", PYTHONUTF8="0", PYTHONCOERCECLOCALE="0",
                                         PYTHONPATH=str(ROOT / "scripts")), capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.decode(), RULES)

    def test_bad_trailer_bytes_print_cleanly(self):
        self.commit("write", "Implemented-By: unknown")
        raw = subprocess.check_output(["git", "cat-file", "commit", "HEAD"], cwd=self.repo)
        sha = subprocess.check_output(["git", "hash-object", "-t", "commit", "-w", "--stdin"], cwd=self.repo,
                                      input=raw.replace(b"Implemented-By: unknown", b"Implemented-By: \xff"))
        self.git("update-ref", "HEAD", sha.decode().strip())
        output = io.BytesIO()
        with chdir(self.repo), redirect_stdout(io.StringIO()), io.TextIOWrapper(output, encoding="utf-8") as err:
            with redirect_stderr(err):
                self.assertEqual(main(["who", "reviewer"], NOW), 2)
            err.flush()
            self.assertIn("Implemented-By 尾注有问题", output.getvalue().decode())

    def test_dirty_and_risky_paths(self):
        self.write("Src/Key/changed", "one")
        self.assertIn("--lead", self.who("审查", code=2))
        self.assertIn("按顺序可派给 c/claude\n", self.who("审查", "--lead", "gpt"))
        self.assertIn("危险代码", self.who("chores", "--lead", "gpt", code=2))
        self.git("add", "Src")
        self.assertIn("按顺序可派给 c/claude\n", self.who("审查", "--lead", "gpt"))
        self.commit("change", "Implemented-By: gpt")
        self.assertIn("按顺序可派给 c/claude\n", self.who("审查"))
        self.git("switch", "-qc", "guards", "main")
        self.write("tests/foo/unit.py", "guard")
        self.assertIn("按顺序可派给 b/gpt-mini\n", self.who("审查", "--lead", "Claude"))

    def test_missing_trailer_and_replace(self):
        self.commit("Implemented-By: qwen\n\nonly in the title")
        bad = self.git("rev-parse", "HEAD")
        self.commit("later", "Implemented-By: gpt")
        self.assertIn(bad[:12], self.who("reviewer", code=2))
        self.git("switch", "-qc", "replacement", "main")
        self.commit("replacement", "Implemented-By: qwen")
        self.git("replace", bad, "HEAD")
        self.git("switch", "-q", "work")
        self.assertIn(bad[:12], self.who("reviewer", code=2))

    def test_merge_commit_and_both_parents(self):
        self.git("switch", "-qc", "side")
        self.commit("side", "Implemented-By: qwen")
        self.git("switch", "-q", "work")
        self.commit("work", "Implemented-By: anthropic/Claude")
        self.git("merge", "--no-ff", "side", "-qm", "merge")
        self.assertIn("缺尾注", self.who("reviewer", code=2))
        self.git("commit", "--amend", "-qm", "merge", "-m", "Implemented-By: qwen/GPT\nImplemented-By: grok")
        self.assertEqual(Repo(self.repo).authors(self.state, resolver()), {"openai", "alibaba", "anthropic", "xai"})

    def test_multiple_models_on_one_trailer(self):
        self.write("work", "change")
        self.commit("write")
        for entry in ("anthropic/claude-opus, openai/gpt-5", "claude, gpt-5", "claude@high, gpt@high",
                      "claude gpt", "claude;gpt", "a/b/gpt", "claude@high@low",
                      "claude、gpt", "claude，gpt", "claude；gpt", "claude+gpt", "claude&gpt", "claude|gpt", "claude@高、gpt"):
            self.git("commit", "--amend", "-qm", "write", "-m", "Implemented-By: " + entry)
            with self.subTest(entry=entry):
                message = self.who("reviewer", code=2)
                self.assertIn("Implemented-By", message)
                self.assertIn("一行", message)

    def test_ledger_filters(self):
        repo = Repo(self.repo)
        row = dict(repo=repo.id, branch=repo.branch, ts=NOW.isoformat(), role="implementer", pool="shared",
                   model="qwen", result="error", wrote=True)
        for other in ({"model": "claude", "ts": (NOW - timedelta(seconds=1)).isoformat()},
                      {"model": "deepseek", "wrote": False}, {"model": "gpt", "repo": "9876543210abcdef"},
                      {"model": "grok", "branch": "side"}, {}):
            ledger.append(self.state, {**row, **other})
        self.assertEqual(repo.authors(self.state, resolver()), {"alibaba", "anthropic"})
        self.assertIn("按顺序可派给 sub/deepseek\n", self.who("reviewer"))
        self.write("work", "dirty")
        self.assertEqual(repo.authors(self.state, resolver(), "gpt"), {"anthropic", "alibaba", "openai"})

    def test_written_before_merging_origin_main(self):
        repo = Repo(self.repo)
        ledger.append(self.state, dict(repo=repo.id, branch="work", ts=NOW.isoformat(), role="implementer",
                                       pool="sub", model="qwen", result="ok", wrote=True))
        self.commit("work", "Implemented-By: gpt")
        self.git("switch", "main")
        with patch.dict(os.environ, GIT_COMMITTER_DATE=(NOW + HOUR).isoformat()):
            self.commit("upstream")
        self.git("remote", "add", "origin", str(self.repo.parent / "remote"))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("switch", "work")
        self.git("merge", "origin/main", "-qm", "merge\n\nImplemented-By: gpt")
        self.assertIn("按顺序可派给 sub/deepseek\n", self.who("reviewer"))

    def test_cli_exit_codes(self):
        self.assertIn("按顺序可派给 b/gpt-mini、c/claude", self.who("审查", "--risky"))
        ledger.set_cooldown(self.state, "b", NOW + HOUR)
        self.assertIn("按顺序可派给 c/claude\n", self.who("审查", "--risky"))
        ledger.set_cooldown(self.state, "c", NOW + 2 * HOUR)
        earliest = (NOW + HOUR).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn("最早 " + earliest, self.who("reviewer", "--risky", code=6))
        ledger.set_cooldown(self.state, "b", NOW)
        self.assertIn("按顺序可派给 b/gpt-mini\n", self.who("reviewer", "--risky"))
        self.commit("one", "Implemented-By: qwen")
        self.commit("two", "Implemented-By: deepseek")
        ledger.set_cooldown(self.state, "sub", NOW + HOUR)
        self.assertIn("排不出合格的人", self.who("reviewer", code=5))

    def test_concurrent_appends(self):
        repo = Repo(self.repo)
        rows = [dict(repo=repo.id, branch=repo.branch, ts=NOW.isoformat(), role="implementer", pool="sub",
                     model="qwen", result=str(i), wrote=True) for i in range(24)]
        script = ("import json, sys\nfrom crew import ledger\n"
                  "for row in json.loads(sys.argv[1]): ledger.append(ledger.state_dir(), row)")
        workers = [subprocess.Popen([sys.executable, "-B", "-c", script, json.dumps(rows[i::4])],
                                    cwd=self.repo, env=dict(os.environ, PYTHONPATH=str(ROOT / "scripts")),
                                    stderr=subprocess.PIPE) for i in range(4)]
        results = [(worker.communicate()[1], worker.returncode) for worker in workers]
        for error, code in results:
            self.assertEqual(code, 0, error)
        actual = [json.loads(line) for line in (self.state / "usage.jsonl").read_bytes().splitlines()]
        self.assertCountEqual(actual, rows)
