from contextlib import redirect_stderr
from datetime import UTC, datetime, timedelta, timezone
import io
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
from crew import ledger, tables
from crew.choose import check_roster, choose, is_single_vendor
from crew.errors import classify, cooldown_end
from crew.vendors import resolver

NOW = datetime(2026, 12, 7, 4, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
ROSTER = """说明

| 岗位 | 第一位 | 第二位 |
|---|---|---|
| 实现 | sub/Qwen@高 | sub/deepseek |
| risky_implementer | b/o3 | c/Claude |
| reviewer | sub/Qwen | sub/deepseek |
| 危险代码审查 | b/gpt-mini | c/Claude |
| 体力活 | sub/Qwen | |
"""
DANGER = """## Risky code
| Path | Reason |
|---|---|
| `src/key/` | important |

## Guard tests
| File | Guards |
|---|---|
| `tests/**/*.py` | key |
"""
RULES = """Rule | Default
--- | ---
max risky review rounds | 4 rounds
quota wait | 30 minutes
other | nonsense
"""


class TablesTest(unittest.TestCase):
    def test_roster(self):
        other_table = "| 其他 | 内容 |\n|---|---|\n| 说明 | 这是表外的另一张表 |\n\n"
        roster = tables.roster(other_table + ROSTER)
        self.assertEqual(roster["implementer"], ["sub/qwen@high", "sub/deepseek"])
        self.assertEqual(roster["chores"], ["sub/qwen"])
        for cn, en in zip("低 中 高 很高 最高".split(), "low medium high xhigh max".split()):
            for value in (cn, en):
                self.assertEqual(tables.roster(ROSTER.replace("@高", "@" + value))["implementer"][0],
                                 "sub/qwen@" + en)
        with self.assertRaisesRegex(ValueError, "这还是示例，先生成排班"):
            tables.roster((ROOT / tables.ROSTER).read_text())

    def test_roster_errors(self):
        for value in ("../qwen", "-bad/qwen", "9bad/qwen", "Bad/qwen", "a_/qwen", "a/qwen@快",
                      "a/qwen@高 extra", "sub/DeepSeek", "qwen", "a/b/gpt"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "2-排班.md 第 5 行"):
                tables.roster(ROSTER.replace("sub/Qwen@高", value))
        for text, message in ((ROSTER.replace("| 第一位", "| extra | 第一位"), "第 4 行"),
                              (ROSTER.replace("| sub/Qwen@高", "| 多一列 | sub/Qwen@高"), "第 5 行"),
                              (ROSTER + "| 实现 | | |", "第 10 行"),
                              (ROSTER + "| implementer | | |", "第 10 行"),
                              (ROSTER.replace("体力活", "新岗位"), "第 9 行"),
                              (ROSTER.rsplit("| 体力活", 1)[0], "chores")):
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                tables.roster(text)

    def test_escaped_pipe(self):
        rows = list(tables.tables("| K | V |\n|---|---|\n| A | B\\|C |\n", "test.md", {"k"}))[0][-1]
        self.assertEqual(rows, [(3, ["A", "B|C"])])

    def test_empty_role(self):
        lines = ROSTER.splitlines()
        for index in range(4, 9):
            empty = lines[index].split("|")[1] + "| | |"
            with self.subTest(index=index), self.assertRaisesRegex(ValueError, f"2-排班.md 第 {index+1} 行"):
                tables.roster(ROSTER.replace(lines[index], "|" + empty))

    def test_only_read_real_tables(self):
        for fence in ("```", "~~~"):
            example = fence + "md\n" + RULES + fence + "\n"
            self.assertEqual(tables.rules(example + "Rule | 正文\n\n" + RULES), (4, timedelta(minutes=30)))
            with self.assertRaisesRegex(ValueError, "3-规则.md.*补齐"):
                tables.rules(example + "| Rule | Default |")
        self.assertEqual(tables.rules("```行内``` 说明\n\n" + RULES), (4, timedelta(minutes=30)))

    def test_header_word_used_as_data(self):
        rows = list(tables.tables("| Key | Value |\n|---|---|\n| Key | data |\n", "test.md", {"key"}))[0][-1]
        self.assertEqual(rows, [(3, ["Key", "data"])])

    def test_rules(self):
        self.assertEqual(tables.rules(None), (3, 2 * HOUR))
        self.assertEqual(tables.rules((ROOT / tables.RULES).read_text()), (3, 2 * HOUR))
        for value, minutes in [("30 minutes", 30), ("2 小时", 120), ("1 天", 1440), ("1 minute", 1),
                               ("7 days", 10080), ("3 hours", 180), ("30 分钟", 30)]:
            self.assertEqual(tables.rules(RULES.replace("30 minutes", value)), (4, timedelta(minutes=minutes)))
        for old, new, error in [("4 rounds", "1", "第 3 行"), ("4 rounds", "2.5", "第 3 行"),
                                ("quota wait", "other wait", "补齐"), ("max risky review rounds", "ignored", "补齐"),
                                ("30 minutes", "0 分钟", "第 4 行"), ("30 minutes", "8 days", "第 4 行"),
                                ("30 minutes", "晚点", "第 4 行")]:
            with self.subTest(new=new), self.assertRaisesRegex(ValueError, "3-规则.md.*" + error):
                tables.rules(RULES.replace(old, new))

    def test_danger(self):
        self.assertEqual(tables.danger(DANGER), {"code": {"src/key/"}, "tests": {"tests/**/*.py"}, "person": set()})
        self.assertIn("src/login/", tables.danger((ROOT / tables.RISK).read_text())["code"])
        for bad in ("/etc/test", "src/../test", r"C:\test", "C:/test", r"dir\test", ""):
            with self.assertRaisesRegex(ValueError, "危险文件.md 第 4 行"):
                tables.danger(DANGER.replace("src/key/", bad))
        for pattern, path, expected in [("SrC/*.py", "src/test.PY", True), ("src/*.py", "src/a/b.py", False),
                                        ("src/**/*.py", "SRC/a/b/test.py", True), ("src/**/*.py", "src/a.py", True),
                                        ("src/key/", "src/KEY/a/b", True), ("src/key/", "src/keys/a", False)]:
            self.assertIs(tables.matches(path, [pattern]), expected)

    def test_danger_person_group(self):
        with_cn = DANGER + "\n## 要你自己合并的\n| 文件 | 为什么 |\n|---|---|\n| `deploy/` | 上线 |\n| `**` | 自动上线 |\n"
        self.assertEqual(tables.danger(with_cn)["person"], {"deploy/", "**"})
        with_en = DANGER + "\n## Merge by hand\n| Path | Why |\n|---|---|\n| `deploy/` | release |\n"
        self.assertEqual(tables.danger(with_en)["person"], {"deploy/"})
        self.assertEqual(tables.danger((ROOT / tables.RISK).read_text())["person"], {"deploy/"})
        missing_code = "## Guard tests\n| File | Guards |\n|---|---|\n| `tests/` | t |\n## Merge by hand\n| File | Why |\n|---|---|\n| `deploy/` | d |\n"
        with self.assertRaisesRegex(ValueError, "危险文件.md"):
            tables.danger(missing_code)
        with self.assertRaisesRegex(ValueError, "危险文件.md"):
            tables.danger(DANGER + "\n## 要你自己合并的\n| 文件 | 为什么 |\n|---|---|\n| `../bad` | bad |\n")


class VendorTest(unittest.TestCase):
    def test_resolver(self):
        vendor = resolver("| Model prefix | Vendor |\n|---|---|\n| example | ACME |")
        for model, owner in [("p/CLAUDE-x@max", "anthropic"), ("p/GPT", "openai"), ("o42-new", "openai"),
                             ("codex-v2", "openai"), ("Google/Gemini", "google"), ("deepseek", "deepseek"),
                             ("grok", "xai"), ("qwen", "alibaba"), ("eXaMpLe-v1", "acme")]:
            self.assertEqual(vendor(model), owner)
        for model in ("other", "o", "op", "gpt/unknown"):
            with self.assertRaisesRegex(ValueError, "tables/厂商.md"):
                vendor(model)

    def test_builtin_prefixes(self):
        for prefix in ("claude", "CLA", "cLaUde-new", "o", "O9", "o4-custom", "g"):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "厂商.md 第 3 行"):
                resolver(f"| 型号开头 | 厂商 |\n|---|---|\n| {prefix} | acme |")

    def test_invalid_and_repeated_prefixes(self):
        header = "型号开头 | 厂商\n--- | ---\n"
        for prefix in ("p/name", "abc@high", "two words"):
            with self.subTest(prefix=prefix), self.assertRaisesRegex(ValueError, "厂商.md 第 3 行"):
                resolver(header + prefix + " | acme")
        with self.assertRaisesRegex(ValueError, "厂商.md 第 7 行.*重复"):
            resolver(header + "my | acme\n\n" + header + "MY | other")


