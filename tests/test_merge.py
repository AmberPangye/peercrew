import contextlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from test_dispatch import ROOT
from crew import ledger, merge, reviews, spec
from crew.repo import Repo

DANGER = """## 危险代码
| 文件 | 为什么 |
|---|---|
| `pay/` | 钱 |
## 守着它们的测试
| 文件 | 守着什么 |
|---|---|
| `tests/pay/` | 钱 |
"""
CHECK = {"__typename": "CheckRun", "name": "check", "workflowName": merge.WORKFLOW, "status": "COMPLETED", "conclusion": "SUCCESS"}
# Answers from files beside it, and writes down what it was asked.
GH = """#!{python}
import pathlib, subprocess, sys
here = pathlib.Path(__file__).parent
with (here / "asked").open("a") as f:
    f.write(" ".join(sys.argv[1:]) + "\\n")
hook = here / ("on-" + sys.argv[2])
if hook.exists():
    exec(hook.read_text())
answer = here / sys.argv[2]
if answer.exists():
    print(answer.read_text())
else:
    sys.exit((here / "error").read_text())
"""


class MergeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.top = Path(tmp.name).resolve()
        self.root, self.bin, self.state = self.top / "shop", self.top / "bin", self.top / "state/ai-crew"
        self.bin.mkdir()
        (self.bin / "gh").write_text(GH.format(python=sys.executable))
        (self.bin / "gh").chmod(0o755)
        (self.bin / "git").symlink_to(shutil.which("git"))
        (self.bin / "merge").write_text("")
        variables = {"PATH": str(self.bin), "HOME": str(self.top), "XDG_STATE_HOME": str(self.top / "state"),
                     **{f"GIT_{who}_{what}": "t@example.invalid" for who in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}}
        patch = mock.patch.dict(os.environ, variables, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.git("init", "-q", "--bare", "-b", "main", self.top / "origin", cwd=self.top)
        self.git("init", "-q", "-b", "main", self.root, cwd=self.top)
        self.git("remote", "add", "origin", self.top / "origin")
        self.put("tables/危险文件.md", DANGER)
        self.put("tables/3-规则.md", "| 规则 | 默认 |\n|---|---|\n| 危险代码最多审几轮 | 3 轮 |\n| 额度用完等多久 | 2 小时 |\n")
        self.commit("start")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-c", "topic")
        self.change("src/a.py")

    def git(self, *args, cwd=None):
        return subprocess.run(["git", *args], cwd=cwd or self.root, check=True, capture_output=True, text=True).stdout.strip()

    def put(self, path, text):
        file = self.root / path
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(text, encoding="utf-8")

    def commit(self, message):
        self.git("add", "-A")
        self.git("commit", "-q", "-m", message)

    def change(self, path, text="x = 1\n", trailer="Implemented-By: codex/gpt-6.2-astra"):
        """Commit one more change, and have GitHub show it as ready."""
        self.put(path, text)
        self.commit(f"change\n\n{trailer}")
        self.github()

    def github(self, *extra, **changed):
        pr = dict(number=7, url="https://example.invalid/7", state="OPEN", isDraft=False, baseRefName="main",
                  headRefOid=self.git("rev-parse", "HEAD"), mergeable="MERGEABLE", isCrossRepository=False,
                  statusCheckRollup=[CHECK])
        (self.bin / "list").write_text(json.dumps([*extra, pr | changed]))

    def review(self, **changed):
        row = dict(repo=Repo(self.root).id, branch="topic", ts="2026-12-07T00:00:00+00:00", role="reviewer", pool="claude",
                   model="claude-opus-5-5", effort=None, wrote=False, result="ok", head=self.git("rev-parse", "HEAD"),
                   clean=True, verdict=True) | changed
        ledger.append(self.state, {k: v for k, v in row.items() if v != "missing"})

    def merge(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = merge.run(self.root)
        return code, out.getvalue()

    def asked_to_merge(self):
        asked = self.bin / "asked"
        return [line for line in asked.read_text().splitlines() if line.startswith("pr merge")] if asked.exists() else []

    def refuses(self, words):
        with self.assertRaisesRegex(ValueError, words):
            self.merge()
        self.assertEqual(self.asked_to_merge(), [])

    def test_out_of_order(self):
        self.review(ts="2026-12-07T00:02:00+00:00")
        self.review(ts="2026-12-07T00:01:00+00:00", verdict=False)
        self.review(ts="2026-12-07T00:00:00+00:00")
        self.refuses("乱序")

    def test_late_legacy_pass_does_not_override_rejection(self):
        self.review(ts="2026-12-07T00:02:00+00:00", verdict=False)
        self.review(ts="2026-12-07T00:01:00+00:00")
        self.refuses("乱序")

    def test_failed_review_suspends_previous_pass(self):
        self.review()
        self.review(result="fail", verdict="missing")
        self.refuses("挂起")

    def test_legacy_failure_without_head(self):
        self.review()
        self.review(head="missing", clean="missing", result="quota", verdict="missing")
        self.refuses("挂起")

    def test_first_install_without_trusted_rules_is_manual(self):
        self.git("switch", "-q", "main")
        self.git("rm", "-q", "tables/3-规则.md")
        self.commit("pre-install")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-qc", "fresh")
        self.git("branch", "-m", "topic", "old-topic")
        self.git("branch", "-m", "topic")
        self.change("src/new.py")
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("表 3", out)

    def test_duplicate_suite_check_cannot_mask_skip(self):
        for value in ("SKIPPED", "NEUTRAL"):
            with self.assertRaises(ValueError):
                merge.check_checks([CHECK, dict(CHECK, conclusion=value)])

    def test_candidate_cannot_remove_required_checks(self):
        self.git("switch", "-q", "main")
        self.put("tables/3-规则.md", "| 必跑检查 | 用途 |\n|---|---|\n| shop/pay | 付款 |\n")
        self.commit("trusted checks")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("tables/3-规则.md", "no checks")
        self.review()
        self.refuses("shop/pay")

    def test_required_checks(self):
        self.assertEqual(merge.required_checks("| 必跑检查 | 用途 |\n|---|---|\n| shop/pay | 付款 |"), {"shop/pay"})
        with self.assertRaisesRegex(ValueError, "损坏"):
            merge.required_checks("## 合并前必跑的检查\n| 必跑检查 |")
        for result in ["SKIPPED", "NEUTRAL", None]:
            checks = [CHECK]
            if result:
                checks.append(dict(CHECK, workflowName="shop", name="pay", conclusion=result))
            with self.assertRaisesRegex(ValueError, "pay"):
                merge.check_checks(checks, {"shop/pay"})

    def completed(self, **changes):
        repo = Repo(self.root)
        meta = reviews.begin(repo, "reviewer")
        self.review(**meta, attempt=1, digest="0"*64, **changes)
        row = list(ledger.records(self.state, repo.id, repo.branch))[-1][1]
        reviews.finish(repo, meta["review_id"], "ok", row)
        return row

    def interrupted(self, reason="quota", *, receipt=True):
        repo = Repo(self.root)
        meta = reviews.begin(repo, "reviewer")
        if receipt and reason == "quota":
            self.review(**meta, attempt=1, verdict="missing", result=reason)
        reviews.finish(repo, meta["review_id"], reason)
        return meta

    def test_continue_one_review_without_resetting_denials(self):
        repo = Repo(self.root)

        def reject():
            meta = reviews.begin(repo, "risky_reviewer")
            self.review(**meta, role="risky_reviewer", attempt=1, verdict=False)
            row = list(ledger.records(self.state, repo.id, repo.branch))[-1][1]
            reviews.finish(repo, meta["review_id"], "ok", row)
            return meta["review_id"]

        reject()
        rid = reject()
        with self.assertRaisesRegex(ValueError, "停点"):
            reject()
        with mock.patch("sys.stdin.isatty", return_value=False), self.assertRaisesRegex(ValueError, "挂起"):
            reviews.decide(self.root, resume=True)
        phrase = f"再审 {repo.head[:12]} {rid[:12]}"
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True):
            with mock.patch("builtins.input", return_value=phrase):
                self.assertEqual(reviews.decide(self.root, resume=True), 0)
        self.refuses("没说通过")
        reject()
        with self.assertRaisesRegex(ValueError, "上限"):
            reviews.decide(self.root, resume=True)

    def test_new_dangerous_round_requires_new_confirmation(self):
        repo = Repo(self.root)
        with mock.patch.object(reviews.tables, "rules", return_value=(4, None)):
            for i in range(3):
                if i == 2:
                    phrase = f"再审 {repo.head[:12]} {meta['review_id'][:12]}"
                    with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True):
                        with mock.patch("builtins.input", return_value=phrase):
                            reviews.decide(self.root, resume=True)
                meta = reviews.begin(repo, "risky_reviewer")
                self.review(**meta, role="risky_reviewer", attempt=1, verdict=False)
                row = list(ledger.records(self.state, repo.id, repo.branch))[-1][1]
                reviews.finish(repo, meta["review_id"], "ok", row)
            with self.assertRaisesRegex(ValueError, "停点"):
                reviews.begin(repo, "risky_reviewer")
            with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True):
                with mock.patch("builtins.input", return_value=phrase), self.assertRaisesRegex(ValueError, "挂起"):
                    reviews.decide(self.root, resume=True)

    def test_truncated_history_and_mixed_failure_cannot_restore(self):
        repo = Repo(self.root)
        self.completed()
        meta = self.interrupted(receipt=False)
        self.review(**meta, attempt=1, verdict="missing", result="fail")
        with self.assertRaisesRegex(ValueError, "不可恢复"):
            reviews.decide(self.root)
        reviews.save(repo, reviews.history(repo)[:-1])
        self.refuses("缺失")

    def test_one_missing_cause_in_multiple_rounds_blocks_restore(self):
        self.completed()
        self.interrupted(receipt=False)
        self.interrupted()
        with self.assertRaisesRegex(ValueError, "缺少"):
            reviews.decide(self.root)

    def test_partial_review_heading_with_explanation(self):
        from crew import dispatch
        self.assertTrue(dispatch.partial_negative("Critical（严重，必须改）：可能丢数据"))
        self.assertFalse(dispatch.partial_negative("request rejected by provider"))

    def test_quota_without_evidence_blocks_restore(self):
        self.completed()
        self.interrupted(receipt=False)
        with self.assertRaisesRegex(ValueError, "缺少"):
            reviews.decide(self.root)

    def test_known_partial_denial_requires_fresh_review(self):
        repo = Repo(self.root)
        self.completed()
        meta = reviews.begin(repo, "reviewer")
        self.review(**meta, result="quota", attempt=1, verdict="missing", partial_negative=True)
        reviews.finish(repo, meta["review_id"], "quota")
        self.refuses("挂起")
        with self.assertRaisesRegex(ValueError, "不可恢复"):
            reviews.decide(self.root)
        self.completed()
        self.assertEqual(self.merge()[0], 0)

    def test_timeout_and_unknown_interruptions_block_even_after_quota(self):
        for reason in ("timeout", "interrupted", "error"):
            with self.subTest(reason=reason):
                self.completed()
                self.interrupted(reason)
                self.interrupted()
                with self.assertRaisesRegex(ValueError, "未通过|不可恢复"):
                    reviews.decide(self.root)
                self.refuses("挂起")

    def test_late_negative_after_new_pass_is_persistent(self):
        old = self.completed()
        self.completed()
        ledger.append(self.state, dict(old, attempt=2, verdict=False))
        self.refuses("冲突")
        with self.assertRaisesRegex(ValueError, "冲突"):
            reviews.begin(Repo(self.root), "reviewer")
        result = subprocess.run([sys.executable, "-B", ROOT / "scripts/crew-cli.py", "status"],
                                cwd=self.root, text=True, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("冲突", result.stdout + result.stderr)

    def test_late_partial_denial_stops_new_pass(self):
        meta = self.interrupted(receipt=False)
        self.completed()
        self.review(**meta, result="quota", attempt=1, verdict="missing", partial_negative=True)
        self.refuses("冲突")

    def test_earlier_finished_round_cannot_lose_receipt(self):
        row = self.completed()
        self.completed()
        path = self.state / "usage.jsonl"
        path.write_bytes(b"".join(line for line in path.read_bytes().splitlines(True)
                                  if row["review_id"].encode() not in line))
        self.refuses("缺失")

    def test_pre_schema_round_must_be_re_reviewed(self):
        repo = Repo(self.root)
        row = self.completed()
        data = reviews.history(repo)
        del data[0]["schema_version"]
        del row["schema_version"]
        data[0]["receipt"] = reviews.fingerprint(row)
        reviews.save(repo, data)
        (self.state / "usage.jsonl").write_text(json.dumps(row) + "\n")
        self.refuses("旧版")
        self.interrupted()
        with self.assertRaisesRegex(ValueError, "旧版"):
            reviews.decide(self.root)
        self.completed()
        self.assertEqual(self.merge()[0], 0)

    def test_unknown_review_schema_is_blocked(self):
        self.completed()
        repo = Repo(self.root)
        data = reviews.history(repo)
        self.assertEqual(data[-1]["schema_version"], 1)
        data[-1]["schema_version"] = 99
        reviews.save(repo, data)
        self.refuses("损坏|版本")

    def test_mixed_timeout_attempt_cannot_restore(self):
        self.completed()
        meta = self.interrupted(receipt=False)
        self.review(**meta, attempt=1, verdict="missing", result="timeout")
        with self.assertRaisesRegex(ValueError, "不可恢复"):
            reviews.decide(self.root)

    def test_restore_after_mode_change_fails_before_prompt(self):
        self.completed(single_vendor_review=True)
        self.interrupted()
        with self.assertRaisesRegex(ValueError, "资格|单家"):
            reviews.decide(self.root)

    def test_risky_requirement_prevents_ordinary_restore_prompt(self):
        repo = Repo(self.root)
        reviews.begin(repo, "risky_reviewer")
        self.completed()
        self.interrupted()
        with self.assertRaisesRegex(ValueError, "危险"):
            reviews.decide(self.root)

    def test_verified_unavailability_can_request_restore(self):
        repo = Repo(self.root)
        old = self.completed()
        for reason in ("network_unreachable", "service_unavailable"):
            meta = reviews.begin(repo, "reviewer")
            self.review(**meta, attempt=1, verdict="missing", result=reason)
            reviews.finish(repo, meta["review_id"], reason)
            rows = [row for _, row in ledger.records(self.state, repo.id, repo.branch)]
            self.assertEqual(reviews.source(repo, reviews.history(repo), rows), old)

    def test_person_restores_only_the_bound_review(self):
        old = self.completed()
        self.interrupted("cancelled")
        new = self.interrupted()
        self.refuses("挂起")
        phrase = f"恢复 {old['review_id'][:12]} {new['review_id'][:12]}"
        with mock.patch("sys.stdin.isatty", return_value=True), mock.patch("sys.stdout.isatty", return_value=True):
            with mock.patch("builtins.input", return_value="取消"), self.assertRaisesRegex(ValueError, "挂起"):
                reviews.decide(self.root)
            with mock.patch("builtins.input", return_value=phrase):
                self.assertEqual(reviews.decide(self.root), 0)
                with self.assertRaises(ValueError):
                    reviews.decide(self.root)
        self.assertEqual(self.merge()[0], 0)

    def test_rejection_unknown_and_changed_head_block_restore(self):
        self.completed(verdict=False)
        self.interrupted()
        with self.assertRaisesRegex(ValueError, "未通过"):
            reviews.decide(self.root)
        self.completed()
        self.interrupted("unknown")
        with self.assertRaisesRegex(ValueError, "没有可恢复"):
            reviews.decide(self.root)
        self.completed()
        self.interrupted()
        self.change("src/new.py")
        with self.assertRaisesRegex(ValueError, "提交"):
            reviews.decide(self.root)

    def test_duplicate_conflicting_receipt_blocks(self):
        row = self.completed()
        ledger.append(self.state, row)
        repo = Repo(self.root)
        self.assertEqual(reviews.effective(repo, [row, row]), row)
        ledger.append(self.state, dict(row, verdict=False))
        self.refuses("冲突")

    def test_interruption_before_receipt_and_merge_race(self):
        from crew.dispatch import write_lock
        self.completed()
        repo = Repo(self.root)
        with write_lock(repo):
            self.refuses("有人在写")
        reviews.begin(repo, "reviewer")
        self.refuses("挂起")

    def test_merges(self):
        self.review()
        code, out = self.merge()
        self.assertEqual((code, out), (0, "合并好了：https://example.invalid/7\n"))
        head = self.git("rev-parse", "HEAD")
        origin = str(self.top / "origin")
        asked = (self.bin / "asked").read_text().splitlines()
        self.assertEqual(asked[0], f"pr list --repo {origin} --head topic --base main --state open --json {merge.FIELDS}")
        self.assertEqual(self.asked_to_merge(), [f"pr merge 7 --repo {origin} --merge --match-head-commit {head}"])

    def test_command(self):
        self.review()
        done = subprocess.run([sys.executable, "-B", ROOT / "scripts/crew-cli.py", "merge"], cwd=self.root, capture_output=True, text=True)
        self.assertEqual((done.returncode, len(self.asked_to_merge())), (0, 1), done)

    def test_wrong_place(self):
        self.review()
        self.put("new.txt", "x")
        self.refuses("没存档")
        (self.root / "new.txt").unlink()
        self.git("switch", "-q", "main")
        self.refuses("main")
        self.git("switch", "-q", "topic")
        self.git("remote", "remove", "origin")
        self.refuses("GitHub")

    def test_pull_request_is_not_ready(self):
        self.review()
        for changed, words in (({"state": "MERGED"}, "还没有合并请求"), ({"isDraft": True}, "草稿"),
                               ({"baseRefName": "dev"}, "还没有合并请求"), ({"isCrossRepository": True}, "还没有合并请求"),
                               ({"headRefOid": "0" * 40}, "先推上去"), ({"mergeable": "CONFLICTING"}, "冲突"),
                               ({"mergeable": "UNKNOWN"}, "还在算")):
            with self.subTest(changed):
                self.github(**changed)
                self.refuses(words)
        (self.bin / "list").write_text("[]")
        self.refuses("还没有合并请求")

    def test_cross_repo_ignored_and_numeric_branch(self):
        self.git("switch", "-q", "-c", "123")
        self.review(branch="123")
        fork = dict(number=99, url="https://example.invalid/99", state="OPEN", isDraft=False, baseRefName="main",
                    headRefOid=self.git("rev-parse", "HEAD"), mergeable="MERGEABLE", isCrossRepository=True,
                    statusCheckRollup=[CHECK])
        self.github(fork)
        code, out = self.merge()
        self.assertEqual((code, out), (0, "合并好了：https://example.invalid/7\n"))
        asked = (self.bin / "asked").read_text().splitlines()
        self.assertIn("--head 123 --base main --state open", asked[0])
        self.assertEqual(len(self.asked_to_merge()), 1)
        self.assertTrue(self.asked_to_merge()[0].startswith("pr merge 7 "))

    def test_checks(self):
        self.review()
        other = {"__typename": "CheckRun", "name": "测试", "workflowName": "CI"}
        status = {"__typename": "StatusContext", "context": "部署"}
        for checks, words in (([], "没跑"), ([CHECK | {"conclusion": "FAILURE"}], "没过：check"),
                              ([CHECK | {"conclusion": "SKIPPED"}], "没跑"),
                              ([CHECK, other | {"status": "IN_PROGRESS", "conclusion": ""}], "没跑完"),
                              ([CHECK, other | {"status": "COMPLETED", "conclusion": "CANCELLED"}], "没过：测试"),
                              ([CHECK, status | {"state": "PENDING"}], "没跑完"), ([CHECK, status | {"state": "ERROR"}], "没过：部署")):
            with self.subTest(checks):
                self.github(statusCheckRollup=checks)
                self.refuses(words)
        self.github(statusCheckRollup=[CHECK, other | {"status": "COMPLETED", "conclusion": "SKIPPED"}, status | {"state": "SUCCESS"}])
        self.assertEqual(self.merge()[0], 0)

    def test_doc_review_cannot_pass_or_block_merge(self):
        # A document review is not a code review, even if someone copies the commit id onto it.
        self.review(doc_review=True, same_vendor_fallback=True, plan_review=True)
        self.refuses("还没有另一家审过")
        self.review()
        self.review(doc_review=True, same_vendor_fallback=True, plan_review=True, ts="2026-12-08T00:00:00+00:00")
        code, out = self.merge()
        self.assertEqual((code, out), (0, "合并好了：https://example.invalid/7\n"))
        self.assertEqual(len(self.asked_to_merge()), 1)

    def test_rules_wait_for_the_person(self):
        self.change("AGENTS.md")
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("改到了要用户自己合并的文件：https://example.invalid/7\nAGENTS.md", out)

    def test_person_files_wait_for_the_person(self):
        person = DANGER + "## 要你自己合并的\n| 文件 | 为什么 |\n|---|---|\n| `deploy/` | 上线 |\n"
        self.git("switch", "-q", "main")
        self.put("tables/危险文件.md", person)
        self.commit("person list")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("deploy/run.sh")
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("改到了要用户自己合并的文件：https://example.invalid/7\ndeploy/run.sh", out)
        # Dropping it on the branch still waits because main's list counts too.
        self.change("tables/危险文件.md", DANGER)
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("deploy/run.sh", out)
        # Adding a pattern on the branch counts too.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("tables/危险文件.md", person + "| `release/` | 发布 |\n")
        self.change("release/go.sh")
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("release/go.sh", out)
        # Wildcard ** makes every change wait for the person.
        self.git("switch", "-q", "main")
        self.put("tables/危险文件.md", DANGER + "## 要你自己合并的\n| 文件 | 为什么 |\n|---|---|\n| `**` | 合并就会上线 |\n")
        self.commit("auto deploy")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/a.py")
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("改到了要用户自己合并的文件：https://example.invalid/7\nsrc/a.py", out)
        # Even when its changes cancel out.
        self.git("reset", "-q", "--hard", "main")
        self.git("commit", "--allow-empty", "-qm", "empty\n\nImplemented-By: codex/gpt-6.2-astra")
        self.github()
        self.review()
        self.assertEqual((self.merge()[0], self.asked_to_merge()), (9, []))

    def test_person_only_gets_what_passed(self):
        self.change("scripts/crew/x.py")
        self.refuses("还没有另一家审过")
        self.review()
        self.github(statusCheckRollup=[CHECK | {"conclusion": "FAILURE"}])
        self.refuses("检查没过")
        self.github()
        self.assertEqual((self.merge()[0], self.asked_to_merge()), (9, []))

    def test_delegated_rules(self):
        def rules(value):
            self.git("switch", "-q", "main")
            self.put("tables/3-规则.md", f"| 规则 | 默认 | 能调到 |\n|---|---|---|\n| 改规矩 | {value} | 别的 |\n")
            self.commit("rules " + value)
            self.git("push", "-q", "origin", "main")
            self.git("switch", "-q", "-C", "topic", "main")
            self.change("tables/2-排班.md", value)
            self.change("templates/岗位/审查.md", value)
        for value in ("每次问你", "都行"):
            rules(value)
            self.refuses("还没有另一家审过")
            self.review()
            self.assertEqual((self.merge()[0], self.asked_to_merge()), (9, []))
        rules("排班这类小规矩，另一家审过就自己改")
        self.refuses("还没有另一家审过")
        self.review()
        self.change("tables/3-规则.md", "x")
        self.review()
        code, out = self.merge()
        self.assertEqual((code, out.splitlines()[1:]), (9, ["tables/3-规则.md"]))
        self.git("reset", "-q", "--hard", "HEAD^")
        self.github()
        self.assertEqual((self.merge()[0], len(self.asked_to_merge())), (0, 1))

    def test_moving_a_rule_away_waits_too(self):
        self.git("mv", "tables/危险文件.md", "notes.md")
        self.commit("move\n\nImplemented-By: codex/gpt-6.2-astra")
        self.github()
        self.review()
        self.assertEqual(self.merge()[0], 9)

    def test_skipped_tests(self):
        self.change("src/b.py", "x = 1  # no" + "qa\n")
        self.review()
        self.refuses("放松了检查")

    def test_review_must_be_of_this_version(self):
        self.refuses("还没有另一家审过")
        self.review()
        self.change("src/a.py", "x = 2\n")
        self.refuses("还没有另一家审过")

    def test_reviews_that_do_not_count(self):
        for changed in ({"clean": False}, {"clean": "missing"}, {"head": "missing"}, {"result": "fail"}, {"role": "implementer"},
                        {"branch": "other"}):
            with self.subTest(changed):
                self.review(**changed)
                self.refuses("还没有另一家审过")

    def test_last_review_decides(self):
        self.review()
        for verdict in (False, None, "missing"):
            self.review(verdict=verdict)
            self.refuses("没说通过")
        self.review()
        self.assertEqual(self.merge()[0], 0)

    def test_same_company_wrote_and_reviewed(self):
        self.review(pool="codex", model="gpt-6.2-sol")
        self.refuses("同一家")

    def test_single_vendor_merge_gates(self):
        single_roster = (
            "| 岗位 | 第 1 个 |\n|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@中 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@高 |\n"
            "| 审查 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码审查 | codex/gpt-6.2-astra@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 |\n"
        )
        self.git("switch", "-q", "main")
        self.put("tables/1-我的订阅.md", "| 我有什么 | 每月多少钱 |\n|---|---|\n| ChatGPT 包月 | |\n")
        self.put("tables/2-排班.md", single_roster)
        self.put("tables/3-规则.md", "| 规则 | 默认 | 能调到 |\n|---|---|---|\n| 改规矩 | 排班这类小规矩，另一家审过就自己改 | 别的 |\n")
        self.commit("single vendor")
        self.git("push", "-q", "origin", "main")
        # 1. Ordinary code in single-vendor mode auto-merges after independent review.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/a.py")
        self.refuses("还没有独立审过")
        self.review(pool="codex", model="gpt-6.2-astra")
        code, out = self.merge()
        self.assertEqual((code, len(self.asked_to_merge())), (0, 1))
        self.assertIn("同家另开窗口审查", out)
        (self.bin / "asked").unlink()
        # 2. Risky code in single-vendor mode always goes to FOR_THE_PERSON (9), even if trailer names another vendor.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("pay/a.py", trailer="Implemented-By: claude/claude-opus-5-5")
        self.review(role="risky_reviewer", pool="codex", model="gpt-6.2-astra")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("危险代码", out)
        # 2b. Single-vendor mode rejects reviews from a vendor not in the single-vendor roster.
        self.review(role="risky_reviewer", pool="claude", model="claude-opus-5-5")
        self.refuses("必须属于排班里的唯一厂商")
        # 3. Delegated small-rule edits are disabled in single-vendor mode (always 9).
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("templates/岗位/审查.md", "updated")
        self.review(pool="codex", model="gpt-6.2-astra")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("templates/岗位/审查.md", out)
        # 4. If Table 1 still lists two companies while Table 2 only has one, single-vendor weak gates do NOT apply.
        self.git("switch", "-q", "main")
        self.put("tables/1-我的订阅.md", "| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n| ChatGPT 包月 | |\n")
        self.commit("two subs mismatch")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/a.py")
        self.review(pool="codex", model="gpt-6.2-astra")
        self.refuses("同一家")
        # Even with a forged non-matching trailer, Table 1/Table 2 mismatch still forces exit code 9.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/a.py", trailer="Implemented-By: claude/claude-opus-5-5")
        self.review(pool="codex", model="gpt-6.2-astra")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("表 1 和表 2 不一致", out)
        # 5. Single-vendor review (both forged-trailer risky AND honest same-vendor ordinary) STILL forces exit code 9
        # even after main upgrades both Table 1 and Table 2 to two companies before merge (never crashes with exit 2).
        self.git("switch", "-q", "main")
        self.put("tables/1-我的订阅.md", "| 我有什么 | 每月多少钱 |\n|---|---|\n| ChatGPT 包月 | |\n")
        self.put("tables/2-排班.md", single_roster)
        self.commit("back to single")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("pay/a.py", trailer="Implemented-By: claude/claude-opus-5-5")
        self.review(role="risky_reviewer", pool="codex", model="gpt-6.2-astra", single_vendor_review=True)
        # Honest same-vendor ordinary branch too (M4).
        self.git("switch", "-q", "-C", "topic-honest", "main")
        self.change("src/honest.py", trailer="Implemented-By: codex/gpt-6.2-astra")
        self.review(branch="topic-honest", pool="codex", model="gpt-6.2-astra", single_vendor_review=True)
        # Now upgrade main to two companies before merging both PRs.
        self.git("switch", "-q", "main")
        self.put("tables/1-我的订阅.md", "| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n| ChatGPT 包月 | |\n")
        self.put("tables/2-排班.md", (
            "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 | codex/gpt-6.2-astra@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 | claude/claude-opus-5-5@中 |\n"
        ))
        self.commit("upgrade to two")
        self.git("push", "-q", "origin", "main")
        for br in ("topic", "topic-honest"):
            self.git("switch", "-q", br)
            self.github()
            code, out = self.merge()
            self.assertEqual((code, self.asked_to_merge()), (9, []))
            self.assertIn("单家模式", out)
        # 6. Table 1 has 1 company while Table 2 smuggles a second vendor -> mismatch forces exit code 9.
        self.git("switch", "-q", "main")
        self.put("tables/1-我的订阅.md", "| 我有什么 | 每月多少钱 |\n|---|---|\n| ChatGPT 包月 | |\n")
        self.commit("smuggled extra vendor in table 2")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("pay/b.py")
        self.review(role="risky_reviewer", pool="claude", model="claude-opus-5-5")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("表 1 和表 2 不一致", out)
        # 7. Missing Table 1 does NOT grant single-vendor weak mode even when Table 2 only has one company (M2).
        self.git("switch", "-q", "main")
        self.git("rm", "-q", "tables/1-我的订阅.md")
        self.put("tables/2-排班.md", single_roster)
        self.commit("no table 1")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/no_sub.py")
        self.review(pool="codex", model="gpt-6.2-astra")
        self.refuses("同一家")
        # 8. Unparseable example Table 2 on main does NOT crash merge; pure doc PR and fix PR return 9 (M7).
        self.git("switch", "-q", "main")
        self.put("tables/2-排班.md", "| 岗位 | 第 1 个 |\n|---|---|\n| 实现 | ChatGPT（高） |\n")
        self.commit("example roster")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("docs/note.md", "hi\n")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("排班表无法解析", out)

    def test_multi_vendor_temporary_fallback_forces_human_merge(self):
        multi_roster = (
            "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 | codex/gpt-6.2-astra@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 | claude/claude-opus-5-5@中 |\n"
        )
        self.git("switch", "-q", "main")
        self.put("tables/2-排班.md", multi_roster)
        self.put("tables/3-规则.md", "| 规则 | 默认 | 能调到 |\n|---|---|---|\n| 改规矩 | 排班这类小规矩，另一家审过就自己改 | 别的 |\n")
        self.commit("multi vendor")
        self.git("push", "-q", "origin", "main")
        # Ordinary code with temporary same-vendor fallback -> exit code 9.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/a.py")
        self.review(pool="codex", model="gpt-6.2-astra", same_vendor_fallback=True)
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("临时同家审查", out)
        # Delegated small-rule edit with temporary same-vendor fallback -> exit code 9.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("templates/岗位/审查.md", "updated")
        self.review(pool="codex", model="gpt-6.2-astra", same_vendor_fallback=True)
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("临时同家审查", out)
        # Even if fallback review has a third-party model, same_vendor_fallback still forces exit code 9.
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("src/b.py")
        self.review(pool="grok", model="grok-4.7", same_vendor_fallback=True)
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("临时同家审查", out)
        # Shrinking Table 2 from 2 vendors down to 1 vendor is NEVER delegated (must return 9).
        self.git("switch", "-q", "-C", "topic", "main")
        self.change("tables/2-排班.md", (
            "| 岗位 | 第 1 个 |\n|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@中 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@高 |\n"
            "| 审查 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码审查 | codex/gpt-6.2-astra@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 |\n"
        ))
        self.review(pool="claude", model="claude-opus-5-5")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("tables/2-排班.md", out)
        # Introducing a new pool (e.g. puppet/claude-opus-5-5), swapping vendors, or swapping (pool, vendor) pairs is NEVER delegated (M3).
        for bad_roster in (
            multi_roster.replace("claude/claude-opus-5-5@高", "puppet/claude-opus-5-5@高", 1),
            multi_roster.replace("claude/claude-opus-5-5", "grok/grok-4.7"),
            multi_roster.replace("codex/gpt-6.2-astra", "codex/claude-opus-5-5").replace("claude/claude-opus-5-5", "claude/gpt-6.2-astra", 1),
        ):
            self.git("switch", "-q", "-C", "topic", "main")
            self.change("tables/2-排班.md", bad_roster)
            self.review(pool="claude", model="claude-opus-5-5")
            code, out = self.merge()
            self.assertEqual((code, self.asked_to_merge()), (9, []))
            self.assertIn("tables/2-排班.md", out)
        # H1: Pure .md PR normally auto-merges, but if it had a fallback review at HEAD it MUST return 9.
        self.git("switch", "-q", "-C", "topic-doc", "main")
        self.change("docs/guide.md", "hello\n")
        self.review(branch="topic-doc", pool="codex", model="gpt-6.2-astra", same_vendor_fallback=True)
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("临时同家审查", out)
        # H6: Fallback spec review followed by cross-vendor code review MUST still return 9 until spec is re-reviewed cross-vendor.
        self.git("switch", "-q", "-C", "topic-spec-fb", "main")
        self.change("pay/spec.py")
        self.review(branch="topic-spec-fb", role="risky_reviewer", pool="codex", model="gpt-6.2-astra",
                    head="missing", clean="missing", spec_review=True, same_vendor_fallback=True)
        self.review(branch="topic-spec-fb", role="risky_reviewer", pool="claude", model="claude-opus-5-5")
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("临时同家审查", out)
        # Once spec is re-reviewed cross-vendor (no fallback), merge succeeds.
        self.review(branch="topic-spec-fb", role="risky_reviewer", pool="claude", model="claude-opus-5-5",
                    head="missing", clean="missing", spec_review=True)
        code, _ = self.merge()
        self.assertEqual((code, len(self.asked_to_merge())), (0, 1))

    def test_every_commit_says_who_wrote_it(self):
        self.change("src/c.py", trailer="")
        self.review()
        self.refuses("缺尾注")

    def test_risky_code_needs_the_risky_review(self):
        self.change("pay/a.py")
        self.review()
        self.refuses("危险代码审查")
        self.review(role="risky_reviewer")
        self.assertEqual(self.merge()[0], 0)

    def test_documents_need_no_review(self):
        self.git("reset", "-q", "--hard", "main")
        self.change("docs/a.MD")
        self.assertEqual(self.merge()[0], 0)

    def test_risky_documents_do(self):
        self.git("reset", "-q", "--hard", "main")
        self.change("pay/a.md")
        self.refuses("危险代码审查")

    def test_github_says_no(self):
        self.review()
        (self.bin / "merge").unlink()
        (self.bin / "error").write_text("secret details")
        with self.assertRaisesRegex(ValueError, "GitHub 没让合并，请再跑一次；还是不行，就打开看看：https://example.invalid/7$") as ctx:
            self.merge()
        self.assertNotIn("自己点", str(ctx.exception))

    def test_github_cannot_be_asked(self):
        (self.bin / "list").unlink()
        (self.bin / "error").write_text("HTTP 401")
        self.refuses("没登录")
        (self.bin / "gh").unlink()
        self.refuses("没装 gh")

    def test_local_change_during_merge_refuses(self):
        self.review()
        for name, action in (
            ("branch", "subprocess.run(['git', 'switch', '-q', '-c', 'other'], check=True)"),
            ("head", "subprocess.run(['git', 'commit', '--allow-empty', '-qm', 'late\\n\\nImplemented-By: codex/gpt-6.2-astra'], check=True)"),
        ):
            with self.subTest(name):
                head = self.git("rev-parse", "HEAD")
                (self.bin / "on-list").write_text(action)
                self.refuses("核对的时候项目变了")
                (self.bin / "on-list").unlink()
                if name == "branch":
                    self.git("switch", "-q", "topic")
                    self.git("branch", "-qD", "other")
                else:
                    self.git("reset", "-q", "--hard", head)
        # Docs-only skips check_review, so dirtying the worktree is caught by the final re-check.
        self.git("reset", "-q", "--hard", "main")
        self.change("docs/a.md")
        (self.bin / "on-list").write_text("pathlib.Path('dirty.txt').write_text('x')")
        self.refuses("核对的时候项目变了")
        (self.bin / "on-list").unlink()
        (self.root / "dirty.txt").unlink()

    def test_main_moves_meanwhile(self):
        self.review()
        other = self.top / "other"
        self.git("clone", "-q", self.top / "origin", other, cwd=self.top)
        (self.bin / "on-list").write_text(f"[subprocess.run(['git', '-C', {str(other)!r}, *a], check=True) for a in "
                                          "(['commit', '--allow-empty', '-qm', 'more'], ['push', '-q', 'origin', 'main'])]")
        self.refuses("刚变了")

    def test_checks_fail_on_second_pr_query(self):
        self.review()
        red = json.dumps([dict(number=7, url="https://example.invalid/7", state="OPEN", isDraft=False,
                               baseRefName="main", headRefOid=self.git("rev-parse", "HEAD"),
                               mergeable="MERGEABLE", isCrossRepository=False,
                               statusCheckRollup=[CHECK | {"conclusion": "FAILURE"}])])
        (self.bin / "on-list").write_text(f"if (here / 'once').exists(): (here / 'list').write_text({red!r})\n"
                                          "(here / 'once').touch()\n")
        self.refuses("检查没过：check")
        self.assertEqual(len((self.bin / "asked").read_text().splitlines()), 2)

    def test_table_high_verdict_does_not_merge(self):
        report = ("结论：通过\n\n"
                  "| 编号 | 严重程度 | 文件:行 | 问题 | 怎么攻击 | 依据 | 改法 |\n"
                  "|---|---|---|---|---|---|---|\n"
                  "| 1 | **High（高危）** | src/a.py:1 | 越权 | 改参数 | 第1行 | 校验 |\n")
        self.review(verdict=spec.verdict(report))
        self.refuses("没说通过")

    def test_empty_changes_need_review(self):
        self.git("reset", "-q", "--hard", "main")
        self.git("commit", "--allow-empty", "-qm", "empty\n\nImplemented-By: codex/gpt-6.2-astra")
        self.github()
        self.refuses("还没有另一家审过")
        self.review()
        self.assertEqual(self.merge()[0], 0)

    def test_submodule_change_waits_for_person(self):
        sub = self.top / "sub"
        self.git("init", "-q", "-b", "main", sub, cwd=self.top)
        (sub / "f").write_text("1")
        self.git("add", "-A", cwd=sub)
        self.git("commit", "-qm", "s1", cwd=sub)
        self.git("switch", "-q", "main")
        subprocess.run(["git", "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "vendor/sub"],
                       cwd=self.root, env={**os.environ, "PATH": os.pathsep.join((str(self.bin), os.defpath))},
                       check=True, capture_output=True)
        self.commit("add sub")
        self.git("push", "-q", "origin", "main")
        self.git("switch", "-q", "-C", "topic", "main")
        (self.root / "vendor/sub/f").write_text("2")
        self.git("add", "-A", cwd=self.root / "vendor/sub")
        self.git("commit", "-qm", "s2", cwd=self.root / "vendor/sub")
        self.put("docs/note.md", "doc")
        self.commit("bump sub\n\nImplemented-By: codex/gpt-6.2-astra")
        self.git("config", "diff.ignoreSubmodules", "all")
        self.github()
        self.review()
        self.assertIn("vendor/sub", Repo(self.root).changes())
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("vendor/sub", out)

        # Removing a submodule also waits for the person.
        self.git("switch", "-q", "-C", "topic", "main")
        self.git("rm", "-qf", "vendor/sub")
        self.commit("drop sub\n\nImplemented-By: codex/gpt-6.2-astra")
        self.github()
        self.review()
        code, out = self.merge()
        self.assertEqual((code, self.asked_to_merge()), (9, []))
        self.assertIn("vendor/sub", out)


if __name__ == "__main__":
    unittest.main()
