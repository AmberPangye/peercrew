import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from crew import guard, manual, wrapup

CLI = ROOT / "scripts/crew-cli.py"


class WrapupTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.origin = self.base / "origin.git"
        self.repo = self.base / "work"
        self.state = self.base / "state/ai-crew"
        self.env = dict(
            PATH=os.environ.get("PATH", os.defpath),
            HOME=str(self.base),
            XDG_STATE_HOME=str(self.base / "state"),
            LC_ALL="C",
            PYTHONUTF8="1",
            GIT_AUTHOR_NAME="Tester",
            GIT_AUTHOR_EMAIL="test@example.invalid",
            GIT_COMMITTER_NAME="Tester",
            GIT_COMMITTER_EMAIL="test@example.invalid",
        )
        self.git("init", "-q", "--bare", str(self.origin), cwd=self.base)
        self.repo.mkdir()
        self.git("init", "-qb", "main")
        (self.repo / ".gitignore").write_text("/进度.md\n.env*\n", encoding="utf-8")
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "init")
        self.git("remote", "add", "origin", str(self.origin))
        self.git("push", "-qu", "origin", "main")
        self.git("symbolic-ref", "HEAD", "refs/heads/main", cwd=self.origin)
        self.git("fetch", "-q", "origin")
        self.git("remote", "set-head", "origin", "main")
        self.touch_progress()

    def git(self, *args, cwd=None, extra_env=None):
        env = {**self.env, **(extra_env or {})}
        return subprocess.run(
            ["git", *args], cwd=cwd or self.repo, env=env, capture_output=True, check=True, text=True
        ).stdout.strip()

    def touch_progress(self, offset=5, root=None):
        path = (root or self.repo) / "进度.md"
        path.write_text("# 进度\n更新了\n", encoding="utf-8")
        head_ts = int(self.git("log", "-1", "--format=%ct", "HEAD", cwd=root or self.repo))
        stamp = head_ts + offset
        os.utime(path, (stamp, stamp))
        return path

    def cli(self, cwd=None):
        done = subprocess.run(
            [sys.executable, "-B", str(CLI), "wrapup"],
            cwd=cwd or self.repo,
            env=self.env,
            capture_output=True,
            timeout=15,
            text=True,
        )
        self.assertNotIn("Traceback", done.stderr)
        return done

    def test_all_clean_with_origin(self):
        done = self.cli()
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertEqual(done.stdout.splitlines(), ["收尾：存档 ✓ 同步 没设置，跳过 推送 ✓"])

    def test_no_origin_skips_push(self):
        self.git("remote", "remove", "origin")
        done = self.cli()
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertEqual(done.stdout.splitlines(), ["收尾：存档 ✓ 同步 没设置，跳过 推送 没放上 GitHub，跳过"])

        (self.repo / "进度.md").unlink()
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✗ 同步 没设置，跳过 推送 没放上 GitHub，跳过")

    def test_github_cannot_be_reached(self):
        self.git("branch", "old", "main")
        real = wrapup.run_git

        def offline(command):
            def call(root, *args, **kwargs):
                if args[0] == command:
                    raise subprocess.TimeoutExpired(["git"], 30)
                return real(root, *args, **kwargs)
            return mock.patch.object(wrapup, "run_git", call)
        for command in ("ls-remote", "fetch"):
            with self.subTest(command), offline(command):
                self.assertEqual(wrapup.check(self.repo, self.state),
                                 ("收尾：存档 ✓ 同步 没设置，跳过 推送 没查成\n- 【推送】没连上 GitHub，不知道推没推，连上了再跑一次", 1))
        self.git("remote", "set-url", "origin", str(self.base / "missing.git"))
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("推送 没查成", done.stdout)

    def test_uncommitted_in_main_and_linked_worktree(self):
        (self.repo / "dirty.txt").write_text("untracked\n", encoding="utf-8")
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✗ 同步 没设置，跳过 推送 ✓")
        self.assertIn("【存档】", done.stdout)
        self.assertIn(str(self.repo), done.stdout)
        (self.repo / "dirty.txt").unlink()

        wt = self.base / "wt-dirty"
        self.git("worktree", "add", "-qb", "topic", str(wt))
        self.git("push", "-qu", "origin", "topic", cwd=wt)
        (wt / "README.md").write_text("changed\n", encoding="utf-8")
        done = self.cli(cwd=self.repo)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✗ 同步 没设置，跳过 推送 ✓")
        self.assertIn(str(wt), done.stdout)

    def test_progress_missing_or_stale_and_main_worktree_only(self):
        (self.repo / "进度.md").unlink()
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("进度.md", done.stdout)

        wt = self.base / "wt-progress"
        self.git("worktree", "add", "-qb", "feat", str(wt))
        self.git("commit", "-q", "--allow-empty", "-m", "newer", cwd=wt)
        self.git("push", "-qu", "origin", "feat", cwd=wt)
        # Progress file in linked worktree does not satisfy the main worktree check.
        self.touch_progress(offset=10, root=wt)
        done = self.cli(cwd=wt)
        self.assertEqual(done.returncode, 1)
        self.assertIn(str(self.repo / "进度.md"), done.stdout)

        # Progress file in main worktree but older than current branch HEAD.
        feat_ts = int(self.git("log", "-1", "--format=%ct", "HEAD", cwd=wt))
        main_progress = self.repo / "进度.md"
        main_progress.write_text("# 进度\n旧的\n", encoding="utf-8")
        os.utime(main_progress, (feat_ts - 60, feat_ts - 60))
        done = self.cli(cwd=wt)
        self.assertEqual(done.returncode, 1)
        self.assertIn("旧", done.stdout)

        # Updating main worktree's progress makes linked worktree wrapup pass.
        os.utime(main_progress, (feat_ts + 5, feat_ts + 5))
        done = self.cli(cwd=wt)
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✓ 同步 没设置，跳过 推送 ✓")

    def test_pending_manual_job_fails_archive(self):
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        rid = wrapup.repo_id(common)
        record = manual.record(self.state, rid)
        record.parent.mkdir(parents=True, exist_ok=True)
        job = {key: "x" for key in manual.NEEDED}
        job.update(role="implementer", output=str(self.base / "out"), spec=None)
        record.write_text(json.dumps(job), encoding="utf-8")

        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✗ 同步 没设置，跳过 推送 ✓")
        self.assertIn("手动的「实现」没交", done.stdout)

        # Corrupted manual record should also mark archive ✗ without crashing.
        record.write_text("{broken", encoding="utf-8")
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("【存档】", done.stdout)

    def test_notes_wait_for_a_manual_job(self):
        common = Path(self.git("rev-parse", "--path-format=absolute", "--git-common-dir"))
        record = manual.record(self.state, wrapup.repo_id(common))
        record.parent.mkdir(parents=True, exist_ok=True)
        job = {key: "x" for key in manual.NEEDED}
        job.update(role="implementer", output=str(self.base / "out"), spec=None)
        record.write_text(json.dumps(job), encoding="utf-8")
        self.touch_progress(-100)
        self.assertNotIn("更新进度", self.cli().stdout)
        record.unlink()
        self.assertIn("更新进度", self.cli().stdout)

    def test_commits_on_no_branch(self):
        wt = self.base / "wt-detached"
        self.git("worktree", "add", "-q", "--detach", str(wt))
        self.assertEqual(self.cli().returncode, 0)
        self.git("commit", "--allow-empty", "-qm", "on no branch", cwd=wt)
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("推送 ✗", done.stdout)
        self.assertIn(str(wt), done.stdout)
        self.git("push", "-q", "origin", "HEAD:refs/heads/saved", cwd=wt)
        self.assertIn("推送 ✓", self.cli().stdout)

    def test_unpushed_commits_on_tracked_and_untracked_branches(self):
        # Tracked branch ahead of upstream (even when not the current branch).
        self.git("switch", "-qc", "tracked")
        self.git("commit", "-q", "--allow-empty", "-m", "c1")
        self.git("push", "-qu", "origin", "tracked")
        self.git("commit", "-q", "--allow-empty", "-m", "c2")
        self.git("switch", "-q", "main")
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✓ 同步 没设置，跳过 推送 ✗")
        self.assertIn("【推送】", done.stdout)
        self.assertIn("tracked", done.stdout)

        self.git("push", "-q", "origin", "tracked")
        self.assertEqual(self.cli().returncode, 0)

        # Branch with no upstream and an unpushed commit -> push ✗.
        self.git("switch", "-qc", "local-only", "tracked")
        self.git("commit", "-q", "--allow-empty", "-m", "c3")
        self.git("switch", "-q", "main")
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("本地分支 local-only 还没推到 origin，请推上去，不需要就删掉", done.stdout)

    def test_empty_origin_marks_push_failed(self):
        empty = self.base / "empty.git"
        self.git("init", "-q", "--bare", str(empty), cwd=self.base)
        repo = self.base / "fresh"
        repo.mkdir()
        self.git("init", "-qb", "main", cwd=repo)
        (repo / ".gitignore").write_text("/进度.md\n", encoding="utf-8")
        (repo / "a.txt").write_text("a\n", encoding="utf-8")
        self.git("add", ".", cwd=repo)
        self.git("commit", "-qm", "init", cwd=repo)
        self.git("remote", "add", "origin", str(empty), cwd=repo)
        self.touch_progress(root=repo)

        done = self.cli(cwd=repo)
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✓ 同步 没设置，跳过 推送 ✗")
        self.assertIn("main", done.stdout)

    def test_merged_branches_are_reminders_not_failures_and_exclude_main_and_current(self):
        # Create and merge a branch into origin/main, keeping both local and remote refs.
        self.git("switch", "-qc", "done-both")
        self.git("commit", "-q", "--allow-empty", "-m", "done work")
        self.git("push", "-qu", "origin", "done-both")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "done-both", "-m", "merge done-both")
        self.git("push", "-q", "origin", "main")

        # Also a local branch merged into origin/main with no upstream.
        self.git("branch", "done-local", "origin/main")
        # Also a current branch that happens to be merged into origin/main.
        self.git("switch", "-qc", "current-branch", "origin/main")
        self.git("push", "-qu", "origin", "current-branch")
        # And an unmerged branch that must NOT appear as deletable.
        self.git("branch", "wip")
        self.git("switch", "-q", "wip")
        self.git("commit", "-q", "--allow-empty", "-m", "wip")
        self.git("push", "-qu", "origin", "wip")
        self.git("switch", "-q", "current-branch")
        self.touch_progress()

        done = self.cli()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✓ 同步 没设置，跳过 推送 ✓")
        self.assertIn("本地分支 done-both", done.stdout)
        self.assertIn("远端分支 origin/done-both", done.stdout)
        self.assertIn("本地分支 done-local", done.stdout)
        self.assertIn("可以删的", done.stdout)
        self.assertNotIn("main 已合进", done.stdout)
        self.assertNotIn("origin/HEAD", done.stdout)
        self.assertNotIn("current-branch", done.stdout)
        self.assertNotIn("wip", done.stdout)

    def test_pruned_remote_branch_merged_vs_unmerged(self):
        # Merged branch deleted on origin -> pruned by fetch, not push ✗, shown as deletable.
        self.git("switch", "-qc", "pruned-merged")
        self.git("commit", "-q", "--allow-empty", "-m", "m")
        self.git("push", "-qu", "origin", "pruned-merged")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "pruned-merged", "-m", "merge")
        self.git("push", "-q", "origin", "main")
        self.git("branch", "-D", "pruned-merged", cwd=self.origin)
        self.touch_progress()

        done = self.cli()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("本地分支 pruned-merged", done.stdout)
        self.assertNotIn("origin/pruned-merged", done.stdout)

        # Unmerged branch deleted on origin -> pruned by fetch, now push ✗!
        self.git("switch", "-qc", "pruned-unmerged")
        self.git("commit", "-q", "--allow-empty", "-m", "u")
        self.git("push", "-qu", "origin", "pruned-unmerged")
        self.git("switch", "-q", "main")
        self.git("branch", "-D", "pruned-unmerged", cwd=self.origin)
        self.touch_progress()

        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines()[0], "收尾：存档 ✓ 同步 没设置，跳过 推送 ✗")
        self.assertIn("pruned-unmerged", done.stdout)

    def test_moves_no_refs(self):
        def state():
            return (self.git("for-each-ref"), {p.name: p.read_bytes() for p in (self.repo / ".git").iterdir() if p.is_file()},
                    guard.git_state(self.repo, "main", "refs/remotes/origin/main"))  # what a job is checked against
        (self.repo / ".git/FETCH_HEAD").unlink()
        before = state()
        other = self.base / "other"
        self.git("clone", "-q", str(self.origin), str(other), cwd=self.base)
        self.git("commit", "-q", "--allow-empty", "-m", "remote advance", cwd=other)
        self.git("push", "-q", "origin", "main", cwd=other)
        self.git("switch", "-qc", "remote-only", cwd=other)
        self.git("commit", "-q", "--allow-empty", "-m", "only on remote", cwd=other)
        self.git("push", "-q", "origin", "remote-only", cwd=other)

        done = self.cli()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertEqual(state(), before)
        (self.repo / ".git/FETCH_HEAD").write_text("mine")
        before = state()
        self.cli()
        self.assertEqual(state(), before)
        self.assertNotIn("remote-only", done.stdout)

    def test_branch_of_the_same_name_made_again_on_github(self):
        self.git("switch", "-qc", "again")
        self.git("commit", "-q", "--allow-empty", "-m", "only here")
        self.git("push", "-q", "origin", "again")
        self.git("switch", "-q", "main")
        self.git("branch", "-f", "again", "main", cwd=self.origin)
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 1, done.stdout)
        self.assertIn("本地分支 again 还没推到", done.stdout)
        self.assertIn("换个名字推", done.stdout)
        self.assertNotIn("可以删", done.stdout)

    def test_merged_and_deleted_on_github(self):
        self.git("switch", "-qc", "feature")
        self.git("commit", "-q", "--allow-empty", "-m", "work")
        self.git("push", "-q", "origin", "feature:main")
        self.git("switch", "-q", "main")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 0, done.stdout)
        self.assertIn("本地分支 feature 已合进", done.stdout)

    def test_push_without_upstream_and_behind_remote_and_no_commands(self):
        self.git("switch", "-qc", "feature")
        self.git("commit", "-q", "--allow-empty", "-m", "f1")
        self.git("push", "-q", "origin", "feature")
        self.git("switch", "-q", "main")
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 0, done.stdout)

        # Remote branch ahead of local (local behind) also counts as pushed.
        self.git("switch", "-q", "feature")
        self.git("commit", "-q", "--allow-empty", "-m", "f2")
        self.git("push", "-q", "origin", "feature")
        self.git("reset", "-q", "--hard", "HEAD~1")
        self.git("switch", "-q", "main")
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 0, done.stdout)

        self.git("switch", "-qc", "unpushed")
        self.git("commit", "-q", "--allow-empty", "-m", "u1")
        self.git("switch", "-q", "main")
        self.git("branch", "merged-del", "origin/main")
        self.git("push", "-q", "origin", "merged-del")
        self.touch_progress()
        done = self.cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("本地分支 unpushed 还没推到 origin，请推上去，不需要就删掉", done.stdout)
        self.assertIn("本地分支 merged-del 已合进 origin/main，不需要可以删掉", done.stdout)
        self.assertIn("远端分支 origin/merged-del 已合进 origin/main，不需要可以删掉", done.stdout)
        self.assertNotIn("git push", done.stdout)
        self.assertNotIn("git branch -d", done.stdout)

    def test_worktree_with_chinese_and_space_and_fallback(self):
        wt = self.base / "中文 工作树"
        self.git("worktree", "add", "-qb", "cn-wt", str(wt))
        self.git("push", "-q", "origin", "cn-wt", cwd=wt)
        (wt / "dirty.txt").write_text("x\n", encoding="utf-8")
        done = self.cli(cwd=self.repo)
        self.assertEqual(done.returncode, 1)
        self.assertIn(str(wt), done.stdout)

        real_run = wrapup.run_git
        def no_z(root, *args, **kwargs):
            if "-z" in args and args[:2] == ("worktree", "list"):
                return subprocess.CompletedProcess(["git"], 129, b"", b"unknown switch")
            return real_run(root, *args, **kwargs)
        with mock.patch.object(wrapup, "run_git", side_effect=no_z):
            paths = [item["worktree"] for item in wrapup.worktrees(self.repo)]
        self.assertIn(str(wt), paths)


if __name__ == "__main__":
    unittest.main()
