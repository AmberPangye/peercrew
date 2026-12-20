from datetime import UTC, datetime, timedelta
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from crew import ledger, report, tables
from test_dispatch import DANGER, RULES

CLI = ROOT / "scripts/crew-cli.py"
NOW = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
ROSTER = """岗位 | 第一位 | 第二位
---|---|---
实现 | alpha/gpt-6 | manual/deepseek
体力活 | alpha/gpt-6 | |
危险代码实现 | alpha/gpt-6 | manual/deepseek
审查 | manual/qwen | manual/deepseek
危险代码审查 | manual/qwen | manual/deepseek
查资料 | grok/grok-4 | |
"""


def entry(model="gpt-6", role="implementer", result="ok", *, days_ago=0, hours_ago=0,
          repo="1111111111111111", branch="feat", pool="codex", wrote=False, **extra):
    ts = NOW - timedelta(days=days_ago, hours=hours_ago)
    row = dict(repo=repo, branch=branch, ts=ts.isoformat(), role=role, pool=pool,
               model=model, result=result, wrote=wrote)
    row.update(extra)
    return row


class ReportTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.state = Path(temp.name).resolve() / "ai-crew"

    def write_rows(self, *rows):
        self.state.mkdir(parents=True, exist_ok=True)
        path = self.state / "usage.jsonl"
        with path.open("wb") as stream:
            for row in rows:
                if isinstance(row, bytes):
                    stream.write(row + b"\n")
                else:
                    stream.write(json.dumps(row, ensure_ascii=False).encode("utf-8") + b"\n")

    def test_empty_and_missing_ledger(self):
        self.assertEqual(report.render(self.state, 7, NOW, tz=UTC), "还没有派活记录")
        self.write_rows()
        self.assertEqual(report.render(self.state, 7, NOW, tz=UTC), "还没有派活记录")

    def test_table_counts_sorting_tokens_summary_and_all_repos(self):
        self.write_rows(
            # gpt-6 implementer: 4 dispatches across 2 repos (2 ok, 1 quota, 1 fail), tokens_in+out = 1500
            entry("gpt-6", "implementer", "ok", repo="aaaaaaaaaaaaaaaa", tokens_in=1000, tokens_cached=9999, tokens_out=200),
            entry("gpt-6", "implementer", "ok", repo="bbbbbbbbbbbbbbbb", tokens_in=200, tokens_out=100),
            entry("gpt-6", "implementer", "quota"),
            entry("gpt-6", "implementer", "fail"),
            # claude reviewer: 2 dispatches (1 ok verdict=True, 1 old ok without verdict), no tokens
            entry("claude-opus", "reviewer", "ok", verdict=True),
            entry("claude-opus", "reviewer", "ok"),
            # deepseek risky_reviewer: 1 dispatch (ok, verdict=False)
            entry("deepseek", "risky_reviewer", "ok", verdict=False, tokens_in=None, tokens_out=None),
        )
        out = report.render(self.state, 7, NOW, tz=UTC)
        lines = out.splitlines()
        self.assertEqual(
            lines[0],
            "| 型号 | 岗位 | 派了几次 | 成了几次 | 到额度几次 | 其他没成几次 | 用了多少 token | 说通过的次数 |",
        )
        # Sorted by count descending: gpt-6 (4), claude-opus (2), deepseek (1)
        self.assertEqual(lines[2], "| gpt-6 | 实现 | 4 | 2 | 1 | 1 | 1,500 | — |")
        self.assertEqual(lines[3], "| claude-opus | 审查 | 2 | 2 | 0 | 0 | 没有记录 | 1 |")
        self.assertEqual(lines[4], "| deepseek | 危险代码审查 | 1 | 1 | 0 | 0 | 没有记录 | 0 |")
        # 7 total, 5 ok, 2 failed -> round(2*100/7) = 29%
        self.assertEqual(lines[5], "一共 7 次，成了 5 次，没成占 29%")

    def test_no_review_rows_omits_verdict_column(self):
        self.write_rows(entry("gpt-6", "chores", "ok", tokens_in=10, tokens_out=5))
        out = report.render(self.state, 7, NOW, tz=UTC)
        self.assertNotIn("说通过的次数", out)
        self.assertIn("| gpt-6 | 体力活 | 1 | 1 | 0 | 0 | 15 |", out)

    def test_days_window_uses_passed_now(self):
        self.write_rows(
            entry("gpt-6", "implementer", "ok", days_ago=1),
            entry("claude-opus", "implementer", "ok", days_ago=10),
        )
        out7 = report.render(self.state, 7, NOW, tz=UTC)
        self.assertIn("gpt-6", out7)
        self.assertNotIn("claude-opus", out7)

        out30 = report.render(self.state, 30, NOW, tz=UTC)
        self.assertIn("gpt-6", out30)
        self.assertIn("claude-opus", out30)

        # Invalid --days rejected.
        with self.assertRaises(ValueError):
            report.render(self.state, 0, NOW, tz=UTC)

    def test_streak_rules_and_ignores_days(self):
        # 2 consecutive failures -> NO warning.
        self.write_rows(
            entry("gpt-6", "implementer", "fail", days_ago=2),
            entry("gpt-6", "implementer", "timeout", days_ago=1),
        )
        self.assertNotIn("注意：", report.render(self.state, 7, NOW, tz=UTC))

        # 3 consecutive failures with quota interleaved and trailing quota -> warns with last non-quota date!
        # Also test that failures older than --days still trigger the warning.
        self.write_rows(
            entry("gpt-6", "implementer", "ok", days_ago=30),
            entry("gpt-6", "implementer", "fail", days_ago=20),
            entry("gpt-6", "implementer", "quota", days_ago=19),
            entry("gpt-6", "implementer", "empty", days_ago=18),
            entry("gpt-6", "implementer", "timeout", days_ago=15),
            entry("gpt-6", "implementer", "quota", days_ago=1),
        )
        out = report.render(self.state, 7, NOW, tz=UTC)
        self.assertIn("注意：gpt-6 当实现，最近连着 3 次没成，最后一次是 2026-11-22。先换一家做，忙完再查原因。", out)

        # An ok at the end clears the streak.
        self.write_rows(
            entry("gpt-6", "implementer", "fail", days_ago=4),
            entry("gpt-6", "implementer", "fail", days_ago=3),
            entry("gpt-6", "implementer", "fail", days_ago=2),
            entry("gpt-6", "implementer", "ok", days_ago=1),
        )
        self.assertNotIn("注意：", report.render(self.state, 7, NOW, tz=UTC))

        # Failures in different roles do not combine.
        self.write_rows(
            entry("gpt-6", "implementer", "fail", days_ago=4),
            entry("gpt-6", "implementer", "fail", days_ago=3),
            entry("gpt-6", "reviewer", "fail", days_ago=2),
            entry("gpt-6", "reviewer", "fail", days_ago=1),
        )
        self.assertNotIn("注意：", report.render(self.state, 7, NOW, tz=UTC))

    def test_corrupt_lines_skipped_and_counted(self):
        self.write_rows(
            b"{not json",
            b"null",
            b"\xff\xfe",
            json.dumps({"repo": "bad", "branch": "main", "ts": NOW.isoformat(), "role": "implementer",
                        "pool": "codex", "model": "gpt-6", "result": "ok", "wrote": False}).encode(),
            entry("gpt-6", "implementer", "ok", tokens_in=100, tokens_out=50),
        )
        out = report.render(self.state, 7, NOW, tz=UTC)
        self.assertIn("| gpt-6 | 实现 | 1 | 1 | 0 | 0 | 150 |", out)
        self.assertTrue(out.endswith("有 4 行记录坏了，没算进去"))

        # Only bad lines -> says no records + bad line count.
        self.write_rows(b"{bad", b"[]")
        self.assertEqual(
            report.render(self.state, 7, NOW, tz=UTC).splitlines(),
            ["还没有派活记录", "有 2 行记录坏了，没算进去"],
        )

    def test_streak_warning_ignores_oserror(self):
        (self.state / "usage.jsonl").mkdir(parents=True)
        self.assertIsNone(report.streak_warning(self.state, "gpt-6", "implementer"))


