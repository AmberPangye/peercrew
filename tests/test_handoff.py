"""Offline handoff matrix. Reuse real Git, journal and install fixtures."""
from contextlib import chdir, redirect_stderr, redirect_stdout
from dataclasses import replace
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import unittest
from unittest.mock import patch

import test_dispatch_repo
import test_install
import test_merge
from test_dispatch import ROOT, NOW, HOUR
import guard as session_guard
from crew import guard, handoff as h, handoff_host as host, handoff_store as store, ledger, reviews, upgrade
from crew.repo import Repo
from crew.vendors import resolver


class FakeHost:
    def __init__(self, repo):
        self.task = host.Task("a", repo.id, str(repo.root), repo.branch, "已证实中断")
        self.current = host.Inventory((self.task,), "account", "new", "epoch", True, True, True)
        self.binding = host.Binding(self.task, "account", "old", 1, 8, True)
        self.calls = []

    def inventory(self):
        return self.current

    def bindings(self, task):
        self.calls.append("bindings")
        return [self.binding]

    def messages(self, binding, rounds, per_message, total):
        self.calls.append(binding)
        return [("user", "前情sk-"), ("assistant", "PRIVATE")]


class Handoff(unittest.TestCase):
    def setUp(self):
        test_dispatch_repo.RepoTest.setUp(self)
        Path.home().chmod(0o700)

    git = test_dispatch_repo.RepoTest.git
    write = test_dispatch_repo.RepoTest.write
    commit = test_dispatch_repo.RepoTest.commit

    def ready(self):
        self.write("进度.md", "- 更新：2026-12-07\n- 在等用户：无\n")
        self.commit("note", "Implemented-By: codex/gpt-6")
        self.git("branch", "-f", "main", "HEAD")
        self.host = FakeHost(Repo(self.repo))

    def cli(self, *args, code=0, raw=b"", adapter=None, now=NOW):
        out, err = io.StringIO(), io.StringIO()
        with chdir(self.repo), redirect_stdout(out), redirect_stderr(err), patch(
                "sys.stdin", io.TextIOWrapper(io.BytesIO(raw))):
            actual = test_dispatch_repo.main(["handoff", *args], now, host=adapter)
        self.assertEqual(actual, code, (out.getvalue(), err.getvalue()))
        self.assertNotIn("PRIVATE", out.getvalue() + err.getvalue())
        return out.getvalue()

    def packet(self, *args, **kwargs):
        return json.loads(self.cli("pack", "--json", *args, **kwargs))

    def test_installed_ignored_progress_and_snapshot_id(self):
        fixture = test_install.InstallTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        Path.home().mkdir(mode=0o700, exist_ok=True)
        fixture.installed_commit()
        fixture.git("branch", "-f", "main")
        self.repo = fixture.project
        self.assertIn("/进度.md", fixture.read(".gitignore").splitlines())
        self.assertFalse(fixture.git("ls-files", "--", "进度.md"))
        fixture.put("进度.md", "- 更新：2026-12-07\n- 在等用户：无\n")
        adapter = FakeHost(Repo(self.repo))
        packet = self.packet("--save", adapter=adapter)
        self.assertEqual((packet["progress"], packet["waiting"]), ("有记录", "无"))
        self.assertFalse(packet["blockers"])
        receipt = packet["local_receipt"]
        path = Path(receipt["saved_path"])
        self.assertRegex(receipt["snapshot_id"], r"^[0-9a-f]{32}$")
        self.assertEqual(path.stem, receipt["snapshot_id"])
        self.assertEqual(h.decode(h.encode(packet)), h.decode(path.read_bytes()))
        result = self.cli("verify", receipt["snapshot_id"], "--json", adapter=adapter)
        self.assertEqual(json.loads(result)["history_comparison"], "matched")
        self.assertFalse(path.exists())

    def test_progress_rejects_ignored_link_and_fifo(self):
        self.write(".gitignore", "/进度.md\n")
        self.commit("ignore", "Implemented-By: codex/gpt-6")
        path = self.repo / "进度.md"
        target = self.repo.parent / "note"
        target.write_text("- 更新：2026-12-07\n- 在等用户：无\n")
        path.symlink_to(target)
        for kind in ("symlink", "fifo"):
            if kind == "fifo":
                os.mkfifo(path)
            packet = self.packet()
            self.assertNotIn("dirty", packet["blockers"])
            self.assertEqual(packet["progress"], "无法读取")
            self.assertIn("progress", packet["blockers"])
            path.unlink()

    def test_unignored_dirty_progress_never_read(self):
        self.write("进度.md", "- 更新：2026-12-07\n- 在等用户：无\n")
        with patch("crew.status.progress", side_effect=AssertionError("unexpected read")):
            for tracked in (False, True):
                if tracked:
                    self.commit("note", "Implemented-By: codex/gpt-6")
                    self.write("进度.md", "PRIVATE")
                packet = self.packet()
                self.assertIn("dirty", packet["blockers"])
                self.assertEqual(packet["progress"], "无法读取")

    def test_guard_allows_id_but_protects_private_directory(self):
        receipt = self.packet("--save")["local_receipt"]
        sid = receipt["snapshot_id"]
        for command, denied in [(f"python3 scripts/crew-cli.py handoff verify {sid} --json", False),
                                (f"cat ~/.ai-crew-handoff/v1/{sid}.json", True),
                                ("rm " + receipt["saved_path"], True)]:
            session = dict(tool_name="Bash", tool_input=dict(command=command))
            agy = dict(toolCall=dict(name="run_command", args=dict(CommandLine=command)))
            self.assertEqual(bool(session_guard.session(session)), denied, command)
            self.assertEqual(bool(session_guard.antigravity(agy)), denied, command)
        for bad in (sid[:-1], sid + "0", "../" + sid, sid + ".json", "g" * 32):
            self.cli("verify", bad, code=3)
        self.assertTrue(Path(receipt["saved_path"]).exists())

    def test_receipt_compatibility_and_id_checks(self):
        self.ready()
        packet = self.packet("--save", adapter=self.host)
        receipt = packet["local_receipt"]
        sid = receipt.pop("snapshot_id")
        self.assertEqual(h.decode(h.encode(packet))[0], h.seal(packet))
        receipt["snapshot_id"] = "invalid"
        self.cli("verify", "-", raw=h.encode(packet), code=2, adapter=self.host)
        path = Path(receipt["saved_path"])
        path.chmod(0o644)
        self.cli("verify", sid, adapter=self.host, code=3)
        self.assertTrue(path.exists())
        path.chmod(0o600)
        self.cli("verify", sid.upper(), adapter=self.host)

    def test_personal_merge_and_review_blockers_allow_fixes(self):
        self.ready()
        self.write("scripts/crew/change.py", "# protected")
        self.write("src/key/code.py", "# risky")
        self.commit("protected", "Implemented-By: codex/gpt-6")
        def check():
            packet = self.packet(adapter=self.host)
            self.assertIn("personal_merge", packet["blockers"])
            self.assertTrue(packet["can_fix"] and packet["can_review"], packet)
            self.assertFalse(packet["can_merge"])
            return packet
        check()
        repo = Repo(self.repo)
        meta = reviews.begin(repo, "reviewer")
        ledger.append(self.state, dict(meta, repo=repo.id, branch=repo.branch, ts=NOW.isoformat(),
                                      role="reviewer", pool="c", model="Claude", wrote=False, result="quota",
                                      attempt=1, partial_negative=True))
        reviews.finish(repo, meta["review_id"], "quota")
        self.assertTrue({"partial_negative", "review_suspended", "risky_review_required"}
                        <= set(check()["blockers"]))

    def test_cleanup_race_only_ignores_missing_file(self):
        name = "a" * 32 + ".json"
        with patch("crew.handoff_store.os.listdir", return_value=[name]):
            self.packet("--save")
            for exc in (PermissionError, OSError):
                with patch("crew.handoff_store.checked", side_effect=exc):
                    self.cli("pack", "--save", code=3)

    def test_redaction_marker_only_for_generated_text(self):
        self.assertEqual(host.sanitize([("user", "[注]sk-"), ("assistant", "PRIVATE")]),
                         r"\u005b注\u005d[已省略]")

    def test_no_disk_clock_and_pipe(self):
        before = list(self.repo.parent.rglob("*"))
        a, b = self.packet(), self.packet(now=NOW + HOUR)
        self.assertCountEqual(before, list(self.repo.parent.rglob("*")))
        self.assertEqual(a["facts_sha256"], b["facts_sha256"])
        self.assertNotEqual(a["pack_sha256"], b["pack_sha256"])
        self.assertIn("in_flight", a["unknowns"])
        self.assertIn("no_prior_snapshot", self.cli("verify", "-", "--json", raw=h.encode(a), code=10))

    def test_bad_pipe(self):
        a = self.packet()
        for raw in [b"x"*65537, b"{", b'{"x":1,"x":2}', h.encode(a | {"schema_version": 2}),
                    h.encode(a | {"branch": "PRIVATE"}), h.encode(h.seal(a | {"reference": "PRIVATE"}))]:
            self.cli("verify", "-", raw=raw, code=2)
        self.cli("verify", "-", raw=h.encode(h.seal(a | {"branch": "PRIVATE"})), code=10)

    def test_historical_single_use_and_replay(self):
        self.ready()
        packet = self.packet("--save", "--receiver", "gpt", adapter=self.host)
        path = Path(packet["local_receipt"]["saved_path"])
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.assertNotIn("前情", path.read_bytes().decode())
        self.assertIn("matched", self.cli("verify", str(path), adapter=self.host))
        self.cli("verify", str(path), adapter=self.host, code=3)
        self.host.expected_digest = packet["pack_sha256"]
        self.host.current = replace(self.host.current, plan_valid=False)
        self.cli("verify", "-", raw=h.encode(packet), adapter=self.host, code=10)

    def test_cancel_and_reminder_comparison(self):
        self.ready()
        event = dict(trusted=True, source="vendor_reset", account="account", target="gpt", suspended=False,
                     at=(NOW+HOUR).isoformat())
        self.host.quota = lambda: (event, "gpt")
        packet = self.packet("--save", adapter=self.host)
        self.assertEqual(packet["reminder_at"], event["at"])
        path = Path(packet["local_receipt"]["saved_path"])
        store.cancel(Repo(self.repo), path, h.decode)
        self.assertFalse(path.exists())
        self.host.expected_digest = packet["pack_sha256"]
        self.cli("verify", "-", raw=h.encode(packet), now=NOW+HOUR, adapter=self.host)
        self.host.current = replace(self.host.current, owner_epoch="new")
        self.cli("verify", "-", raw=h.encode(packet), now=NOW+HOUR, adapter=self.host, code=10)

    def test_ttl_and_cleanup(self):
        self.ready()
        def saved():
            return Path(self.packet("--save", adapter=self.host)["local_receipt"]["saved_path"])
        first, second = saved(), saved()
        self.cli("verify", str(first), adapter=self.host, now=NOW+24*HOUR, code=10)
        self.packet("--save", now=NOW+25*HOUR)
        self.assertFalse(second.exists())

    def test_drift_index_base_and_account(self):
        self.ready()
        packet = self.packet(adapter=self.host)
        self.host.expected_digest = packet["pack_sha256"]
        def verify(code=10):
            self.cli("verify", "-", raw=h.encode(packet), adapter=self.host, code=code)
        verify(0)
        self.git("update-index", "--skip-worktree", "进度.md")
        verify()
        self.git("update-index", "--no-skip-worktree", "进度.md")
        self.write("new", "x")
        verify()
        self.git("add", "new")
        verify()
        self.git("restore", "--staged", "new")
        (self.repo / "new").unlink()
        self.git("branch", "-f", "main", "HEAD^")
        verify()
        self.host.current = replace(self.host.current, account="other")
        verify(3)

    def test_no_tail_and_unique_binding(self):
        self.ready()
        self.cli("pack", "--no-tail", adapter=self.host)
        self.packet("--save", adapter=self.host)
        self.assertFalse(self.host.calls)
        self.assertIn("前情", self.cli("pack", adapter=self.host))
        binding = self.host.binding
        for change in [dict(account="other"), dict(task=replace(self.host.task, task_id="b")),
                       dict(verified_predecessor=False), dict(session="new"), dict(start=8)]:
            self.host.binding = replace(binding, **change)
            self.assertNotIn("前情", self.cli("pack", adapter=self.host))
        self.host.binding = binding
        for change in [dict(same_domain=False), dict(tasks=(self.host.task, replace(self.host.task, task_id="b"))),
                       dict(tasks=(replace(self.host.task, worktree="moved"),))]:
            with patch.object(self.host, "current", replace(self.host.current, **change)):
                self.assertNotIn("前情", self.cli("pack", adapter=self.host))

    def test_tail_resources_and_injection(self):
        for messages in [[("user", "x"*8193)], [("assistant", "x"*8000)]*5, [("tool", "PRIVATE")]]:
            self.assertIsNone(host.sanitize(messages))
        text = host.sanitize([("user", "###`\033[link](http"), ("assistant", "s://PRIVATE")])
        for token in ("#", "`", "\033", "PRIVATE", "[link]"):
            self.assertNotIn(token, text)
        self.assertLessEqual(len(host.sanitize([("user", "中"*2600)]).encode()), 6144)

    def test_manual_other_tree_and_waiting(self):
        with patch("crew.manual.pending", return_value=dict(root="another", branch="elsewhere")):
            p = self.packet()
            self.assertTrue({"manual_freeze", "waiting"} <= set(p["blockers"]))
            self.assertEqual(p["tasks"][0]["worktree"], "another")
            self.assertFalse(p["can_fix"] or p["can_merge"] or p["can_review"])

    def test_authors_and_missing_trailer(self):
        self.commit("author", "Implemented-By: sub/Qwen")
        p = self.packet()["roles"]
        self.assertEqual(p["coordination"]["eligible"], ["sub/deepseek"])
        self.assertEqual(p["after_write"]["deepseek"]["mode"], "structurally_exhausted")
        self.commit("missing")
        self.assertIn("authors_or_roster", self.packet()["unknowns"])

    def test_four_modes_and_source_union(self):
        repo = Repo(self.repo)
        options = ["a/gpt", "b/Claude"]
        def classify(single=False, authors=None):
            return h.candidates(repo, NOW, options, resolver(), single, authors or set())["mode"]
        self.assertEqual(classify(True), "single_vendor")
        self.assertEqual(classify(authors={"openai", "anthropic"}), "structurally_exhausted")
        row = dict(pool="b", model="Claude", role="reviewer", ts=(NOW-HOUR/10).isoformat(),
                   wrote=False, branch=repo.branch, repo=repo.id, source="verified")
        with patch("crew.engines.source_id", return_value="verified"):
            ledger.set_cooldown(self.state, "a", NOW+HOUR, source="verified")
            for failure in ("timeout", "auth"):
                ledger.append(self.state, row | dict(result=failure, source="wrong" if failure == "auth" else "verified"))
                self.assertEqual(classify(), "normal_cross_vendor")
            ledger.append(self.state, row | dict(result="auth"))
            self.assertEqual(classify(), "temporary_unavailable")
            options.append("manual/Gemini")
            self.assertEqual(classify(), "normal_cross_vendor")
            options.pop()
            ledger.append(self.state, row | dict(result="ok", ts=NOW.isoformat()))
            self.assertEqual(classify(), "normal_cross_vendor")
            ledger.set_cooldown(self.state, "b", NOW+HOUR, source="verified")
            self.assertEqual(classify(), "temporary_unavailable")
            self.assertIsNone(self.packet()["reminder_at"])

    def test_failed_write_and_dangerous_tests(self):
        repo = Repo(self.repo)
        ledger.append(self.state, dict(pool="b", model="gpt", result="timeout", role="implementer",
                                      ts=NOW.isoformat(), wrote=True, branch=repo.branch, repo=repo.id))
        self.write("tests/unit/test_key.py", "# fake")
        self.commit("tests", "Implemented-By: c/Claude")
        p = self.packet()
        self.assertTrue(p["risky"])
        self.assertEqual(p["roles"]["authors"], ["anthropic", "openai"])
        self.assertIn("structurally_exhausted", p["blockers"])

    def test_triage_states_and_ambiguous_binding(self):
        self.ready()
        tasks = tuple(replace(self.host.task, task_id=str(i), state=state) for i, state in enumerate(host.STATES))
        p = host.triage(Repo(self.repo), replace(self.host.current, tasks=tasks), NOW.isoformat(), [])
        self.assertIsNone(p[1])
        self.assertEqual([t["state"] for t in p[0]], list(host.STATES))
        with patch.object(self.host, "bindings", return_value=[self.host.binding]*2):
            self.assertIsNone(host.tail(self.host, self.host.current, self.host.task))
        with patch.object(self.host, "inventory", return_value=replace(self.host.current, tasks=())):
            self.assertIsNone(host.tail(self.host, self.host.current, self.host.task))
        self.assertNotIn(self.host.binding, self.host.calls)

    def test_parent_swap_does_not_redirect_cleanup(self):
        with store.directory(Repo(self.repo), True) as (folder, fd):
            path = folder / ("c"*32 + ".json")
            path.touch(mode=0o600)
            def inspect(raw):
                folder.rename(folder.with_name("previous"))
                folder.mkdir(mode=0o700)
                path.write_bytes(b"keep")
                return None, True
            store.checked(fd, path.name, inspect)
            self.assertEqual(path.read_bytes(), b"keep")

    def test_save_failure_no_residue(self):
        with patch("crew.process_io.os.link", side_effect=PermissionError):
            self.cli("pack", "--save", code=3)
        with store.directory(Repo(self.repo)) as (folder, fd):
            self.assertFalse(os.listdir(fd))

    def test_nonblocking_file_boundaries(self):
        repo = Repo(self.repo)
        with store.directory(repo, True) as (folder, fd):
            path = folder / ("a"*32 + ".json")
            for kind in ("fifo", "link", "mode", "symlink"):
                if kind == "fifo":
                    os.mkfifo(path)
                elif kind == "symlink":
                    path.symlink_to(self.repo)
                else:
                    path.touch(mode=0o600)
                    if kind == "link":
                        os.link(path, folder / "alias")
                    else:
                        path.chmod(0o644)
                with self.assertRaises(PermissionError):
                    store.checked(fd, path.name, lambda raw: (None, True))
                path.unlink()

    def test_replacement_while_open(self):
        with store.directory(Repo(self.repo), True) as (folder, fd):
            path = folder / ("a"*32 + ".json")
            path.touch(mode=0o600)
            new = folder / "new"
            new.write_text("replacement")
            new.chmod(0o600)
            original = os.fstat
            def swap(file):
                info = original(file)
                if new.exists():
                    new.replace(path)
                    self.assertEqual(original(file).st_ino, info.st_ino)
                return info
            with patch("os.fstat", swap), self.assertRaises(PermissionError):
                store.checked(fd, path.name, lambda raw: (None, True))
            self.assertEqual(path.read_text(), "replacement")

    def test_directory_and_collision(self):
        root = Path.home() / ".ai-crew-handoff"
        for ancestor in (root, root / "v1"):
            ancestor.symlink_to(self.repo)
            self.cli("pack", "--save", code=3)
            ancestor.unlink()
            ancestor.mkdir(mode=0o700)
        with patch("crew.handoff_store.uuid4") as uid:
            uid.return_value.hex = "a"*32
            self.packet("--save")
            self.cli("pack", "--save", code=3)
        root.chmod(0o500)
        self.cli("pack", "--save", code=3)
        root.chmod(0o700)

    def test_isolated_bootstrap(self):
        shutil.copytree(ROOT / "scripts", self.repo / "scripts")
        launcher = ROOT / "scripts/crew/handoff_launch.py"
        script = f"""import runpy,sys
class Host:
    def inventory(self):
        raise AssertionError("adapter exposed")
launch=runpy.run_path({str(launcher)!r})['launch']
sys.exit(launch('.', {str(ROOT)!r}, ['pack','--json'], Host() if sys.argv[1]=='reject' else None,
                external=sys.argv[1]=='external'))"""
        def run(mode, code):
            r = subprocess.run([sys.executable, "-I", "-S", "-B", "-c", script, mode],
                               cwd=self.repo, capture_output=True)
            self.assertEqual(r.returncode, code, r.stderr)
        run("local", 0)
        for name in ("guard.py", "crew/status.py", "crew-cli.py", "crew/extra.py"):
            target = self.repo / "scripts" / name
            target.write_text("raise SystemExit(33)")
            self.write("scripts/crew/manifest.json", "{}")
            run("reject", 3)
            run("external", 0)
            if (ROOT / "scripts" / name).exists():
                shutil.copyfile(ROOT / "scripts" / name, target)
            else:
                target.unlink()