class ChooseTest(unittest.TestCase):
    def setUp(self):
        self.vendor = resolver()
        self.roster = tables.roster(ROSTER)

    def pick(self, role="实现", authors=(), risky=False, cooling=None):
        return choose(role, risky, self.roster, set(authors), self.vendor, (cooling or {}).get)

    def test_two_vendors_same_pool(self):
        check_roster(self.roster)
        self.assertEqual(self.pick().candidates, ["sub/qwen@high", "sub/deepseek"])
        self.assertEqual(self.pick(authors=["alibaba"]).candidates, ["sub/qwen@high"])
        self.assertEqual(self.pick("审查", ["alibaba"]).candidates, ["sub/deepseek"])
        self.assertEqual(self.pick("reviewer", ["deepseek"]).candidates, ["sub/qwen"])

    def test_same_vendor_different_pools(self):
        self.roster["reviewer"] = ["a/claude-x", "b/claude-y"]
        self.assertEqual(self.pick("审查", ["anthropic"]).candidates, [])
        for role, review in [("implementer", "reviewer"), ("risky_implementer", "risky_reviewer"), ("chores", "reviewer")]:
            roster = tables.roster(ROSTER)
            roster[role], roster[review] = ["a/claude-x"], ["b/claude-y"]
            with self.assertRaisesRegex(ValueError, role):
                check_roster(roster)

    def test_three_vendors(self):
        self.roster["reviewer"].append("c/claude")
        self.assertEqual(self.pick(authors=["alibaba"], cooling={"c": NOW}).candidates,
                         ["sub/qwen@high", "sub/deepseek"])
        self.assertEqual(self.pick("审查", ["alibaba", "deepseek"]).candidates, ["c/claude"])

    def test_empty_review_row(self):
        self.roster["risky_implementer"] = self.roster["risky_reviewer"] = []
        with self.assertRaisesRegex(ValueError, "2-排班.md 第 8 行"):
            check_roster(self.roster)

    def test_roles_and_cooling(self):
        for role, row in (("实现", "risky_implementer"), ("reviewer", "risky_reviewer")):
            self.assertEqual(self.pick(role, risky=True).candidates, self.roster[row])
        with self.assertRaisesRegex(ValueError, "体力活"):
            self.pick("chores", risky=True)
        self.roster["chores"] = ["a/qwen"]
        self.assertEqual(self.pick("chores", cooling={"a": NOW}).candidates, self.roster["implementer"])
        blocked = self.pick("chores", cooling={"a": NOW + HOUR, "sub": NOW})
        self.assertEqual((blocked.candidates, blocked.earliest), ([], NOW))
        self.assertTrue(any("额度池" in reason for reason in blocked.reasons))
        self.assertEqual(self.pick("chores", ["deepseek"]).candidates, ["sub/deepseek"])
        self.assertEqual(self.pick("reviewer", ["alibaba", "deepseek"], cooling={"sub": NOW}).earliest, None)

    def test_single_vendor_roster_allows_same_company(self):
        single = tables.roster(
            "| 岗位 | 第 1 个 |\n|---|---|\n"
            "| 实现 | claude/claude-opus-5-5@中 |\n"
            "| 危险代码实现 | claude/claude-opus-5-5@高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 |\n"
            "| 体力活 | claude/claude-opus-5-5@中 |\n"
        )
        self.assertTrue(is_single_vendor(single, self.vendor))
        check_roster(single, self.vendor)
        self.assertEqual(choose("实现", False, single, {"anthropic"}, self.vendor, {}.get).candidates,
                         ["claude/claude-opus-5-5@medium"])
        picked = choose("审查", False, single, {"anthropic"}, self.vendor, {}.get)
        self.assertEqual((picked.candidates, picked.fallback), (["claude/claude-opus-5-5@high"], False))

    def test_allow_same_vendor_fallback_rules(self):
        # Refused on write roles.
        with self.assertRaisesRegex(ValueError, "只有审查岗位"):
            choose("实现", False, self.roster, {"alibaba"}, self.vendor, {}.get, allow_same_vendor=True)
        # Refused when another vendor is still healthy.
        with self.assertRaisesRegex(ValueError, "还有另一家可用"):
            choose("审查", False, self.roster, {"alibaba"}, self.vendor, {}.get, allow_same_vendor=True)
        # Allowed when the other vendor is cooling.
        roster = tables.roster(
            "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 | codex/gpt-6.2-astra@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 | claude/claude-opus-5-5@中 |\n"
        )
        self.assertFalse(is_single_vendor(roster, self.vendor))
        fb = choose("审查", False, roster, {"openai"}, self.vendor, {"claude": NOW + HOUR}.get, allow_same_vendor=True)
        self.assertEqual((fb.candidates, fb.fallback), (["codex/gpt-6.2-astra@high"], True))
        # Allowed when the other vendor recently failed (non-quota).
        failed = lambda pool, model: NOW - timedelta(minutes=5) if pool == "claude" else None
        fb2 = choose("审查", False, roster, {"openai"}, self.vendor, {}.get, allow_same_vendor=True, failed=failed)
        self.assertEqual((fb2.candidates, fb2.fallback), (["codex/gpt-6.2-astra@high"], True))
        # Once the failure clears or cooldown expires, fallback is refused again.
        with self.assertRaisesRegex(ValueError, "还有另一家可用"):
            choose("审查", False, roster, {"openai"}, self.vendor, {}.get, allow_same_vendor=True, failed=lambda p, m: None)
        # When ALL vendors are already in authors, fallback MUST be refused (no other vendor was unavailable).
        with self.assertRaisesRegex(ValueError, "所有厂商都已在本分支写过"):
            choose("审查", False, roster, {"openai", "anthropic"}, self.vendor, {}.get, allow_same_vendor=True)
        # M6: In a 3-vendor roster, if candidate #1 recently failed auth and candidate #2 is healthy, normal choose skips to #2.
        three = tables.roster(
            "| 岗位 | 第 1 个 | 第 2 个 | 第 3 个 |\n|---|---|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 | grok/grok-4.7@高 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 | grok/grok-4.7@很高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 | grok/grok-4.7@高 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 | grok/grok-4.7@很高 | codex/gpt-6.2-astra@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 | claude/claude-opus-5-5@中 | grok/grok-4.7@中 |\n"
        )
        picked3 = choose("审查", False, three, {"openai"}, self.vendor, {}.get,
                         failed=lambda p, m: NOW - timedelta(minutes=5) if p == "claude" else None)
        self.assertEqual(picked3.candidates, ["grok/grok-4.7@high"])
        # Researcher having a second vendor means the roster is NOT single-vendor.
        mixed = tables.roster(
            "| 岗位 | 第 1 个 |\n|---|---|\n"
            "| 实现 | claude/claude-opus-5-5@中 |\n"
            "| 危险代码实现 | claude/claude-opus-5-5@高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 |\n"
            "| 体力活 | claude/claude-opus-5-5@中 |\n"
            "| 查资料 | grok/grok-4.7@中 |\n"
        )
        self.assertFalse(is_single_vendor(mixed, self.vendor))
        with self.assertRaisesRegex(ValueError, "没人能审"):
            check_roster(mixed, self.vendor)

    def test_recent_failure_window(self):
        repo_a, repo_b = "a" * 16, "b" * 16
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            row = dict(repo=repo_a, branch="feat", role="reviewer", pool="claude",
                       model="claude-opus-5-5", effort="high", wrote=False)
            # Old auth failure (>30 min) does not count.
            ledger.append(state, row | {"ts": (NOW - timedelta(minutes=45)).isoformat(), "result": "auth"})
            self.assertIsNone(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW))
            # Auth failure in another repo does NOT open this repo's fallback window.
            ledger.append(state, row | {"repo": repo_b, "ts": (NOW - timedelta(minutes=5)).isoformat(), "result": "auth"})
            self.assertIsNone(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW))
            # timeout / error / fail do NOT trigger recent_failure (prevents --timeout 0.01 spoofing).
            for forged in ("timeout", "error", "fail"):
                ledger.append(state, row | {"ts": (NOW - timedelta(minutes=20)).isoformat(), "result": forged})
                self.assertIsNone(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW))
            # Recent auth failure in this repo counts.
            ts_fail = NOW - timedelta(minutes=10)
            ledger.append(state, row | {"ts": ts_fail.isoformat(), "result": "auth"})
            self.assertEqual(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW), ts_fail)
            # M1: A subsequent neutral result (timeout/quota) does NOT clear a prior valid auth failure.
            ledger.append(state, row | {"ts": (NOW - timedelta(minutes=6)).isoformat(), "result": "timeout"})
            self.assertEqual(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW), ts_fail)
            ledger.append(state, row | {"ts": (NOW - timedelta(minutes=5)).isoformat(), "result": "quota"})
            self.assertEqual(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW), ts_fail)
            # M1: Future timestamp is ignored.
            ledger.append(state, row | {"ts": (NOW + timedelta(minutes=10)).isoformat(), "result": "auth"})
            self.assertEqual(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW), ts_fail)
            # M1: Concurrent completion order: an ok that started earlier but finished AFTER the auth clears the failure.
            ledger.append(state, row | {"ts": (NOW - timedelta(minutes=12)).isoformat(),
                                        "finished_ts": (NOW - timedelta(minutes=2)).isoformat(), "result": "ok"})
            self.assertIsNone(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW))
            # not_included counts; a newer ok clears it.
            ts_ni = NOW - timedelta(minutes=4)
            ledger.append(state, row | {"ts": ts_ni.isoformat(), "finished_ts": (NOW - timedelta(minutes=1)).isoformat(), "result": "not_included"})
            self.assertEqual(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW), NOW - timedelta(minutes=1))
            ledger.append(state, row | {"ts": (NOW - timedelta(seconds=30)).isoformat(), "result": "ok"})
            self.assertIsNone(ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW))
            # Corrupt line raises ValueError consistently with records().
            with (state / "usage.jsonl").open("a", encoding="utf-8") as f:
                f.write("{corrupt\n")
            with self.assertRaisesRegex(ValueError, "记录损坏"):
                ledger.recent_failure(state, repo_a, "claude", "claude-opus-5-5", NOW)

    def test_spec_approve_is_atomic(self):
        from unittest.mock import patch
        from crew import spec as crew_spec
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            with patch.object(crew_spec.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    crew_spec.approve(state, "0" * 16, "plan", mode="single:anthropic")
            # Failed write must NOT leave behind an empty file that looks like a cross-vendor approval.
            self.assertFalse(crew_spec.approved(state, "0" * 16, "plan"))
            crew_spec.approve(state, "0" * 16, "plan", mode="single:anthropic")
            self.assertFalse(crew_spec.approved(state, "0" * 16, "plan"))
            self.assertTrue(crew_spec.approved(state, "0" * 16, "plan", single_vendor="anthropic"))

    def test_custom_vendors_supports_english_header(self):
        from unittest.mock import Mock
        from crew import choose as crew_choose, make_roster
        subs = "| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n| ChatGPT 包月 | |\n"
        initial, _ = make_roster.make(subs, "", None, "2026-12-07")
        edited = "\n".join("| 体力活 | mine/kimi | |" if s.startswith("| 体力活 |") else s for s in initial.splitlines())
        for header in ("型号开头 | 厂商", "model prefix | vendor"):
            mapping = header + "\n---|---\nkimi | moonshot\n"
            text, _ = make_roster.make(subs, edited, mapping, "2026-12-07")
            repo = Mock()
            repo.file_at.side_effect = lambda ref, p: {tables.VENDORS: mapping, make_roster.SUBSCRIPTIONS: subs}.get(p)
            v = resolver(mapping)
            self.assertEqual(crew_choose.roster_consistency(repo, "main", tables.roster(text, v), v), (False, None))


class DiagnosticTest(unittest.TestCase):
    def test_cli_and_json_errors(self):
        for kind, messages in [
            ("quota", ['{"statusCode": 429}', "rate_limit_error", "You have hit your limit", "Error (429)", "429: limit", "(429)"]),
            ("auth", ['{"errorCode": 401}', '{"code": "invalid_api_key"}', "authentication_error", "Error (401)", "(401)"]),
        ]:
            for message in messages:
                with self.subTest(message=message):
                    self.assertEqual(classify(message), kind)

    def test_classify(self):
        for text in ("429", "HTTP/1.1 429", "Error: 429", "RATE LIMIT", "usage limit", "5-hour limit reached",
                     "You've hit your limit", "session limit", "余额不足", "额度已用完", "quota exceeded",
                     "RESOURCE_EXHAUSTED", "resource exhausted", "insufficient balance", "Arrearage"):
            with self.subTest(text=text):
                self.assertEqual(classify(text), "quota")
        for text in ("401", "status code: 401", "Unauthorized", "not logged in", "Please run /login", "token expired",
                     "Your account is on hold and can't use Claude Code"):
            self.assertEqual(classify(text), "auth")
        for text in ("test_auth", "auth.py:429", "file.py:401", "file.py:429:10", "line 401", "got 429 samples", "  429 | assert valid", " 401 tests passed"):
            self.assertIsNone(classify(text))
        self.assertEqual(classify("429: not included in your monthly usage plan"), "not_included")
        self.assertEqual(classify("not included in your current plan"), "not_included")

    def test_cooldown_end(self):
        local = timezone(timedelta(hours=8))
        epoch = int((NOW + HOUR).timestamp())
        for message, seconds in [
            ("resets at 2026-12-07T05:00:00Z", 3600), ("reset_at: 2026-12-07T13:00:00+08:00", 3600),
            ("resets at 2026-12-07 13:00", 3600), (f"resets at {epoch}", 3600), (f"resets at {epoch*1000}", 3600),
            ("try again at 3:15 PM", 11700), ("resets 3pm", 10800), ("resets 2am", 14*3600),
            ("resets at Dec 9, 2026 3:15 PM", 2*86400+11700), ("try again in 2 hours 13 minutes", 7980),
            ('{"reset_at":"2026-12-07T05:00:00Z"}', 3600),
            ("2026-12-07T04:00:00Z limit reached; try again in 13 minutes", 780), ("retry after 30s", 60), ("retry-after: 30", 60), ("retry-after: 61", 61), ("retry after 23 bananas", 18000), ("4d 2h 5m", 353100),
            ("2 小时后重试", 7200), ("13 分钟后重试", 780), ("retry after 7 days", 604800),
            ("try again at 12:00 PM", 120), ("try again at 11:46 AM", 120), ("try again at 11:44 AM", 86400 - 16 * 60),
            ("try again in 7d 1s", 18000), ("resets at 2026-12-06T20:20Z", 18000), ("稍后再试", 18000),
            ("resets at Dec 45, 2026 3:15 PM", 18000), ("try again at 77:00", 18000)]:
            with self.subTest(message=message):
                self.assertEqual(cooldown_end(message, NOW, 5 * HOUR, local), NOW + timedelta(seconds=seconds))
        midnight = NOW.replace(hour=16, minute=5)  # 00:05 here
        self.assertEqual(cooldown_end("try again at 11:55 PM", midnight, HOUR, local), midnight + timedelta(minutes=2))

    def test_what_the_tools_really_say(self):
        local = timezone(timedelta(hours=-7))  # the named zone counts, not this computer's
        for message, seconds in [
            ("You've hit your limit · resets 3pm (Asia/Shanghai)", 3 * 3600),
            ("resets 1pm (America/Argentina/Buenos_Aires)", 12 * 3600),
            ("resets Dec 9, 3pm (Asia/Shanghai)", 2 * 86400 + 3 * 3600),
            ("resets 3pm (Mars/Base)", 18000),
            ("Your quota will reset after 1h30m5s.", 5405), ("resets in 1h30m", 5400), ("(resets in 15m)", 900),
            ("try again in 5 minutes, or upgrade", 300), ("resets in 15m，请稍候", 900), ("resets in 3min later", 18000),
        ]:
            with self.subTest(message=message):
                self.assertEqual(cooldown_end(message, NOW, 5 * HOUR, local), NOW + timedelta(seconds=seconds))
        december = NOW.replace(day=30)
        self.assertEqual(cooldown_end("resets Jan 2 at 3pm (UTC)", december, HOUR, local),
                         december.replace(year=2027, month=1, day=2, hour=15))

    def test_recovery_diagnostics(self):
        for message, seconds in [
            ("wait until clear. Resets at 2026-12-07T05:00:00Z", 3600),
            ("HTTP 429\nRetry-After: 120\nX-Request-Id: abc", 120), ('{"retry_after": 120, "msg": "limit"}', 120),
            ("resets 3pm (UTC)", 11*3600), ("resets 03:15 GMT", 23*3600+900),
            ("try again at 3:15:09 PM", 11709), ("resets on Dec 9, 3:15 PM", 2*86400+11700),
            ("12:30 Rate limit, 5 分钟后重试", 300), ("12:30 Rate limit", 18000),
            ("2026-12-07T05:00:00Z Rate limit", 18000), ("resets 3pm PST", 18000),
            ("try again in about 2 hours and 13 minutes", 7980), ("retry in ~2 hours, 13 minutes", 7980),
            ("1 小时 30 分钟后重试", 5400),
            ("resets at 77:00. Retry in 13 minutes", 780), ("try again in 3:15", 18000),
            ('{"reset_at": ' + str(int((NOW + HOUR).timestamp())) + ', "msg": "limit"}', 3600),
            ("1.3 小时后重试", 18000), ("Retry after 1,800 seconds", 18000), ("Retry-After: 1,200", 18000),
            ('{"retry_after": 120,"msg": "limit"}', 120),
        ]:
            with self.subTest(message=message):
                self.assertEqual(cooldown_end(message, NOW, 5 * HOUR, timezone(8 * HOUR)), NOW + timedelta(seconds=seconds))


class LedgerTest(unittest.TestCase):
    def test_cooldown(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "ai-crew"
            ledger.set_cooldown(state, "p", NOW + HOUR)
            ledger.set_cooldown(state, "p", NOW + 2 * HOUR)
            path = state / "cooldown/p"
            self.assertEqual([p.stat().st_mode & 0o777 for p in (state, path.parent, path)], [0o700, 0o700, 0o600])
            self.assertEqual(ledger.cooling(state, "p", NOW), NOW + 2 * HOUR)
            with self.assertRaisesRegex(ValueError, "时区"):
                ledger.cooling(state, "p", NOW.replace(tzinfo=None))
            self.assertIsNone(ledger.cooling(state, "p", NOW + 2 * HOUR))
            self.assertIsNone(ledger.cooling(state, "other", NOW))
            for bad in (b"bad", b"2026-12-08", b"\xff"):
                path.write_bytes(bad)
                with redirect_stderr(io.StringIO()) as err:
                    self.assertIsNone(ledger.cooling(state, "p", NOW))
                self.assertIn("损坏", err.getvalue())
            with self.assertRaisesRegex(ValueError, "额度池"):
                ledger.set_cooldown(state, "../other", NOW)

    def test_append_and_bad_records(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp) / "ai-crew"
            row = dict(repo="1234567890abcdef", branch="task", ts=NOW.isoformat(), role="chores", pool="p",
                       model="qwen", result="ok", wrote=True)
            ledger.append(state, row)
            path = state / "usage.jsonl"
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            path.write_bytes(path.read_bytes().rstrip())
            ledger.append(state, {**row, "wrote": False})
            self.assertEqual([r["wrote"] for _, r in ledger.records(state, row["repo"], row["branch"])], [True, False])
            for bad in (b'{', b'null', b'[]', b'{"branch":"task","repo":"1234567890abcdef","wrote":"no"}', b'\xff'):
                path.write_bytes(b'{"repo":"another","branch":"main"}\n' + bad)
                with self.assertRaisesRegex(ValueError, "usage.jsonl 第 2 行"):
                    list(ledger.records(state, row["repo"], row["branch"]))
