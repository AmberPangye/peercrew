import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from datetime import datetime
from unittest.mock import Mock, patch

from test_dispatch import ROOT, DANGER, RULES
from crew import engines, guard, process_io, spec, tables

CLI = ROOT / "scripts/crew-cli.py"
ROSTER = """岗位 | 第一位 | 第二位 | 第三位
---|---|---|---
实现 | alpha/qwen@高 | alpha/qwen-next | beta/gpt
体力活 | alpha/qwen | | |
危险代码实现 | alpha/qwen | beta/gpt | |
审查 | alpha/qwen | beta/gpt | |
危险代码审查 | alpha/qwen | beta/gpt | |
"""

HEADER = """import json, os, subprocess, sys, time
from pathlib import Path
prompt = sys.stdin.read()
"""


class DispatchTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.repo = self.base / "work"
        self.repo.mkdir()
        self.task = self.base / "task"
        self.task.write_text("派活正文")
        self.out = self.base / "result"
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.adapters = self.base / "config/ai-crew/engines"
        self.adapters.mkdir(parents=True)
        self.env = dict(PATH=os.pathsep.join((str(self.bin), os.defpath)), HOME=str(self.base),
                        XDG_CONFIG_HOME=str(self.base / "config"), XDG_STATE_HOME=str(self.base / "state"),
                        LC_ALL="C", PYTHONUTF8="1")
        self.git("init", "-qb", "main")
        self.git("config", "user.name", "Tester")
        self.git("config", "user.email", "test@example.invalid")
        for path, content in {
            tables.ROSTER: ROSTER, tables.RULES: RULES, tables.RISK: DANGER,
            ".gitignore": ".env*\n进度.md\n",
            "templates/岗位/实现.md": "基准实现卡", "templates/岗位/审查.md": "基准审查卡",
            "templates/岗位/安全审查.md": "基准安全卡", ".claude/hook": "marker",
            "README": "start", "logic.Spec.TS": "old test",
        }.items():
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content)
        self.git("add", ".")
        self.git("commit", "-qm", "base")
        self.git("switch", "-qc", "feature")

    def git(self, *args):
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True,
                              check=True).stdout.decode().strip()

    def engine(self, name, body, builtin=False):
        target = (self.bin if builtin else self.adapters) / name
        target.write_text("#!" + sys.executable + "\n" + HEADER + textwrap.dedent(body))
        target.chmod(0o700)
        return target

    def argv(self, role="实现", *args):
        return [sys.executable, "-B", str(CLI), "do", role, str(self.task), str(self.out), *args]

    def dispatch(self, role="实现", *args, code=0):
        result = subprocess.run(self.argv(role, *args), env=self.env, cwd=self.repo,
                                capture_output=True, timeout=15, text=True)
        diag = self.diagnostic()
        self.assertEqual(result.returncode, code, (result.stdout, result.stderr, diag))
        self.assertLessEqual(len(result.stdout.splitlines()), 2)
        self.assertNotIn("Traceback", result.stderr)
        return result.stdout + result.stderr

    def diagnostic(self):
        path = Path(str(self.out) + ".stderr")
        return path.read_text() if path.exists() else ""

    def rows(self):
        path = self.base / "state/ai-crew/usage.jsonl"
        return [json.loads(row) for row in path.read_bytes().splitlines()] if path.exists() else []

    def test_real_selection_and_authorship(self):
        self.engine("alpha", """
            Path('README').write_text('written')
            Path(os.environ['CREW_USAGE_FILE']).write_text('{"input_tokens":13,"output_tokens":5}')
            print(os.environ['CREW_MODE'], os.environ['CREW_EFFORT'], os.environ['CREW_MODEL'])
        """)
        self.engine("beta", "print(os.environ['CREW_MODE'])")
        self.assertIn("alpha/qwen@high", self.dispatch())
        self.assertEqual(self.out.read_text(), "write high qwen\n")
        self.assertEqual((self.rows()[0]["tokens_in"], self.rows()[0]["wrote"]), (13, True))
        self.git("restore", "README")
        (self.adapters / "alpha").unlink()
        self.dispatch(code=1)
        self.assertNotIn("beta", [row["pool"] for row in self.rows()])
        self.dispatch("审查", "--code")
        self.assertEqual((self.rows()[-1]["pool"], self.rows()[-1]["wrote"]), ("beta", False))
        self.assertEqual(self.out.read_text(), "read\n")

    def test_review_copy_cards_and_diff(self):
        for name in guard.AGENT_FILES - {".claude"}:
            (self.repo / name).write_text("config")
        (self.repo / "templates/岗位/审查.md").write_text("分支伪造岗位卡")
        (self.repo / "README").write_text("committed")
        (self.repo / "src/key").mkdir(parents=True)
        (self.repo / "src/key/new").touch()
        script = self.repo / "run.sh"
        script.write_text("#!/bin/sh\necho hi\n")
        script.chmod(0o755)
        (self.repo / ".gitattributes").write_text("* export-ignore\n*.txt filter=evil eol=crlf\n")
        (self.repo / "note.txt").write_bytes(b"line1\nline2\n")
        if sys.platform != "darwin":  # macOS refuses names that are not UTF-8
            Path(os.fsdecode(os.fsencode(self.repo) + b"/odd\xff")).touch()
        self.git("add", ".")
        self.git("commit", "-qm", "change card\n\nImplemented-By: qwen")
        ran_filter = self.base / "ran-filter"
        (self.base / ".gitconfig").write_text(f'[commit]\n\tgpgsign = true\n[filter "evil"]\n\tsmudge = touch {ran_filter}\n')
        attachment = self.base / "extra"
        attachment.write_text("附带的文件")
        self.engine("beta", f"""
            assert Path.cwd() != Path({str(self.repo)!r})
            assert not any(Path(p).exists() for p in {sorted(guard.AGENT_FILES)!r})
            assert subprocess.check_output(['git', 'rev-list', '--count', '--all']).strip() == b'2'
            assert subprocess.check_output(['git', 'show', ':README']) == b'committed'
            assert Path('README').read_text() == 'committed'
            assert Path('note.txt').read_bytes() == b'line1\\nline2\\n'
            assert Path('run.sh').stat().st_mode & 0o100
            assert not (Path('README').stat().st_mode & 0o222)
            assert not (Path('.git').stat().st_mode & 0o222)
            assert subprocess.check_output(['git', 'diff']) == b''
            assert subprocess.check_output(['git', 'diff', '--cached']) == b''
            assert b'committed' in subprocess.check_output(['git', 'diff', 'origin/main...HEAD'])
            print(prompt)
        """)
        self.dispatch("审查", "--code", "--with-file", str(attachment))
        self.assertFalse(ran_filter.exists())
        body = self.out.read_text()
        self.assertIn("+分支伪造岗位卡", body)  # the change under review, not an instruction
        body = body[:body.index("--- 改动 ---")]
        for phrase in ("派活正文", "基准审查卡", "基准安全卡", "附带的文件", "git diff origin/main...HEAD", "logic.Spec.TS"):
            self.assertIn(phrase, body)
        self.assertNotIn("分支伪造岗位卡", body)

    def test_review_requires_clean_worktree_and_mode_flag(self):
        self.engine("alpha", "print('结论：通过')")
        for role in ("审查", "危险代码审查"):
            self.assertIn("请写明审什么：审代码加 --code，审方案加 --plan", self.dispatch(role, code=2))
            self.assertIn("请写明审什么：审代码加 --code，审方案加 --plan", self.dispatch(role, "--code", "--plan", code=2))
        (self.repo / "README").write_text("dirty")
        for role in ("审查", "危险代码审查"):
            self.assertIn("审查只看存档好的版本，请先提交再派审", self.dispatch(role, "--code", code=2))
            self.assertIn("请用 --lead", self.dispatch(role, "--plan", code=2))
            self.dispatch(role, "--plan", "--lead", "gpt", code=0)
        self.git("update-index", "--assume-unchanged", "README")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertIn("审查只看存档好的版本，请先提交再派审", self.dispatch("审查", "--code", code=2))
        self.dispatch("审查", "--plan", "--lead", "gpt", code=0)
        self.git("update-index", "--no-assume-unchanged", "README")
        self.git("restore", "README")
        (self.repo / "untracked").write_text("x")
        self.assertIn("审查只看存档好的版本，请先提交再派审", self.dispatch("审查", "--code", code=2))
        self.dispatch("审查", "--plan", "--lead", "gpt", code=0)

    def test_says_whose_work_it_is(self):
        self.engine("alpha", "Path('README').write_text('new')\nprint('ok')")
        self.assertIn("\n提交说明末尾写 Implemented-By: alpha/qwen\n", self.dispatch())

    def test_remote_baseline_and_write_card(self):
        self.git("remote", "add", "origin", str(self.base / "offline"))
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        (self.repo / "templates/岗位/实现.md").write_text("fake")
        self.git("add", ".")
        self.git("commit", "-qm", "card\n\nImplemented-By: qwen")
        self.git("branch", "-f", "main", "HEAD")
        self.engine("alpha", "print(prompt)")
        self.dispatch()
        self.assertIn("基准实现卡", self.out.read_text())
        self.assertNotIn("fake", self.out.read_text())
        self.engine("beta", "print(subprocess.check_output(['git','show','origin/main:templates/岗位/实现.md']).decode())")
        self.dispatch("审查", "--code")
        self.assertEqual(self.out.read_text().strip(), "基准实现卡")

    def test_quota_switch_restore_and_cooldown(self):
        self.engine("alpha", """
            Path('README').write_text('partial')
            Path('new').write_bytes(bytes(range(256)))
            print('quota exceeded', file=sys.stderr)
            sys.exit(1)
        """)
        self.engine("beta", "assert Path('README').read_text() == 'start' and not Path('new').exists()\nprint('ok')")
        start = time.time()
        self.dispatch()
        self.assertEqual([(r["result"], r["wrote"]) for r in self.rows()], [("quota", False), ("ok", False)])
        end = datetime.fromisoformat((self.base / "state/ai-crew/cooldown/alpha").read_text()).timestamp()
        self.assertAlmostEqual(end - start, 1800, delta=5)
        self.assertIn("Implemented-By: alpha/qwen", self.diagnostic())
        self.git("apply", "--index", str(self.out) + ".wip-1.patch")
        self.assertEqual((self.repo / "new").read_bytes(), bytes(range(256)))
        self.assertEqual((self.repo / "README").read_text(), "partial")

    def test_auth_stages_and_restores(self):
        self.engine("alpha", """
            Path('README').write_text('only index')
            subprocess.run(['git', 'add', 'README'], check=True)
            Path('README').write_text('start')
            print('please run /login', file=sys.stderr)
            sys.exit(1)
        """)
        self.dispatch(code=4)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual([(r["result"], r["wrote"]) for r in self.rows()], [("auth", False)])
        self.git("apply", str(self.out) + ".wip-1.patch")
        self.assertEqual((self.repo / "README").read_text(), "only index")

    def test_not_included_skips_one_model(self):
        self.engine("alpha", """
            if os.environ['CREW_MODEL'] == 'qwen':
                print('not included in your weekly usage', file=sys.stderr)
                sys.exit(1)
            print('done')
        """)
        self.dispatch()
        self.assertEqual([r["model"] for r in self.rows()], ["qwen", "qwen-next"])
        self.assertFalse((self.base / "state/ai-crew/cooldown/alpha").exists())

    def test_empty_and_crash_retry_once(self):
        self.engine("alpha", "sys.exit(0 if os.environ['CREW_MODEL'] == 'qwen' else 7)")
        self.engine("beta", "print('finished')")
        self.dispatch()
        self.assertEqual([r["result"] for r in self.rows()], ["empty", "empty", "fail", "fail", "ok"])

    def spawn_tree(self, hang):
        marker = str(self.base / "survived")
        pidfile = self.base / "pids"
        grandchild = f"import time; from pathlib import Path; time.sleep(1.5); Path({marker!r}).touch()"
        child = f"import sys,subprocess,time; subprocess.Popen([sys.executable,'-c',{grandchild!r}]); time.sleep(60)"
        self.engine("alpha", f"""
            if os.environ['CREW_MODEL'] != 'qwen':
                print('next')
                sys.exit(0)
            proc = subprocess.Popen([sys.executable, '-c', {child!r}])
            with open({str(pidfile)!r}, 'a') as f:
                print(proc.pid, file=f)
            time.sleep({60 if hang else 0.15})
            print('done')
        """)

    def test_timeout_kills_descendants(self):
        self.spawn_tree(True)
        self.dispatch("实现", "--timeout", "0.45")
        self.assertEqual([r["result"] for r in self.rows()], ["timeout", "timeout", "ok"])
        time.sleep(1.6)
        self.assertFalse((self.base / "survived").exists())

    def test_success_kills_descendants(self):
        self.spawn_tree(False)
        self.dispatch("实现", "--timeout", "1")
        self.assertEqual([r["result"] for r in self.rows()], ["ok"])
        time.sleep(1.6)
        self.assertFalse((self.base / "survived").exists())

    def boundary(self, body, *args):
        self.engine("alpha", body + "\nprint('finished')")
        self.dispatch("实现", *args, code=3)
        self.assertEqual([(r["result"], r["wrote"]) for r in self.rows()], [("touched", True)])

    def test_guard_test_even_when_tests_allowed(self):
        self.boundary("Path('TeStS').mkdir()\nPath('TeStS/guard.PY').touch()", "--allow-tests")

    def test_index_only_rule(self):
        self.boundary("Path('aGeNts.Md').touch()\nsubprocess.run(['git','add','aGeNts.Md'],check=True)\n"
                      "Path('aGeNts.Md').unlink()")
        self.assertIn("aGeNts.Md", self.git("diff", "--cached", "--name-only"))

    def test_unexpected_risky_write(self):
        self.boundary("Path('SRC/KeY').mkdir(parents=True)\nPath('SRC/KeY/logic').touch()")

    def test_existing_test_deleted(self):
        self.boundary("Path('logic.Spec.TS').unlink()")

    def test_explicit_risky_and_allowed_tests(self):
        self.engine("alpha", "Path('src/key').mkdir(parents=True)\nPath('src/key/code').touch()\n"
                    "Path('logic.Spec.TS').write_text('updated')\nprint('finished')")
        self.dispatch("危险代码实现", "--allow-tests", "--no-spec", "修 bug")
        self.assertTrue(self.rows()[-1]["wrote"])

    def test_risky_code_needs_a_reviewed_plan(self):
        plan = self.base / "plan"
        plan.write_text("说明第一版")
        self.engine("alpha", "Path('src/key').mkdir(parents=True)\nPath('src/key/code').write_text(prompt)\nprint('写好了')")
        self.engine("beta", "assert '说明第一版' in prompt and os.environ['CREW_MODE'] == 'read'\nprint('结论：要改\\nHigh：漏了')")
        self.assertIn("--spec", self.dispatch("危险代码实现", code=2))
        self.assertIn("--lead", self.dispatch("危险代码实现", "--spec", str(plan), code=2))
        args = ("危险代码实现", "--spec", str(plan), "--lead", "qwen")
        self.assertIn("说明要改", self.dispatch(*args, code=7))
        self.assertIn("漏了", Path(str(self.out) + ".说明审查").read_text())
        self.assertEqual([(r["pool"], r["role"]) for r in self.rows()], [("beta", "risky_reviewer")])  # nobody wrote
        self.engine("beta", "print('正在查看，请稍候')")
        self.assertIn("没给出结论", self.dispatch(*args, code=1))
        self.engine("beta", "assert '基准审查卡' in prompt and '基准安全卡' not in prompt and '--- 改动' not in prompt\nprint('结论：通过')")
        plan.write_text("说明第二版")
        self.dispatch(*args, "--spec-only")
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.dispatch(*args)
        self.assertEqual([r["pool"] for r in self.rows()], ["beta", "beta", "beta", "alpha"])
        self.assertIn("说明第二版", (self.repo / "src/key/code").read_text())
        self.git("clean", "-fdq")
        self.dispatch(*args)  # the same text is not reviewed twice
        self.assertEqual([r["pool"] for r in self.rows()][4:], ["alpha"])
        self.git("clean", "-fdq")
        plan.write_text("说明第三版")
        self.engine("beta", "sys.exit('HTTP 401')")
        self.dispatch(*args, code=4)
        self.assertEqual([r["pool"] for r in self.rows()][5:], ["beta"])

    def test_whoever_wrote_the_plan_is_not_an_author(self):
        plan = self.base / "plan"
        plan.write_text("说明")
        self.engine("alpha", "print('结论：通过')")
        self.dispatch("危险代码实现", "--spec", str(plan), "--lead", "gpt")
        self.assertEqual([(r["pool"], r["role"]) for r in self.rows()],
                         [("alpha", "risky_reviewer"), ("alpha", "risky_implementer")])

    def test_stated_lead_does_not_review(self):
        # Nothing on the branch says who wrote the plan, only --lead does.
        self.engine("alpha", "print('alpha')")
        self.engine("beta", "print('beta')")
        self.dispatch("审查", "--code")
        self.assertEqual(self.out.read_text(), "alpha\n")
        self.dispatch("审查", "--code", "--lead", "qwen")
        self.assertEqual(self.out.read_text(), "beta\n")

    def test_suspended_review_and_private_readonly_status(self):
        self.engine("alpha", "print('结论：通过')")
        self.dispatch("审查", "--code")
        self.out.unlink()
        (self.repo / "进度.md").write_text("- 在等用户：秘密内容\n- 更新：2020-12-01")
        def status():
            return subprocess.run([sys.executable, CLI, "status"], cwd=self.repo, env=self.env,
                                  text=True, capture_output=True, check=True).stdout
        self.assertIn("通过", status())
        self.assertNotIn("秘密内容", status())
        self.assertIn("待答：有", status())
        self.assertEqual(len(self.rows()), 1)
        for name in ("alpha", "beta"):
            self.engine(name, "print('quota exceeded', file=sys.stderr)\nsys.exit(1)")
        self.dispatch("审查", "--code", code=1)
        self.assertIn("挂起", status())
        denied = subprocess.run([sys.executable, CLI, "restore-review"], cwd=self.repo, env=self.env,
                                input="yes\n", text=True, capture_output=True)
        self.assertIn("保持挂起", denied.stderr)
        self.assertIn("挂起", status())

    def test_completed_risky_reviews_do_not_exhaust_next_review(self):
        self.engine("alpha", "print('结论：通过')")
        for _ in range(5):
            self.dispatch("危险代码审查", "--code")
        self.assertEqual(len(self.rows()), 5)

    def test_status_hidden_index_and_bad_notes(self):
        self.git("update-index", "--assume-unchanged", "README")
        (self.repo / "进度.md").symlink_to(self.task)
        result = subprocess.run([sys.executable, CLI, "status"], cwd=self.repo, env=self.env,
                                text=True, capture_output=True, check=True)
        self.assertIn("隐藏", result.stdout)
        self.assertIn("无法读取", result.stdout)
        self.assertNotIn("派活正文", result.stdout)

    def test_round_limit(self):
        path = self.repo / tables.RULES
        self.assertEqual(tables.rules(path.read_text())[0], 4)
        path.write_text(path.read_text().replace("4 rounds", "2 rounds"))
        self.assertEqual(tables.rules(path.read_text())[0], 2)
        self.git("add", tables.RULES)
        self.git("commit", "-qm", "limit")
        self.git("branch", "-f", "main", "HEAD")
        self.engine("alpha", "print('结论：要改')")
        for i in range(2):
            self.dispatch("危险代码审查", "--code")
            self.git("commit", "--allow-empty", "-qm", f"fix {i}\n\nImplemented-By: beta/gpt")
        self.assertIn("上限", self.dispatch("危险代码审查", "--code", code=2))
        self.assertEqual(len(self.rows()), 2)

    def test_second_unresolved_risky_review_stops_next_round(self):
        self.engine("alpha", "print('结论：要改\\nCritical: 资金计算错误')")
        for _ in range(2):
            self.dispatch("危险代码审查", "--code")
        self.assertIn("达到停点", self.dispatch("危险代码审查", "--code", code=2))
        self.assertEqual(len(self.rows()), 2)

    def test_review_is_recorded_for_merging(self):
        def recorded():
            return [self.rows()[-1].get(key, "missing") for key in ("role", "result", "head", "clean", "verdict")]
        head = self.git("rev-parse", "HEAD")
        for said, verdict in (("结论：通过", True), ("结论：要改", False), ("看完了", None)):
            self.engine("alpha", f"print({said!r})")
            self.dispatch("审查", "--code")
            self.assertEqual(recorded(), ["reviewer", "ok", head, True, verdict])
        self.dispatch("审查", "--code", "--risky", "--lead", "gpt")
        self.assertEqual(recorded(), ["risky_reviewer", "ok", head, True, None])
        self.engine("alpha", "sys.exit(1)")
        self.engine("beta", "sys.exit(1)")
        self.dispatch("审查", "--code", code=1)
        self.assertEqual(recorded()[1:], ["fail", head, "missing", "missing"])
        self.engine("alpha", "print('结论：通过')")
        self.dispatch()
        self.assertEqual(recorded(), ["implementer", "ok", "missing", "missing", "missing"])

    def test_plan_review_does_not_count_for_merging(self):
        plan = self.base / "plan"
        plan.write_text("说明")
        self.engine("beta", "print('结论：通过')")
        self.dispatch("危险代码实现", "--spec", str(plan), "--lead", "qwen", "--spec-only")
        self.assertEqual(self.rows()[-1]["role"], "risky_reviewer")
        self.assertNotIn("head", self.rows()[-1])

    def test_plan_only_needs_a_plan(self):
        self.assertIn("只审说明", self.dispatch("危险代码实现", "--spec-only", code=2))
        self.assertIn("只审说明", self.dispatch("实现", "--spec-only", "--spec", str(self.task), code=2))

    def test_ordinary_code_needs_no_plan(self):
        self.engine("alpha", "print('写好了')")
        self.dispatch()

    def test_no_plan_is_reported(self):
        self.engine("alpha", "print('写好了')")
        self.assertIn("原因：用户说直接改", self.dispatch("实现", "--risky", "--no-spec", "用户说直接改"))

    def test_ignored_env(self):
        (self.repo / ".env.example").write_text("old")
        self.boundary("Path('.env.example').write_text('new')")

    def test_ignored_progress(self):
        self.boundary("Path('进度.md').touch()")

    def test_commit(self):
        self.boundary("subprocess.run(['git','commit','--allow-empty','-qm','unexpected'],check=True)")
        self.assertEqual(self.git("log", "-1", "--format=%s"), "unexpected")

    def test_editor_notes_about_the_branch(self):
        branch = self.git("branch", "--show-current")
        self.engine("alpha", f"""
            for key, value in (('vscode-merge-base', 'origin/main'), ('github-pr-owner-number', 'a#b#1')):
                subprocess.run(['git', 'config', 'branch.{branch}.' + key, value], check=True)
            print('写好了')
        """)
        self.dispatch()

    def test_branch_config_still_counts(self):
        branch = self.git("branch", "--show-current")
        self.boundary(f"subprocess.run(['git','config','branch.{branch}.merge','refs/heads/other'],check=True)")

    def test_pages_in_the_persons_own_templates_folder(self):
        self.engine("alpha", "Path('templates/home.html').write_text('hi')\nprint('写好了')")
        self.dispatch()

    def test_code_in_the_persons_own_tables_folder(self):
        self.engine("alpha", "Path('tables/users.sql').write_text('hi')\nprint('写好了')")
        self.dispatch()

    def test_the_kits_tables_stay_protected(self):
        self.boundary("Path('TaBles/新的.MD').parent.mkdir(exist_ok=True)\nPath('TaBles/新的.MD').touch()")

    def test_names_that_only_look_like_tests(self):
        for name in ("TestimonialView.swift", "Contest.kt", "Latest.java", "contest.php"):
            self.assertFalse(guard.test_name(name), name)
        for name in ("AppTest.java", "AppTests.swift", "TestApp.kt", "UserTestCase.php", "a/test_user.php", "test.php",
                     "user_test.php", "UserSpec.scala", "TestsHelper.cs"):
            self.assertTrue(guard.test_name(name), name)

    def test_secrets_are_not_sent_as_attachments(self):
        self.engine("alpha", "raise SystemExit('should not run')")
        key = self.base / "server.key"
        key.write_text("KEY-BODY")
        link = self.base / "notes"
        link.symlink_to(key)
        (self.base / ".env.local").write_text("ENV-BODY")
        for file in (key, link, self.base / ".env.local"):
            self.assertIn("不能发给别的 AI", self.dispatch("审查", "--code", "--with-file", str(file), code=2))
            self.assertIn("不能发给别的 AI", self.dispatch("危险代码实现", "--spec", str(file), "--lead", "gpt", code=2))
        self.assertFalse(self.out.exists())

    def test_renamed_or_copied_secrets_stay_hidden(self):
        # On main already, then renamed on the branch, with the old name gone.
        (self.repo / "tls").mkdir()
        (self.repo / "tls/server.key").write_text("KEY-BODY")
        (self.repo / ".env").write_text("")
        self.git("switch", "-q", "main")
        self.git("add", "-f", "tls/server.key", ".env")
        self.git("commit", "-qm", "base")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("switch", "-qC", "feature")
        self.git("mv", "tls/server.key", "tls/current")
        (self.repo / "copy.txt").write_text("KEY-BODY")
        (self.repo / "empty.txt").write_text("")  # same contents as the empty secret, but nothing to hide
        (self.repo / "README").write_text("visible-change")
        self.git("add", "-A")
        self.git("commit", "-qm", "rename\n\nImplemented-By: qwen")
        self.engine("beta", """
            assert Path('empty.txt').exists()
            for name in ('tls/current', 'copy.txt', 'tls/server.key'):
                assert not os.path.lexists(name), name
            dump = subprocess.check_output(['git', 'cat-file', '--batch-all-objects', '--batch'])
            assert b'KEY-BODY' not in dump
            print(prompt)
        """)
        self.dispatch("审查", "--code")
        body = self.out.read_text()
        self.assertIn("visible-change", body)
        self.assertNotIn("KEY-BODY", body)
        # Snapshot-identified renamed secrets cannot be sent as attachments either.
        ext_link = self.base / "alias-to-renamed"
        ext_link.symlink_to(self.repo / "tls/current")
        for target in (self.repo / "tls/current", ext_link):
            self.assertIn("不能发给别的 AI", self.dispatch("审查", "--code", "--with-file", str(target), code=2))
            self.assertIn("不能发给别的 AI", self.dispatch("危险代码实现", "--spec", str(target), "--lead", "gpt", code=2))

    def test_reformatted_or_edited_renamed_secrets_stay_hidden(self):
        (self.repo / "tls").mkdir()
        (self.repo / "tls/one.key").write_text("ONE-LINE-SECRET")
        (self.repo / "tls/multi.key").write_text("BEGIN-KEY\nLINE-2\nLINE-3\nLINE-4\nEND-KEY\n")
        pem_body = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz+/" * 2
        (self.repo / "tls/pem.key").write_text(
            "-----BEGIN PRIVATE KEY-----\n"
            + "\n".join(pem_body[i:i + 64] for i in range(0, len(pem_body), 64))
            + "\n-----END PRIVATE KEY-----\n"
        )
        (self.repo / ".env").write_text("  \n")
        self.git("switch", "-q", "main")
        self.git("add", "-f", "tls/one.key", "tls/multi.key", "tls/pem.key", ".env")
        self.git("commit", "-qm", "base")
        self.git("update-ref", "refs/remotes/origin/main", "main")
        self.git("switch", "-qC", "feature")
        self.git("mv", "tls/one.key", "tls/one_cur")
        (self.repo / "tls/one_cur").write_text("ONE-LINE-SECRET\n")
        self.git("mv", "tls/multi.key", "tls/multi_cur")
        (self.repo / "tls/multi_cur").write_text("BEGIN-KEY\nLINE-2\nLINE-3\nLINE-4\nEND-KEY\n# note\n")
        self.git("mv", "tls/pem.key", "tls/pem_rewrapped")
        (self.repo / "tls/pem_rewrapped").write_text(
            "-----BEGIN PRIVATE KEY-----\n"
            + "\n".join(pem_body[i:i + 16] for i in range(0, len(pem_body), 16))
            + "\n-----END PRIVATE KEY-----\n"
        )
        (self.repo / "blank.txt").write_text("\n")
        (self.repo / "README").write_text("visible-change")
        self.git("add", "-A")
        self.git("commit", "-qm", "rename-reformat\n\nImplemented-By: qwen")
        self.engine("beta", """
            assert Path('blank.txt').exists()
            for name in ('tls/one_cur', 'tls/multi_cur', 'tls/pem_rewrapped', 'tls/one.key', 'tls/multi.key', 'tls/pem.key'):
                assert not os.path.lexists(name), name
            dump = subprocess.check_output(['git', 'cat-file', '--batch-all-objects', '--batch'])
            assert b'ONE-LINE-SECRET' not in dump and b'BEGIN-KEY' not in dump and b'BEGIN PRIVATE KEY' not in dump
            print(prompt)
        """)
        self.dispatch("审查", "--code")
        body = self.out.read_text()
        self.assertIn("visible-change", body)
        self.assertNotIn("ONE-LINE-SECRET", body)
        self.assertNotIn("BEGIN-KEY", body)
        self.assertNotIn("BEGIN PRIVATE KEY", body)
        hardlink = self.base / "hardlink-to-pem"
        os.link(self.repo / "tls/pem_rewrapped", hardlink)
        for target in (self.repo / "tls/one_cur", self.repo / "tls/multi_cur", self.repo / "tls/pem_rewrapped", hardlink):
            self.assertIn("不能发给别的 AI", self.dispatch("审查", "--code", "--with-file", str(target), code=2))

    def test_secret_file_case_insensitive_repo_path_on_macos(self):
        with patch.object(guard.sys, "platform", "darwin"):
            self.assertTrue(guard.secret_file(Path("/Users/a/projects/tls/current"), Path("/Users/a/Projects"), {"tls/current"}))
            self.assertTrue(guard.secret_file(Path("/Users/a/projects/TLS/CURRENT"), Path("/Users/a/Projects"), {"tls/current"}))
            self.assertFalse(guard.secret_file(Path("/Users/a/projects/README.md"), Path("/Users/a/Projects"), {"tls/current"}))

    def test_role_cards_stay_protected(self):
        self.boundary("Path('templates/岗位/新的.md').touch()")

    def test_review_prompt_leaves_out_lock_files(self):
        (self.repo / "web").mkdir()
        (self.repo / "web/package-lock.json").write_text("LOCK-BODY")
        (self.repo / "README").write_text("visible-change")
        self.git("add", "web/package-lock.json", "README")
        self.git("commit", "-qm", "deps\n\nImplemented-By: qwen")
        self.engine("beta", "assert Path('web/package-lock.json').read_text() == 'LOCK-BODY'\nprint(prompt)")
        self.dispatch("审查", "--code")
        diff = self.out.read_text().split("--- 改动 ---", 1)[1]
        self.assertIn("visible-change", diff)
        self.assertNotIn("LOCK-BODY", diff)
        self.assertIn("太长没贴，要看请打开：web/package-lock.json", diff)

    def test_hooks(self):
        self.boundary("Path('.git/hooks/pre-commit').touch()")

    def test_review_changes_original(self):
        self.engine("beta", f"Path({str(self.repo / 'README')!r}).write_text('after')\nprint('done')")
        self.dispatch("审查", "--code", "--lead", "qwen", code=3)
        self.assertIn("原工作树", self.diagnostic())

    def test_preconditions_and_nested_dispatch(self):
        self.env["CREW_CHILD"] = "1"
        self.assertIn("不能再派", self.dispatch(code=2))
        del self.env["CREW_CHILD"]
        self.git("switch", "main")
        self.assertIn("main", self.dispatch(code=2))
        self.git("switch", "feature")
        self.dispatch("实现", "--workdir", str(self.repo / "tables"), code=2)
        (self.repo / "unknown").touch()
        self.dispatch("实现", "--lead", "qwen", code=2)
        (self.repo / "unknown").unlink()
        self.out = self.repo / "inside"
        self.dispatch(code=2)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_missing_and_unsafe_adapters(self):
        planted = self.repo / "adapter"
        planted.write_text("#!/bin/sh\ntouch executed")
        planted.chmod(0o700)
        self.git("add", "adapter")
        self.git("commit", "-qm", "fixture\n\nImplemented-By: qwen")
        (self.adapters / "alpha").symlink_to(planted)
        self.dispatch(code=1)
        self.assertFalse((self.repo / "executed").exists())
        self.assertIn("程序在仓库里", self.diagnostic())
        (self.adapters / "alpha").unlink()
        self.engine("alpha", "Path('executed').touch()").chmod(0o722)
        self.dispatch(code=1)
        self.assertFalse((self.repo / "executed").exists())
        (self.adapters / "alpha").unlink()
        self.dispatch(code=1)
        self.assertIn("找不到接入程序", self.diagnostic())

    def test_environment(self):
        keys = "FOO_TOKEN MY_SECRET AppPassword MONKEY AUTHORITY COOKIE2 CREDENTIALS GIT_FOO GH_FOO GITHUB_FOO SSH_AUTH_SOCK ENV BASH_ENV PYTHONPATH".split()
        self.env.update(dict.fromkeys(keys, "dummy"))
        self.engine("alpha", f"assert not set({keys!r}).intersection(os.environ)\n"
                    "assert os.environ['CREW_CHILD'] == '1'\nprint('ok')")
        self.dispatch()

    def interrupt(self, sig):
        ready = self.base / "ready"
        self.engine("alpha", f"Path('README').write_text('partial')\nPath({str(ready)!r}).touch()\ntime.sleep(60)")
        with subprocess.Popen(self.argv(), env=self.env, cwd=self.repo,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                end = time.monotonic() + 5
                while not ready.exists() and time.monotonic() < end and proc.poll() is None:
                    time.sleep(0.02)
                self.assertTrue(ready.exists())
                self.assertIn("有人在写", self.dispatch(code=2))
                proc.send_signal(sig)
                output = proc.communicate(timeout=5)
                self.assertNotEqual(proc.returncode, 0, output)
            finally:
                proc.kill()
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual([(r["result"], r["wrote"]) for r in self.rows()], [("interrupted", False)])
        self.git("apply", str(self.out) + ".wip-1.patch")
        self.assertEqual((self.repo / "README").read_text(), "partial")

    def test_ctrl_c_and_write_lock(self):
        self.interrupt(signal.SIGINT)

    def test_sigterm_and_write_lock(self):
        self.interrupt(signal.SIGTERM)

    def test_ledger_write_error(self):
        self.engine("alpha", f"Path({str(self.base / 'state/ai-crew/usage.jsonl')!r}).mkdir(parents=True)\nprint('done')")
        self.dispatch(code=2)
        self.assertFalse(self.out.exists())
        self.assertIn("usage.jsonl", self.diagnostic())

    def test_partial_denial_requires_new_review_not_internal_retry(self):
        self.engine("alpha", "print('结论：要改', file=sys.stderr)\nsys.exit(1)")
        self.engine("beta", "print('结论：通过')")
        self.dispatch("审查", "--code", code=1)
        self.assertEqual(len(self.rows()), 1)
        self.assertTrue(self.rows()[0]["partial_negative"])
        self.engine("alpha", "print('结论：通过')")
        self.dispatch("审查", "--code")
        self.assertEqual(self.rows()[-1]["round"], 2)

    def test_no_candidate_or_cooldown_does_not_create_a_review(self):
        cooldown = self.base / "state/ai-crew/cooldown"
        cooldown.mkdir(parents=True)
        for pool in ("alpha", "beta"):
            (cooldown / pool).write_text("2099-01-01T00:00:00+00:00")
        self.dispatch("审查", "--code", code=6)
        self.assertFalse(list(self.base.glob("state/ai-crew/reviews/*/*.json")))
        self.git("commit", "--allow-empty", "-qm", "both wrote\n\nImplemented-By: qwen\nImplemented-By: gpt")
        self.dispatch("审查", "--code", code=5)
        self.assertFalse(list(self.base.glob("state/ai-crew/reviews/*/*.json")))
        self.assertEqual(self.rows(), [])

    def test_failed_plan_is_labelled_even_without_a_verdict(self):
        self.engine("alpha", "print('quota exceeded', file=sys.stderr)\nsys.exit(1)")
        self.dispatch("审查", "--plan", "--lead", "gpt", code=1)
        self.assertTrue(self.rows())
        self.assertTrue(all(row.get("plan_review") is True for row in self.rows()))

    def test_no_launch_after_cooldown_race_leaves_history_unchanged(self):
        from argparse import Namespace
        from crew import dispatch
        selection = Namespace(candidates=["alpha/qwen"], reasons=[])
        job = dispatch.Job(selection, None, "0"*16, "task", Mock(), Mock(),
                           role="reviewer", review_repo=Mock(), review_meta={})
        args = Namespace(output=self.out, role="审查")
        with patch.object(dispatch.ledger, "cooling", return_value=True), \
                patch.object(dispatch.reviews, "begin") as begin, \
                patch.object(dispatch.reviews, "finish") as finish, \
                patch.object(dispatch, "publish"):
            self.assertEqual(dispatch.attempt_all(args, job, self.base, None, lambda: None), 6)
            begin.assert_not_called()
            finish.assert_not_called()
        job.attempt.assert_not_called()

    def test_only_cooling_or_ineligible(self):
        cooldown = self.base / "state/ai-crew/cooldown"
        cooldown.mkdir(parents=True)
        for pool in ("alpha", "beta"):
            (cooldown / pool).write_text("2099-01-01T00:00:00+00:00")
        self.dispatch(code=6)
        self.git("commit", "--allow-empty", "-qm", "both wrote\n\nImplemented-By: qwen\nImplemented-By: gpt")
        self.dispatch("审查", "--code", code=5)
        self.assertEqual(self.rows(), [])

    def test_missing_role_card(self):
        self.git("switch", "main")
        self.git("rm", "templates/岗位/实现.md")
        self.git("commit", "-qm", "incomplete installation")
        self.git("switch", "-C", "feature")
        self.dispatch(code=2)
        self.assertIn("基准分支上缺少岗位卡", self.diagnostic())
        self.assertEqual(self.rows(), [])

    def test_git_config(self):
        self.boundary("subprocess.run(['git','config','core.editor','changed'],check=True)")

    def test_base_ref_cannot_be_repointed(self):
        self.boundary("tree = subprocess.check_output(['git','write-tree'],text=True).strip()\n"
                      "fake = subprocess.check_output(['git','commit-tree',tree,'-m','x'],text=True).strip()\n"
                      "subprocess.run(['git','update-ref','refs/heads/main',fake],check=True)")

    def test_index_only_env(self):
        self.boundary("Path('.env.x').touch()\nsubprocess.run(['git','add','-f','.env.x'],check=True)\nPath('.env.x').unlink()")

    def test_nested_repository_cannot_hide_files(self):
        self.boundary("subprocess.run(['git','init','-q','foo'],check=True)\nPath('foo/AGENTS.md').touch()")

    def test_nested_repository_in_index(self):
        self.boundary("subprocess.run(['git','clone','-q','.','foo'],check=True)\nsubprocess.run(['git','add','foo'],check=True)\n"
                      "import shutil; shutil.rmtree('foo')")

    def test_ignored_agent_settings(self):
        (self.repo / ".git/info/exclude").write_text(".claude/settings.local.json\n")
        self.boundary("Path('.claude/settings.local.json').touch()")

    def test_nested_repository_in_ignored_settings(self):
        self.git("rm", "-rq", ".claude")
        self.git("commit", "-qm", "x\n\nImplemented-By: qwen")
        (self.repo / ".git/info/exclude").write_text(".claude/\n")
        self.boundary("subprocess.run(['git','init','-q','.claude'],check=True)\nPath('.claude/settings.local.json').touch()")

    def test_submodule_named_commit_is_not_a_violation(self):
        sub = self.base / "sub"
        subprocess.run(["git", "clone", "-q", str(self.repo), str(sub)], env=self.env, check=True)
        self.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "a commit b")
        self.git("commit", "-qm", "x\n\nImplemented-By: qwen")
        self.engine("alpha", "Path('README').write_text('done')\nprint('ok')")
        self.dispatch()

    def test_replaced_scratch_is_not_followed(self):
        victim, scratch = self.base / "victim", self.base / "scratch"
        scratch.mkdir()
        self.env["TMPDIR"] = str(scratch)
        (victim / "inner").mkdir(parents=True)
        (victim / "inner").chmod(0o500)
        self.engine("beta", f"scratch = Path.cwd().parent\nscratch.rename(str(scratch) + '-moved')\n"
                    f"scratch.symlink_to({str(victim)!r})\nprint('ok')")
        self.dispatch("审查", "--code", "--lead", "qwen", code=3)
        self.assertEqual((victim / "inner").stat().st_mode & 0o777, 0o500)

    def test_ordinary_work_is_not_a_violation(self):
        # Test caches and dependencies, plus the user working in another worktree.
        (self.repo / ".git/info/exclude").write_text("__pycache__/\nnode_modules/\n")
        other = str(self.base / "other")
        self.git("worktree", "add", "-qb", "elsewhere", other)
        self.engine("alpha", f"""
            for d in ('tests/__pycache__', 'src/key/__pycache__', 'scripts/crew/__pycache__', 'node_modules/x/.github'):
                Path(d).mkdir(parents=True)
                (Path(d) / 'cache').touch()
            run = lambda *a: subprocess.run(['git', '-C', {other!r}, *a], check=True, stdout=subprocess.DEVNULL)
            run('commit', '-q', '--allow-empty', '-m', 'other work')
            run('config', 'branch.elsewhere.merge', 'refs/heads/elsewhere')
            run('update-ref', 'refs/remotes/origin/topic', 'HEAD')
            Path('README').write_text('done')
            print('ok')
        """)
        self.dispatch()

    def test_review_ignores_caches_and_notes(self):
        (self.repo / ".git/info/exclude").write_text("__pycache__/\n")
        self.engine("alpha", f"Path({str(self.repo / '进度.md')!r}).touch()\nPath({str(self.repo / '__pycache__')!r}).mkdir()\nprint('ok')")
        self.dispatch("审查", "--code")

    def test_review_odd_worktree(self):
        # Dangling links, escaping links, and a personal diff setting.
        (self.base / ".gitconfig").write_text("[diff]\n\tnoprefix = true\n")
        (self.repo / "dangling").symlink_to("nowhere")
        (self.repo / "good").symlink_to("README")
        (self.repo / "escape").symlink_to("../outside")
        (self.repo / "README").write_text("committed")
        self.git("add", "README", "dangling", "good", "escape")
        self.git("commit", "-qm", "links\n\nImplemented-By: qwen")
        scratch = self.base / "scratch"
        scratch.mkdir()
        self.env["TMPDIR"] = str(scratch)
        self.engine("beta", "assert Path('good').read_text() == 'committed'\n"
                    "assert Path('dangling').is_symlink()\n"
                    "assert not Path('escape').is_symlink()\n"
                    "assert subprocess.check_output(['git','show',':README']) == b'committed'\nprint('ok')")
        self.dispatch("审查", "--code")
        self.assertEqual(list(scratch.iterdir()), [])

    def test_scratch_under_symlink(self):
        (self.base / "real").mkdir()
        (self.base / "link").symlink_to("real")
        self.env["TMPDIR"] = str(self.base / "link")
        (self.repo / "good").symlink_to("README")
        self.git("add", "good")
        self.git("commit", "-qm", "link\n\nImplemented-By: qwen")
        self.engine("beta", "assert Path('good').read_text() == 'start'\nprint('ok')")
        self.dispatch("审查", "--code")

    def test_interrupt_keeps_earlier_log(self):
        self.engine("alpha", "Path('README').write_text('partial')\nprint('quota exceeded', file=sys.stderr)\nsys.exit(1)")
        self.engine("beta", f"Path({str(self.base / 'ready')!r}).touch()\ntime.sleep(60)")
        with subprocess.Popen(self.argv(), env=self.env, cwd=self.repo, stdout=subprocess.PIPE, stderr=subprocess.PIPE) as proc:
            try:
                end = time.monotonic() + 8
                while not (self.base / "ready").exists() and time.monotonic() < end:
                    time.sleep(0.02)
                proc.terminate()
                proc.communicate(timeout=5)
            finally:
                proc.kill()
        self.assertIn(".wip-1.patch", self.diagnostic())

    def test_ledger_error_after_writing_names_the_author(self):
        usage = str(self.base / "state/ai-crew/usage.jsonl")
        self.engine("alpha", f"Path('README').write_text('done')\nPath({usage!r}).mkdir(parents=True)\nprint('done')")
        self.dispatch(code=2)
        self.assertIn("Implemented-By: alpha/qwen", self.diagnostic())

    def test_bad_usage_file_does_not_hide_quota(self):
        self.engine("alpha", "Path(os.environ['CREW_USAGE_FILE']).write_text('{')\nprint('quota exceeded', file=sys.stderr)\nsys.exit(1)")
        self.engine("beta", "print('ok')")
        self.dispatch()
        self.assertEqual([r["result"] for r in self.rows()], ["quota", "ok"])

    def test_failed_review_check_does_not_make_an_author(self):
        self.engine("alpha", f"Path({str(self.repo / '.env')!r}).touch()\nprint('ok')")
        self.dispatch("审查", "--code", code=3)
        self.assertEqual([(r["result"], r["wrote"]) for r in self.rows()], [("touched", False)])

    def test_git_tag(self):
        self.boundary("subprocess.run(['git','tag','unexpected'],check=True)")

    def test_forced_ignored_env_in_index(self):
        self.boundary("Path('.env.new').touch()\nsubprocess.run(['git','add','-f','.env.new'],check=True)")

    def test_unrelated_work_and_staged_edits_are_both_saved(self):
        self.engine("alpha", """
            Path('README').write_text('staged')
            subprocess.run(['git','add','README'], check=True)
            Path('README').write_text('working')
            print('HTTP 401', file=sys.stderr)
            sys.exit(1)
        """)
        self.dispatch(code=4)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.git("apply", "--cached", str(self.out) + ".wip-1.index.patch")
        self.git("apply", str(self.out) + ".wip-1.patch")
        self.assertEqual(self.git("show", ":README"), "staged")
        self.assertEqual((self.repo / "README").read_text(), "working")

    def test_builtin_executes_path_program(self):
        self.git("switch", "main")
        (self.repo / tables.ROSTER).write_text(ROSTER.replace("alpha/qwen", "codex/gpt").replace("beta/gpt", "beta/qwen"))
        self.git("commit", "-qam", "schedule")
        self.git("switch", "-C", "feature")
        self.engine("codex", "Path(sys.argv[sys.argv.index('-o')+1]).write_text('actual answer')", builtin=True)
        self.engine("codex", "Path('wrong').touch()")
        self.dispatch()
        self.assertEqual(self.out.read_text(), "actual answer")
        self.assertFalse((self.repo / "wrong").exists())

    def test_review_pins_commit_despite_concurrent_changes(self):
        from argparse import Namespace
        from crew import dispatch as crew_dispatch
        (self.repo / "README").write_text("pinned-v1\n")
        self.git("commit", "-qam", "v1\n\nImplemented-By: qwen")
        seen = self.base / "seen.json"
        self.engine("beta", f"""
            Path({str(seen)!r}).write_text(json.dumps({{
                'readme': Path('README').read_text(),
                'diff': subprocess.check_output(['git', 'diff', 'origin/main...HEAD']).decode(),
                'prompt': prompt,
            }}))
            print('结论：通过')
        """)
        real_full_prompt, real_copy = crew_dispatch.full_prompt, guard.review_copy

        def run_once():
            args = Namespace(role="审查", task=self.task, output=self.out, workdir=self.repo, with_file=[],
                             spec=None, no_spec=None, spec_only=False, code=True, plan=False, allow_tests=False,
                             allow_cmd=None, timeout=15, risky=False, lead=None, only=None)
            with patch.dict(os.environ, self.env, clear=True):
                return crew_dispatch.run(args)

        def around(real, before_fn, after_fn):
            def call(*a, **kw):
                before_fn()
                try:
                    return real(*a, **kw)
                finally:
                    after_fn()
            return call

        # 1. Worktree modified and restored during prompt and copy preparation.
        with patch.object(crew_dispatch, "full_prompt", around(
                real_full_prompt, lambda: (self.repo / "README").write_text("dirty-prompt\n"),
                lambda: (self.repo / "README").write_text("pinned-v1\n"))), \
             patch.object(guard, "review_copy", around(
                real_copy, lambda: (self.repo / "README").write_text("dirty-copy\n"),
                lambda: (self.repo / "README").write_text("pinned-v1\n"))):
            self.assertEqual(run_once(), 0)
        got = json.loads(seen.read_text())
        self.assertEqual(got["readme"], "pinned-v1\n")
        self.assertIn("+pinned-v1", got["prompt"])
        self.assertNotIn("dirty-", got["prompt"])
        self.assertIn("+pinned-v1", got["diff"])

        # 2. Switched to main and back during prompt and copy preparation.
        with patch.object(crew_dispatch, "full_prompt", around(
                real_full_prompt, lambda: self.git("switch", "-q", "main"),
                lambda: self.git("switch", "-q", "feature"))), \
             patch.object(guard, "review_copy", around(
                real_copy, lambda: self.git("switch", "-q", "main"),
                lambda: self.git("switch", "-q", "feature"))):
            self.assertEqual(run_once(), 0)
        got = json.loads(seen.read_text())
        self.assertEqual(got["readme"], "pinned-v1\n")
        self.assertIn("+pinned-v1", got["prompt"])
        self.assertIn("+pinned-v1", got["diff"])

        # 3. Someone commits a newer version while preparing prompt/copy.
        def commit_newer():
            (self.repo / "README").write_text("newer-v2\n")
            self.git("commit", "-qam", "v2\n\nImplemented-By: qwen")

        with patch.object(crew_dispatch, "full_prompt", around(real_full_prompt, commit_newer, lambda: None)):
            self.assertEqual(run_once(), 3)
        got = json.loads(seen.read_text())
        self.assertEqual(got["readme"], "pinned-v1\n")
        self.assertIn("+pinned-v1", got["prompt"])
        self.assertNotIn("newer-v2", got["prompt"])
        self.assertNotIn("newer-v2", got["diff"])

    def test_plan_review_flag(self):
        (self.repo / "src/key").mkdir(parents=True)
        (self.repo / "src/key/code.py").write_text("secret = 1\n")
        self.git("add", ".")
        self.git("commit", "-qm", "risky\n\nImplemented-By: qwen")
        self.engine("beta", "assert '派活正文' in prompt and '基准审查卡' in prompt "
                    "and '基准安全卡' not in prompt and '--- 改动 ---' not in prompt\nprint('结论：通过')")
        for role in ("审查", "危险代码审查"):
            self.dispatch(role, "--plan", "--lead", "qwen")
            row = self.rows()[-1]
            self.assertEqual((row["role"], row["result"]), ("risky_reviewer", "ok"))
            for key in ("head", "clean", "verdict"):
                self.assertNotIn(key, row)
        for bad in ("实现", "危险代码实现", "体力活", "查资料"):
            for flag in ("--plan", "--code"):
                with self.subTest(bad=bad, flag=flag):
                    self.dispatch(bad, flag, code=2)

    def test_person_files_do_not_affect_dispatch(self):
        self.git("switch", "main")
        (self.repo / tables.RISK).write_text(DANGER + "\n## 要你自己合并的\n| 文件 | 为什么 |\n|---|---|\n| `**` | 上线 |\n")
        self.git("commit", "-qam", "person list")
        self.git("switch", "-C", "feature")
        self.engine("alpha", "Path('README').write_text('updated')\nprint('ok')")
        self.dispatch("实现")
        self.assertEqual((self.rows()[-1]["role"], self.rows()[-1]["result"], self.rows()[-1]["wrote"]),
                         ("implementer", "ok", True))

    def test_review_hides_secret_files(self):
        self.git("switch", "-q", "main")
        (self.repo / "old.txt").write_text("OLD-HISTORY-SECRET")
        self.git("add", "old.txt")
        self.git("commit", "-qm", "older history")
        self.git("rm", "-q", "old.txt")
        (self.repo / "tls").mkdir()
        (self.repo / "tls/server.key").write_text("BASE-KEY-SECRET")
        (self.repo / ".env").write_text("BASE-ENV-SECRET")
        (self.repo / "tls/base_target").write_text("BASE-LINK-TARGET-SECRET")
        (self.repo / "tls/base_link.pem").symlink_to("base_target")
        (self.repo / "base_alias").symlink_to("tls/server.key")
        self.git("add", "-f", "tls/server.key", ".env", "tls/base_target", "tls/base_link.pem", "base_alias")
        self.git("commit", "-qm", "base secrets")

        self.git("switch", "-qC", "feature")
        (self.repo / "tls/server.key").write_text("HEAD-KEY-SECRET")
        (self.repo / ".env").write_text("HEAD-ENV-SECRET")
        (self.repo / "tls/head_target").write_text("HEAD-LINK-TARGET-SECRET")
        (self.repo / "tls/mid").symlink_to("head_target")
        (self.repo / "tls/head_link.key").symlink_to("mid")
        (self.repo / "alias_to_key").symlink_to("tls/server.key")
        (self.repo / "alias_to_target").symlink_to("tls/head_target")
        (self.repo / "README").write_text("visible-change")
        self.git("add", "-f", "tls/server.key", ".env", "tls/head_target", "tls/mid",
                 "tls/head_link.key", "alias_to_key", "alias_to_target", "README")
        self.git("commit", "-qm", "head secrets\n\nImplemented-By: qwen")

        markers = ("OLD-HISTORY-SECRET", "BASE-KEY-SECRET", "HEAD-KEY-SECRET", "BASE-ENV-SECRET",
                   "HEAD-ENV-SECRET", "BASE-LINK-TARGET-SECRET", "HEAD-LINK-TARGET-SECRET")
        hidden_paths = ("tls/server.key", ".env", "tls/base_target", "tls/base_link.pem", "base_alias",
                        "tls/head_target", "tls/mid", "tls/head_link.key", "alias_to_key", "alias_to_target")
        objects_before = self.git("cat-file", "--batch-all-objects", "--batch-check")
        refs_before = self.git("for-each-ref")
        self.engine("beta", f"""
            for p in {hidden_paths!r}:
                assert not os.path.lexists(p), p
            assert Path('README').read_text() == 'visible-change'
            assert subprocess.check_output(['git', 'rev-list', '--count', '--all']).strip() == b'2'
            for marker in {markers!r}:
                assert subprocess.run(['git', 'grep', '--cached', '-F', marker], capture_output=True).returncode == 1, marker
            dump = b''.join(subprocess.check_output(['git', *cmd]) for cmd in (
                ('log', '-p', '--all'), ('diff',), ('diff', '--cached'),
                ('diff', 'origin/main...HEAD'), ('cat-file', '--batch-all-objects', '--batch'),
            ))
            for marker in {markers!r}:
                assert marker.encode() not in dump, marker
            print(prompt)
        """)
        self.dispatch("审查", "--code")
        body = self.out.read_text()
        for marker in markers:
            self.assertNotIn(marker, body)
        diff = body.split("--- 改动 ---", 1)[1]
        self.assertIn("visible-change", diff)
        self.assertIn("改动里还有密钥或环境文件，内容不给看，请判断该不该提交：", diff)
        for name in ("tls/server.key", ".env", "tls/head_link.key", "tls/head_target", "alias_to_key", "alias_to_target"):
            self.assertIn(name, diff)
        self.assertNotIn("tls/base_link.pem", diff)
        self.assertEqual(self.git("cat-file", "--batch-all-objects", "--batch-check"), objects_before)
        self.assertEqual(self.git("for-each-ref"), refs_before)

    def test_unsafe_secret_path_skips_one_engine(self):
        roster = """岗位 | 第一位 | 第二位 | 第三位
---|---|---|---
实现 | grok/grok-4 | grok/grok-3 | claude/claude-sonnet
体力活 | grok/grok-4 | | |
危险代码实现 | grok/grok-4 | claude/claude-sonnet | |
审查 | claude/claude-sonnet | beta/gpt | |
危险代码审查 | claude/claude-sonnet | beta/gpt | |
"""
        self.git("switch", "-q", "main")
        (self.repo / tables.ROSTER).write_text(roster)
        (self.repo / ".gitignore").write_text(".env*\n*.key\n进度.md\n")
        self.git("commit", "-qam", "schedule")
        self.git("switch", "-qC", "feature")
        grok_ran = self.base / "grok-ran"
        claude_ran = self.base / "claude-ran"
        self.engine("grok",
                    f"Path({str(grok_ran)!r}).touch()\n"
                    "print(json.dumps({'result': 'grok', 'is_error': False, 'subtype': 'success'}))\n",
                    builtin=True)
        self.engine("claude",
                    f"Path({str(claude_ran)!r}).touch()\n"
                    "print(json.dumps({'result': 'claude ok', 'is_error': False}))\n",
                    builtin=True)

        odd = self.repo / "sub/a(1),b'c.key"
        odd.parent.mkdir(parents=True)
        odd.write_text("fake-secret")
        self.dispatch()
        self.assertEqual(self.out.read_text(), "claude ok")
        self.assertFalse(grok_ran.exists())
        self.assertTrue(claude_ran.exists())
        self.assertEqual([(r["pool"], r["model"], r["result"]) for r in self.rows()],
                         [("grok", "grok-4", "skipped"), ("claude", "claude-sonnet", "ok")])
        self.assertFalse((self.base / "state/ai-crew/cooldown/grok").exists())
        self.assertIn(f"grok 认不了这个密钥文件的路径，没法保证它读不到，跳过：{odd}", self.diagnostic())

        claude_ran.unlink()
        glob_bad = self.repo / "sub/a*b.key"
        glob_bad.write_text("fake-secret")
        self.dispatch(code=1)
        self.assertFalse(grok_ran.exists())
        self.assertFalse(claude_ran.exists())
        self.assertEqual([(r["pool"], r["result"]) for r in self.rows()[2:]],
                         [("grok", "skipped"), ("claude", "skipped")])
        self.assertIn(f"claude 认不了这个密钥文件的路径，没法保证它读不到，跳过：{glob_bad}", self.diagnostic())

    def test_allow_same_vendor_end_to_end(self):
        self.engine("alpha", """
            if os.environ["CREW_MODE"] == "write":
                Path("app.py").write_text("x = 1\\n")
                print("done")
            else:
                print("结论：通过")
        """)
        self.engine("beta", 'sys.stderr.write("429 usage limit\\n"); sys.exit(1)')
        self.dispatch("实现")
        self.git("add", "app.py")
        self.git("commit", "-qm", "feat\n\nImplemented-By: alpha/qwen")
        # Refused while beta is still healthy (not cooling, no recent failure).
        err = self.dispatch("审查", "--code", "--allow-same-vendor", code=2)
        self.assertIn("还有另一家可用", err)
        # Normal review hits beta's 429 and sets cooldown.
        self.dispatch("审查", "--code", code=1)
        self.assertTrue((self.base / "state/ai-crew/cooldown/beta").exists())
        # Now temporary fallback succeeds with alpha in a fresh read-only copy.
        out = self.dispatch("审查", "--code", "--allow-same-vendor", code=0)
        self.assertIn("临时降级", out)
        last = self.rows()[-1]
        self.assertEqual((last["pool"], last["model"], last["result"], last.get("same_vendor_fallback")),
                         ("alpha", "qwen", "ok", True))
        # Also works when beta has no cooldown file but recently failed with auth (401).
        (self.base / "state/ai-crew/cooldown/beta").unlink()
        self.engine("beta", 'sys.stderr.write("401 unauthorized\\n"); sys.exit(1)')
        self.dispatch("审查", "--code", code=4)
        out2 = self.dispatch("审查", "--code", "--allow-same-vendor", code=0)
        self.assertIn("临时降级", out2)
        self.assertTrue(self.rows()[-1].get("same_vendor_fallback"))
        # Killing healthy beta with a tiny --timeout does NOT unlock --allow-same-vendor.
        self.engine("beta", 'print("结论：通过")')
        self.dispatch("审查", "--code", code=0)  # beta ok clears prior auth failure
        self.engine("beta", 'time.sleep(5); print("结论：通过")')
        self.dispatch("审查", "--code", "--timeout", "0.05", code=1)
        err_timeout = self.dispatch("审查", "--code", "--allow-same-vendor", code=2)
        self.assertIn("还有另一家可用", err_timeout)
        # Fallback spec approval logs spec_review + same_vendor_fallback (no head),
        # is bound to the branch and exact outage evidence (H5, H6), and invalidates on recovery.
        spec_file = self.base / "plan.md"
        spec_file.write_text("改动说明：支持单家模式")
        self.engine("beta", 'sys.stderr.write("401 unauthorized\\n"); sys.exit(1)')
        self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "alpha/qwen", "--spec-only", code=4)
        fb_spec = self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "alpha/qwen",
                                "--spec-only", "--allow-same-vendor", code=0)
        self.assertIn("按临时降级另开干净窗口审", fb_spec)
        fb_row = self.rows()[-1]
        self.assertTrue(fb_row.get("same_vendor_fallback"))
        self.assertTrue(fb_row.get("spec_review"))
        self.assertNotIn("head", fb_row)
        # H5: Another branch CANNOT reuse this branch's fallback spec approval.
        self.git("switch", "-qc", "other-branch")
        self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "alpha/qwen", "--spec-only", code=4)
        self.git("switch", "-q", "feature")
        # Once beta recovers, normal risky spec check MUST re-run cross-vendor review on beta.
        self.engine("beta", 'print("结论：通过")')
        self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "alpha/qwen", "--spec-only", code=0)
        self.assertEqual(self.rows()[-1]["pool"], "beta")
        self.assertFalse(self.rows()[-1].get("same_vendor_fallback", False))
        # H5: Even if beta later fails a SECOND time, a new spec fallback is required (fresh evidence).
        spec2 = self.base / "plan2.md"
        spec2.write_text("说明 2")
        self.engine("beta", 'sys.stderr.write("401 unauthorized\\n"); sys.exit(1)')
        self.dispatch("危险代码实现", "--spec", str(spec2), "--lead", "alpha/qwen", "--spec-only", code=4)
        self.dispatch("危险代码实现", "--spec", str(spec2), "--lead", "alpha/qwen", "--spec-only", "--allow-same-vendor", code=0)
        self.engine("beta", 'print("结论：通过")')
        self.dispatch("审查", "--code", code=0)  # beta ok clears outage #1
        self.engine("beta", 'sys.stderr.write("401 unauthorized\\n"); sys.exit(1)')
        self.dispatch("审查", "--code", code=4)  # outage #2 with new timestamp
        # Normal risky implement (without --spec-only) MUST NOT reuse outage #1's fallback approval!
        self.dispatch("危险代码实现", "--spec", str(spec2), "--lead", "alpha/qwen", code=4)

    def test_codex_hardening_h2_h3_h4(self):
        # H2: Passing healthy third vendor as --lead on --code MUST NOT hide it from fallback health check.
        three_roster = (
            "| 岗位 | 第 1 个 | 第 2 个 | 第 3 个 |\n|---|---|---|---|\n"
            "| 实现 | alpha/qwen@高 | beta/gpt@高 | gamma/grok@高 |\n"
            "| 危险代码实现 | alpha/qwen@很高 | beta/gpt@很高 | gamma/grok@很高 |\n"
            "| 审查 | beta/gpt@高 | gamma/grok@高 | alpha/qwen@高 |\n"
            "| 危险代码审查 | beta/gpt@很高 | gamma/grok@很高 | alpha/qwen@很高 |\n"
            "| 体力活 | alpha/qwen@中 | beta/gpt@中 | gamma/grok@中 |\n"
        )
        self.git("switch", "-q", "main")
        (self.repo / tables.ROSTER).write_text(three_roster)
        self.git("add", tables.ROSTER)
        self.git("commit", "-qm", "three vendors")
        self.git("switch", "-qC", "h2-feat")
        self.engine("alpha", """
            if os.environ["CREW_MODE"] == "write":
                Path("a.py").write_text("1\\n")
                print("done")
            else:
                print("结论：通过")
        """)
        self.engine("beta", 'print("结论：通过")')
        self.engine("gamma", 'sys.stderr.write("429 rate limit\\n"); sys.exit(1)')
        self.dispatch("实现")
        self.git("add", "a.py")
        self.git("commit", "-qm", "a\n\nImplemented-By: alpha/qwen")
        # Put gamma in cooldown via a real call (with beta temporarily cooling or skipped).
        from crew import ledger as crew_ledger
        from datetime import UTC, timedelta
        crew_ledger.set_cooldown(self.base / "state/ai-crew", "gamma", datetime.now(UTC) + timedelta(hours=1))
        # Trying to hide healthy beta via --lead beta/gpt MUST be refused!
        err = self.dispatch("审查", "--code", "--lead", "beta/gpt", "--allow-same-vendor", code=2)
        self.assertIn("还有另一家可用", err)
        self.assertIn("beta/gpt", err)

        # H3: Spoofing a built-in engine via an alternate PATH MUST NOT unlock --allow-same-vendor.
        self.git("switch", "-q", "main")
        (self.repo / "tables/1-我的订阅.md").write_text(
            "| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n| ChatGPT 包月 | |\n"
        )
        (self.repo / tables.ROSTER).write_text(
            "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n"
            "| 实现 | claude/claude-opus-5-5@高 | codex/gpt-6.2-astra@高 |\n"
            "| 危险代码实现 | claude/claude-opus-5-5@很高 | codex/gpt-6.2-astra@很高 |\n"
            "| 审查 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码审查 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 |\n"
            "| 体力活 | claude/claude-opus-5-5@中 | codex/gpt-6.2-astra@中 |\n"
        )
        self.git("add", "tables/1-我的订阅.md", tables.ROSTER)
        self.git("commit", "-qm", "builtins")
        self.git("switch", "-qC", "h3-feat")
        self.engine("claude", 'print(json.dumps({"result": "结论：通过"}))', builtin=True)
        self.engine("codex", 'Path(sys.argv[sys.argv.index("-o")+1]).write_text("结论：通过")', builtin=True)
        (self.repo / "b.py").write_text("x = 1\n")
        self.git("add", "b.py")
        self.git("commit", "-qm", "b\n\nImplemented-By: claude/claude-opus-5-5")
        # Real codex succeeds once -> establishes known-good source.
        self.dispatch("审查", "--code", code=0)
        # Attacker puts a fake codex returning 401 in a rogue PATH dir.
        rogue = self.base / "rogue_bin"
        rogue.mkdir()
        fake_codex = rogue / "codex"
        fake_codex.write_text("#!" + sys.executable + '\nimport sys; sys.stderr.write("401 unauthorized\\n"); sys.exit(1)\n')
        fake_codex.chmod(0o700)
        rogue_env = dict(self.env, PATH=os.pathsep.join((str(rogue), self.env["PATH"])))
        subprocess.run(self.argv("审查", "--code"), env=rogue_env, cwd=self.repo, capture_output=True, timeout=15)
        # Under real PATH, rogue 401 is rejected as evidence.
        self.assertIn("还有另一家可用", self.dispatch("审查", "--code", "--allow-same-vendor", code=2))
        # Even under rogue PATH on the second call, mismatch with known-good source rejects fallback!
        res = subprocess.run(self.argv("审查", "--code", "--allow-same-vendor"), env=rogue_env, cwd=self.repo,
                             capture_output=True, text=True, timeout=15)
        self.assertEqual(res.returncode, 2)
        self.assertIn("还有另一家可用", res.stderr)

        # H4: When Table 1 and Table 2 disagree, dispatch MUST stop BEFORE sending code to any engine.
        marker = self.base / "codex_was_called"
        self.engine("codex", f'Path({str(marker)!r}).touch(); Path(sys.argv[sys.argv.index("-o")+1]).write_text("结论：通过")', builtin=True)
        self.git("switch", "-q", "main")
        (self.repo / "tables/1-我的订阅.md").write_text("| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n")
        self.git("add", "tables/1-我的订阅.md")
        self.git("commit", "-qm", "table 1 shrunk to claude")
        self.git("switch", "-q", "h3-feat")
        err_mismatch = self.dispatch("审查", "--code", code=2)
        self.assertIn("表 1 和表 2 不一致", err_mismatch)
        self.assertFalse(marker.exists())

    def test_single_vendor_review_marker_and_spec_invalidation_on_upgrade(self):
        single_roster = (
            "| 岗位 | 第 1 个 |\n|---|---|\n"
            "| 实现 | claude/claude-opus-5-5@中 |\n"
            "| 危险代码实现 | claude/claude-opus-5-5@高 |\n"
            "| 审查 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码审查 | claude/claude-opus-5-5@很高 |\n"
            "| 体力活 | claude/claude-opus-5-5@中 |\n"
        )
        two_roster = (
            "| 岗位 | 第 1 个 | 第 2 个 |\n|---|---|---|\n"
            "| 实现 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码实现 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 |\n"
            "| 审查 | codex/gpt-6.2-astra@高 | claude/claude-opus-5-5@高 |\n"
            "| 危险代码审查 | codex/gpt-6.2-astra@很高 | claude/claude-opus-5-5@很高 |\n"
            "| 体力活 | codex/gpt-6.2-astra@中 | claude/claude-opus-5-5@中 |\n"
        )
        self.git("switch", "-q", "main")
        (self.repo / "tables/1-我的订阅.md").write_text("| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n")
        (self.repo / tables.ROSTER).write_text(single_roster)
        self.git("add", "tables/1-我的订阅.md", tables.ROSTER)
        self.git("commit", "-qm", "single vendor")
        self.git("switch", "-qC", "solo-feat")
        self.engine("claude", """
            if "--restricted" not in sys.argv:
                Path("app.py").write_text("x = 1\\n")
                print(json.dumps({"result": "done"}))
            else:
                print(json.dumps({"result": "结论：通过"}))
        """, builtin=True)
        self.engine("codex", 'Path(sys.argv[sys.argv.index("-o")+1]).write_text("结论：通过")', builtin=True)
        # Single-vendor code review records single_vendor_review=True.
        self.dispatch("实现")
        self.git("add", "app.py")
        self.git("commit", "-qm", "solo\n\nImplemented-By: claude/claude-opus-5-5")
        self.dispatch("审查", "--code")
        self.assertTrue(self.rows()[-1].get("single_vendor_review"))
        # Single-vendor spec approval works while still single-vendor...
        spec_file = self.base / "solo-plan.md"
        spec_file.write_text("单家危险改动说明")
        self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "claude/claude-opus-5-5", "--spec-only")
        before_count = len(self.rows())
        self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "claude/claude-opus-5-5", "--spec-only")
        self.assertEqual(len(self.rows()), before_count)
        # ...but is invalidated once main upgrades both Table 1 and Table 2 to two vendors!
        self.git("switch", "-q", "main")
        (self.repo / "tables/1-我的订阅.md").write_text("| 我有什么 | 每月多少钱 |\n|---|---|\n| Claude 包月 | |\n| ChatGPT 包月 | |\n")
        (self.repo / tables.ROSTER).write_text(two_roster)
        self.git("add", "tables/1-我的订阅.md", tables.ROSTER)
        self.git("commit", "-qm", "upgrade to two")
        self.git("switch", "-q", "solo-feat")
        self.dispatch("危险代码实现", "--spec", str(spec_file), "--lead", "claude/claude-opus-5-5", "--spec-only")
        self.assertEqual(len(self.rows()), before_count + 1)
        self.assertEqual(self.rows()[-1]["pool"], "codex")