class DispatchWarningTest(unittest.TestCase):
    """Verify `who` and `do` print the streak warning on stderr without blocking or altering stdout/exit."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "work"
        self.repo.mkdir()
        self.state = self.base / "state/ai-crew"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.task = self.base / "task"
        self.task.write_text("做这个任务", encoding="utf-8")
        self.out = self.base / "out"
        self.env = dict(
            PATH=os.pathsep.join((str(self.bin), os.environ.get("PATH", os.defpath))),
            HOME=str(self.base),
            XDG_CONFIG_HOME=str(self.base / "config"),
            XDG_STATE_HOME=str(self.base / "state"),
            LC_ALL="C",
            PYTHONUTF8="1",
            GIT_AUTHOR_NAME="Tester",
            GIT_AUTHOR_EMAIL="test@example.invalid",
            GIT_COMMITTER_NAME="Tester",
            GIT_COMMITTER_EMAIL="test@example.invalid",
        )
        self.git("init", "-qb", "main")
        for path, content in {
            tables.ROSTER: ROSTER,
            tables.RULES: RULES,
            tables.RISK: DANGER,
            ".gitignore": "/进度.md\n",
            "templates/岗位/实现.md": "实现卡",
            "templates/岗位/审查.md": "审查卡",
            "templates/岗位/安全审查.md": "安全卡",
            "templates/岗位/查资料.md": "查资料卡",
            "README": "start",
        }.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "feature")

    def git(self, *args):
        return subprocess.run(
            ["git", *args], cwd=self.repo, env=self.env, capture_output=True, check=True, text=True
        ).stdout.strip()

    def cli(self, *args):
        done = subprocess.run(
            [sys.executable, "-B", str(CLI), *args],
            cwd=self.repo,
            env=self.env,
            capture_output=True,
            timeout=15,
            text=True,
        )
        self.assertNotIn("Traceback", done.stderr)
        return done

    def seed_failures(self, model, role, count=3, pool="alpha"):
        for i in range(count):
            ledger.append(
                self.state,
                entry(model, role, "fail", days_ago=count - i, pool=pool, repo="deadbeefdeadbeef"),
            )

    def alpha(self, body):
        target = self.base / "config/ai-crew/engines/alpha"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(f"#!{sys.executable}\n{body}\n", encoding="utf-8")
        target.chmod(0o700)

    def test_who_warns_on_stderr_without_changing_stdout_or_exit(self):
        # Baseline without streak: stderr is empty.
        clean = self.cli("who", "实现")
        self.assertEqual(clean.returncode, 0)
        self.assertEqual(clean.stderr, "")

        # With 3 consecutive failures: stderr has warning, stdout and exit code are identical.
        self.seed_failures("gpt-6", "implementer", 3)
        warned = self.cli("who", "实现")
        self.assertEqual(warned.returncode, clean.returncode)
        self.assertEqual(warned.stdout, clean.stdout)
        self.assertIn("注意：gpt-6 当实现，最近连着 3 次没成", warned.stderr)
        self.assertNotIn("注意：", warned.stdout)

    def test_do_engine_warns_on_stderr_and_still_dispatches(self):
        self.alpha("print('完成')")
        self.seed_failures("gpt-6", "implementer", 3)
        done = self.cli("do", "实现", str(self.task), str(self.out))
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertEqual(self.out.read_text(encoding="utf-8"), "完成\n")
        self.assertIn("alpha/gpt-6 已完成", done.stdout)
        self.assertNotIn("注意：", done.stdout)
        self.assertIn("注意：gpt-6 当实现，最近连着 3 次没成", done.stderr)

    def test_do_manual_warns_on_stderr_and_still_hands_over(self):
        self.seed_failures("qwen", "reviewer", 3, pool="manual")
        done = self.cli("do", "审查", "--code", str(self.task), str(self.out))
        self.assertEqual(done.returncode, 8, (done.stdout, done.stderr))
        self.assertIn("这一步要你帮忙", done.stdout)
        self.assertNotIn("注意：", done.stdout)
        self.assertIn("注意：qwen 当审查，最近连着 3 次没成", done.stderr)

    def test_research_who_and_do_warn_on_stderr(self):
        grok = self.bin / "grok"
        grok.write_text(
            f"#!{sys.executable}\nimport json\n"
            "print(json.dumps(dict(result='查到了', subtype='success', is_error=False)))\n",
            encoding="utf-8",
        )
        grok.chmod(0o700)
        self.seed_failures("grok-4", "researcher", 3, pool="grok")

        who = self.cli("who", "查资料")
        self.assertEqual(who.returncode, 0)
        self.assertIn("注意：grok-4 当查资料，最近连着 3 次没成", who.stderr)
        self.assertNotIn("注意：", who.stdout)

        do = self.cli("do", "查资料", str(self.task), str(self.out))
        self.assertEqual(do.returncode, 0, (do.stdout, do.stderr))
        self.assertIn("注意：grok-4 当查资料，最近连着 3 次没成", do.stderr)
        self.assertNotIn("注意：", do.stdout)

    def test_usage_cli_end_to_end(self):
        recent = datetime.now(UTC) - timedelta(hours=1)
        for i in range(3):
            row = dict(
                repo="deadbeefdeadbeef",
                branch="feat",
                ts=(recent - timedelta(minutes=3 - i)).isoformat(),
                role="implementer",
                pool="alpha",
                model="gpt-6",
                result="fail",
                wrote=False,
            )
            ledger.append(self.state, row)
        done = self.cli("usage", "--days", "7")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("| gpt-6 | 实现 | 3 | 0 | 0 | 3 | 没有记录 |", done.stdout)
        self.assertIn("注意：gpt-6 当实现，最近连着 3 次没成", done.stdout)
        bad = self.cli("usage", "--days", "0")
        self.assertEqual(bad.returncode, 2)

    def test_unreadable_ledger_does_not_block_who(self):
        (self.state / "usage.jsonl").mkdir(parents=True)
        who = self.cli("who", "查资料")
        self.assertEqual(who.returncode, 0, who.stderr)
        self.assertEqual(who.stderr, "")

    def test_do_warns_before_second_attempt_after_reaching_streak(self):
        counter = self.base / "calls"
        self.alpha(
            f"from pathlib import Path; import sys\n"
            f"p = Path({str(counter)!r})\n"
            f"n = int(p.read_text()) + 1 if p.exists() else 1\n"
            f"p.write_text(str(n))\n"
            f"if n == 1: sys.exit(1)\n"
            f"print('成了')\n"
        )
        self.seed_failures("gpt-6", "implementer", 2)
        done = self.cli("do", "实现", str(self.task), str(self.out))
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertEqual(counter.read_text(), "2")
        self.assertEqual(done.stderr.count("注意：gpt-6 当实现，最近连着 3 次没成"), 1, done.stderr)

        counter.unlink()
        (self.state / "usage.jsonl").unlink()
        self.seed_failures("gpt-6", "implementer", 3)
        done = self.cli("do", "实现", str(self.task), str(self.out))
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        self.assertEqual(counter.read_text(), "2")
        self.assertEqual(done.stderr.count("注意：gpt-6 当实现"), 1, done.stderr)

    def test_risky_flag_and_risky_role_share_streak(self):
        self.alpha("import sys; sys.exit(1)")
        first = self.cli("do", "实现", "--risky", "--no-spec", "测试", str(self.task), str(self.out))
        self.assertEqual(first.returncode, 8, (first.stdout, first.stderr))
        self.assertNotIn("注意：", first.stderr)
        self.assertEqual(self.cli("done", "--cancel").returncode, 0)

        second = self.cli("do", "危险代码实现", "--no-spec", "测试", str(self.task), str(self.out))
        self.assertEqual(second.returncode, 8, (second.stdout, second.stderr))
        self.assertEqual(second.stderr.count("注意：gpt-6 当危险代码实现，最近连着 3 次没成"), 1, second.stderr)
        self.assertEqual(self.cli("done", "--cancel").returncode, 0)

        for role_args in (("实现", "--risky"), ("危险代码实现",)):
            who = self.cli("who", *role_args)
            self.assertEqual(who.returncode, 0, who.stderr)
            self.assertIn("注意：gpt-6 当危险代码实现，最近连着 4 次没成", who.stderr)

    def test_dispatched_review_counts_passed_verdict_in_usage(self):
        self.git("switch", "-q", "main")
        (self.repo / tables.ROSTER).write_text(ROSTER.replace("manual/qwen", "beta/qwen", 1), encoding="utf-8")
        self.git("commit", "-qam", "use engine reviewer")
        self.git("switch", "-qc", "review-branch")
        beta = self.base / "config/ai-crew/engines/beta"
        beta.parent.mkdir(parents=True, exist_ok=True)
        beta.write_text(f"#!{sys.executable}\nprint('结论：通过')\n", encoding="utf-8")
        beta.chmod(0o700)

        done = self.cli("do", "审查", "--code", str(self.task), str(self.out))
        self.assertEqual(done.returncode, 0, (done.stdout, done.stderr))
        usage = self.cli("usage", "--days", "7")
        self.assertEqual(usage.returncode, 0, usage.stderr)
        self.assertIn("说通过的次数", usage.stdout)
        self.assertIn("| qwen | 审查 | 1 | 1 | 0 | 0 | 没有记录 | 1 |", usage.stdout)


if __name__ == "__main__":
    unittest.main()