class Review(unittest.TestCase):
    def setUp(self):
        self.fixture = test_merge.MergeTest()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.setUp()

    def test_cancel_vs_unknown(self):
        f = self.fixture
        f.completed()
        f.interrupted("cancelled", receipt=False)
        def snapshot():
            return h.collect(f.root, NOW)[1]
        self.assertIn("restore-review", snapshot()["terminal_only"])
        self.assertIn("review_suspended", snapshot()["blockers"])
        f.interrupted("unknown", receipt=False)
        self.assertNotIn("restore-review", snapshot()["terminal_only"])
        reviews.begin(Repo(f.root), "reviewer")
        self.assertIn("unfinished_review", snapshot()["unknowns"])

    def test_late_receipt_and_partial(self):
        f = self.fixture
        row = f.completed()
        ledger.append(f.state, row | dict(partial_negative=True, attempt=2, result="quota"))
        packet = h.collect(f.root, NOW)[1]
        self.assertIn("partial_negative", packet["blockers"])
        self.assertIn("receipt_conflict", packet["unknowns"])
        self.assertFalse(packet["terminal_only"])

    def two_denials(self):
        f = self.fixture
        repo = Repo(f.root)
        def reject():
            meta = reviews.begin(repo, "risky_reviewer")
            f.review(**meta, attempt=1, digest="0"*64, verdict=False, role="risky_reviewer")
            reviews.finish(repo, meta["review_id"], "ok", list(ledger.records(f.state, repo.id, repo.branch))[-1][1])
        reject()
        reject()
        return repo, reject

    def test_unfinished_or_unknown_round_never_suggests_continue(self):
        repo, _ = self.two_denials()
        data = reviews.history(repo)
        data[-1]["continue"] = dict(head=repo.head, base=repo.base, via="tty", uid=os.getuid())
        reviews.save(repo, data)
        meta = reviews.begin(repo, "risky_reviewer")
        for reason in ("unfinished_review", "review_outcome"):
            if reason == "review_outcome":
                reviews.finish(repo, meta["review_id"], "unknown")
            packet = h.collect(repo.root, NOW)[1]
            self.assertIn(reason, packet["unknowns"])
            self.assertIn("review_stop", packet["blockers"])
            self.assertNotIn("continue-review", packet["terminal_only"])

    def test_risky_stops(self):
        f = self.fixture
        repo, reject = self.two_denials()
        self.assertIn("continue-review", h.collect(f.root, NOW)[1]["terminal_only"])
        with patch("crew.reviews.stopped", return_value=False):
            reject()
        self.assertIn("review_limit", h.collect(f.root, NOW)[1]["blockers"])


class Contracts(unittest.TestCase):
    def test_reset_requires_vendor_time(self):
        event = dict(trusted=True, source="vendor_reset", account="a", target="m", suspended=False,
                     at=(NOW+HOUR).isoformat())
        self.assertTrue(host.reset(event, "a", "m", NOW))
        for change in [dict(source="cooldown", at=(NOW+2*HOUR).isoformat()), dict(account="b"), dict(target="b"),
                       dict(at=NOW.isoformat()), dict(at="2030-01-01T12:00"), dict(suspended=True), dict(trusted=False)]:
            self.assertIsNone(host.reset(event | change, "a", "m", NOW))

    def test_bootstrap_rejects_self_certification(self):
        from crew import handoff_launch
        with redirect_stderr(io.StringIO()):
            self.assertEqual(handoff_launch.launch(ROOT, ROOT, ["pack"]), 3)

    def test_install_and_protection(self):
        fixture = test_install.InstallTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.install()
        manifest = json.loads(fixture.read(upgrade.MANIFEST))
        for module in (ROOT / "scripts/crew").glob("handoff*.py"):
            name = str(module.relative_to(ROOT))
            self.assertIn(name, manifest["files"])
            self.assertTrue(guard.rule_path(name))