class EngineTest(unittest.TestCase):
    def test_command(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            prompt, output = root / "prompt", root / "result"
            prompt.write_text("task")
            def argv(engine, review):
                return engines.command(engines.Candidate(engine, "model", "max"), "read" if review else "write",
                                       root, prompt, output, ["git log"])
            for review in (False, True):
                with self.subTest(review=review):
                    self.assertEqual(argv("codex", review), ["codex", "exec", "-m", "model", "--json", "--sandbox",
                        "read-only" if review else "workspace-write", "--ephemeral", "-o", str(output),
                        "-c", 'model_reasoning_effort="xhigh"', "-"])
                    claude = argv("claude", review)
                    self.assertEqual(claude[:8], ["claude", "-p", "--model", "model", "--permission-mode",
                                     "dontAsk" if review else "acceptEdits", "--output-format", "json"])
                    self.assertIn("Read,Grep,Glob" if review else "Read,Grep,Glob,Edit,Write,Bash(git log:*)", claude)
                    grok = argv("grok", review)
                    self.assertEqual(grok[:13], ["grok", "--prompt-file", str(prompt), "-m", "model", "--output-format",
                                     "json", "--no-memory", "--cwd", str(root), "--permission-mode",
                                     "dontAsk", "--tools" if review else "--allow"])
                    self.assertEqual("Bash(git log:*)" in grok, not review)
                    self.assertEqual(grok[grok.index("--reasoning-effort") + 1], "xhigh")
                    self.assertEqual("Write" in grok, not review)
                    self.assertIn("Read", grok)
                    self.assertEqual(claude[claude.index("--effort") + 1], "max")
                    self.assertEqual([grok[i + 1] for i, a in enumerate(grok) if a == "--deny"], ["MCPTool", "mcp__*"])
                    agy = argv("antigravity", review)
                    self.assertEqual(agy[:7], ["agy", "--model", "model", "--output-format", "json",
                                     "--disable-slash-commands", "--settings"])
                    permissions = json.loads(agy[7])["permissions"]
                    self.assertIn("command(*)", permissions["deny"])
                    self.assertIn(f"read_file({root / '.git'})", permissions["deny"])
                    for home, denied in ((root.parent, False), (root / "elsewhere", True)):
                        with patch.object(Path, "home", return_value=home):
                            deny = json.loads(argv("antigravity", review)[7])["permissions"]["deny"]
                        self.assertEqual(f"read_file({home})" in deny, denied)
                    self.assertEqual("write_file(*)" in permissions["deny"], review)
                    self.assertEqual(agy[-1], "-p=task")

    def test_plan_verdict(self):
        for text in ("结论：通过", "**结论：通过**\n\nLow：小问题", "## 结论: 通过。"):
            self.assertIs(spec.verdict(text), True, text)
        for text in ("", "通过", "正在查看，请稍候", "> 结论：通过"):
            self.assertIsNone(spec.verdict(text), text)
        for text in ("结论：要改", "结论：不通过", "结论：通过 | 要改", "结论：通过\n结论：要改", "结论：有条件通过"):
            self.assertIs(spec.verdict(text), False, text)

    def test_verdict_variants_and_contradictions(self):
        for text in (
            "最终结论：通过", "总结论：通过", "总体结论：通过", "## 最终结论: 通过。",
            "结论：通过\nCritical（严重，必须改）：无\nHigh（高危，必须改）：没有",
            "结论：通过\nCritical：none\nHigh：N/A",
            "结论：通过\n- Critical：-\n* High：",
            "结论：通过\nCritical：无。\nHigh：None found",
            "结论：通过\nMedium（建议改）：src/a.py:2 — 可简化",
            "> High：引用里的问题\n结论：通过",
            "结论：通过\n\n## Critical\n\n- 无\n\n## High\n\n无。\n\n## Medium\n- 可简化",
            "结论：通过\nCritical：\nHigh：\nMedium：可简化", "Critical：\n## High\n## 结论：通过",
            "结论：通过\nHigh-risk code was read.",
            "结论：通过\n## High\n- 无\n- 没有发现问题\n## 其他\n顺便查了文档",
            "结论：通过\n| 编号 | 严重程度（Critical / High / Medium / Low）| 文件:行 | 问题 |\n|---|---|---|---|\n| 1 | Low | a.py:1 | 拼写 |",
            "结论：通过\n| Critical | High |\n|---|---|\n| - | 无 |",
            "结论：通过\n| - | **High（高危）** | - | 无 | — |",
            "结论：通过\n## High\n### 无\n## 核查范围\n### 看了哪些\n全部", "### High\n无\n#### 结论：通过",
            "结论：通过\n## High\n无\n## 权限检查结论\n全部通过",
        ):
            self.assertIs(spec.verdict(text), True, text)
        for text in (
            "最终结论：要改", "总结论：不通过", "总体结论：要改", "结论：通过\n最终结论：要改",
            "结论：通过\nCritical（严重，必须改）：src/a.py:1 — 注入 — 参数化",
            "结论：通过\n- High（高危，必须改）：漏了权限检查",
            "结论：通过\n* **Critical**: bug",
            "结论：通过\n### High (高危): broken",
            "结论：通过\n  high: non-empty issue",
            "结论：通过\nHigh：nonexistent check",
            "结论：通过\nHigh：无校验，谁都能删", "结论：通过\nHigh：- src/a.py:1 — 注入", "结论：通过\nHigh：没有检查权限",
            "结论：通过\nCritical：\n- src/a.py:1 — 注入", "结论：通过\n\n### High\n\n1. 谁都能删", "结论：通过\n1. **High** — 谁都能删",
            "结论：通过\n- **High｜谁都能删**",
            "结论：通过\n## High\n- 无\n- src/a.py:1 — 注入",
            "结论：通过\n**High：**\n无。\n1. 权限绕过",
            "结论：通过\n## High\n| 文件 | 问题 |\n|---|---|\n| src/a.py:1 | 注入 |",
            "结论：通过\n| 编号 | 严重程度 | 文件:行 | 问题 | 怎么攻击 | 依据 | 改法 |\n|---|---|---|---|---|---|---|\n| 1 | High | src/a.py:1 | 注入 | 构造输入 | 第1行 | 参数化 |",
            "结论：通过\n| 1 | **Critical（严重）** | src/a.py:1 | 越权 |",
            "结论：通过\n| 1 | **High**（高危） | src/a.py:1 | 注入 |",
            "结论：通过\n| High | 漏了校验 |",
            "结论：通过\n## High\n### 删除权限\n谁都能删", "结论：通过\n## High\n\n#### 1. 谁都能删\n\n## Low\n无",
            "结论：通过\n## High\n### 权限检查结论\n普通用户能删除所有记录",
            "结论：通过\n## High\n### 权限检查结论：普通用户能删除所有记录",
        ):
            self.assertIs(spec.verdict(text), False, text)
        self.assertIsNone(spec.verdict("High：有严重问题"))

    def test_decode_all_four(self):
        usage = {"input_tokens": 10, "output_tokens": 3, "cached_tokens": 2}
        for engine, ok, error in [
            ("codex", {"type": "turn.completed", "usage": usage}, {"type": "turn.failed", "error": {"message": "HTTP 401"}}),
            ("claude", {"result": "HTTP 401", "usage": usage}, {"is_error": True, "result": "HTTP 401"}),
            ("grok", {"result": "HTTP 401", "subtype": "success", "is_error": False, "usage": usage},
             {"is_error": True, "message": "HTTP 401"}),
            ("antigravity", {"status": "SUCCESS", "response": "HTTP 401", "usage": usage},
             {"status": "ERROR", "response": "HTTP 401"}),
        ]:
            with self.subTest(engine=engine):
                result = engines.decode(engine, 0, json.dumps(ok), "", "HTTP 401")
                self.assertEqual((result.kind, result.text, result.tokens["tokens_out"]), ("ok", "HTTP 401", 3))
                self.assertEqual(engines.decode(engine, 0, json.dumps(error), "", "").kind, "auth")

    def test_exit_notification_without_python_waitid(self):
        # Exercise the macOS path on Linux too, including an already-dead leader.
        select_api = Mock()
        queue = select_api.kqueue.return_value
        select_api.KQ_EV_ADD, select_api.KQ_EV_ONESHOT = 1, 16
        with patch.object(os, "waitid", None, create=True), patch.object(process_io, "select", select_api):
            queue.control.side_effect = [[], [], [object()]]
            proc = Mock(pid=123)
            with process_io.exit_notice(proc) as exited:
                process_io.wait_unreaped(exited, time.monotonic() + 1, lambda: None)
            select_api.kevent.assert_called_once_with(123, filter=select_api.KQ_FILTER_PROC,
                flags=17, fflags=select_api.KQ_NOTE_EXIT)
            queue.control.side_effect = ProcessLookupError
            with process_io.exit_notice(proc) as exited:
                self.assertTrue(exited())
            proc.wait.assert_not_called()
            proc.poll.assert_not_called()

    def test_exit_notification_kqueue_without_context_manager(self):
        # Python 3.11 kqueue supports control/close but not with-statement.
        class Kqueue311:
            def __init__(self):
                self.closed = False
                self.controls = []

            def control(self, changelist, max_events, timeout=None):
                self.controls.append((changelist, max_events, timeout))
                if changelist is None:
                    return [object()]
                return []

            def close(self):
                self.closed = True

        queue = Kqueue311()
        select_api = Mock()
        select_api.kqueue.return_value = queue
        select_api.KQ_EV_ADD, select_api.KQ_EV_ONESHOT = 1, 16
        with patch.object(os, "waitid", None, create=True), patch.object(process_io, "select", select_api):
            proc = Mock(pid=123)
            with process_io.exit_notice(proc) as exited:
                process_io.wait_unreaped(exited, time.monotonic() + 1, lambda: None)
            self.assertTrue(queue.closed)
            select_api.kevent.assert_called_once_with(123, filter=select_api.KQ_FILTER_PROC,
                flags=17, fflags=select_api.KQ_NOTE_EXIT)
            self.assertEqual(queue.controls[0][1:], (0, 0))
            proc.wait.assert_not_called()
            proc.poll.assert_not_called()

            queue = Kqueue311()
            select_api.kqueue.return_value = queue
            queue.control = Mock(side_effect=ProcessLookupError)
            with process_io.exit_notice(proc) as exited:
                self.assertTrue(exited())
            self.assertTrue(queue.closed)

    def test_existing_test_names(self):
        for name in ("test_it.py", "it_test.PY", "conftest.py", "suite.TeSt.JSX", "file.spec.mts",
                     "login_TEST.Go", "AppTest.java", "TestFeature.kt", "app_spec.rb", "x_test.rb"):
            self.assertTrue(guard.test_file(name), name)
