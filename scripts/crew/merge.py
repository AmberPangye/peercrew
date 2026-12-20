"""Merge the current branch once another company has passed it. Changes to the rules wait for the person."""
import json
import os
from pathlib import PurePosixPath
import subprocess

from . import choose, guard, ledger, skips, tables, reviews as journal
from .repo import Repo, git_bytes, run_git
from .vendors import resolver

WORKFLOW = "ai-crew 检查"  # the name in templates/github/crew.yml
FIELDS = "number,url,state,isDraft,baseRefName,headRefOid,mergeable,isCrossRepository,statusCheckRollup"
FOR_THE_PERSON = 9


def gh(repo, *args):
    try:
        return subprocess.run(["gh", *args], cwd=repo.root, stdin=subprocess.DEVNULL, capture_output=True,
                              encoding="utf-8", errors="replace", timeout=60)
    except FileNotFoundError as e:
        raise ValueError("还没装 gh，请跑一下 bash scripts/checkup.sh") from e
    except subprocess.TimeoutExpired as e:
        raise ValueError("GitHub 没反应，看看网络，等一会儿再试") from e


def pull_request(repo, origin, head):
    done = gh(repo, "pr", "list", "--repo", origin, "--head", repo.branch, "--base", "main",
              "--state", "open", "--json", FIELDS)
    if done.returncode:
        raise ValueError("连不上 GitHub，或者没登录，请跑一下 bash scripts/checkup.sh")
    prs = [pr for pr in json.loads(done.stdout)
           if pr["state"] == "OPEN" and pr["baseRefName"] == "main" and not pr["isCrossRepository"]]
    if not prs:
        raise ValueError("这个分支还没有合并请求，请先开一个")
    pr = prs[0]
    if pr["isDraft"]:
        raise ValueError("合并请求还是草稿，请先改成可以合并")
    if pr["headRefOid"] != head:
        raise ValueError("GitHub 上的和这里的不是同一版，请先推上去")
    if pr["mergeable"] == "CONFLICTING":
        raise ValueError("和主分支冲突，请先解决")
    if pr["mergeable"] != "MERGEABLE":
        raise ValueError("GitHub 还在算能不能合并，等一会儿再试")
    return pr


def required_checks(text):
    names = set()
    found = False
    for _, _, _, rows in tables.tables(text or "", tables.RULES, {"必跑检查"}):
        found = True
        for _, row in rows:
            workflow, _, task = row[0].strip("`").partition("/")
            if not workflow.strip() or not task.strip():
                raise ValueError("必跑检查请填 工作流/任务")
            names.add(f"{workflow.strip()}/{task.strip()}")
    if not found and "## 合并前必跑的检查" in (text or ""):
        raise ValueError("表 3 的必跑检查表损坏，请核对主分支")
    return names


def check_checks(checks, required=()):
    missing = set(required)
    waiting, failed, ours, skipped_suite = [], [], False, False
    for check in checks:
        name = check.get("name") or check.get("context") or "没有名字的检查"
        if check.get("__typename") == "StatusContext":
            done, passed = check["state"] not in {"PENDING", "EXPECTED"}, check["state"] == "SUCCESS"
        else:
            done, passed = check["status"] == "COMPLETED", check["conclusion"] in {"SUCCESS", "NEUTRAL", "SKIPPED"}
            key = f"{check.get('workflowName')}/{name}"
            if check.get("workflowName") and key in required:
                passed = check["conclusion"] == "SUCCESS"
                missing.discard(key)
            if check.get("workflowName") == WORKFLOW:
                ours |= check["conclusion"] == "SUCCESS"
                skipped_suite |= check["conclusion"] in {"NEUTRAL", "SKIPPED"}
        if not done:
            waiting.append(name)
        elif not passed:
            failed.append(name)
    if failed:
        raise ValueError("检查没过：" + "、".join(failed))
    if waiting:
        raise ValueError("检查还没跑完，等一会儿再试")
    if missing:
        raise ValueError("缺少必跑检查：" + "、".join(sorted(missing)))
    if not ours or skipped_suite:
        raise ValueError(f"GitHub 上还没跑「{WORKFLOW}」：刚推上去的等一会儿再试，一直没有就看看为什么")


def _roster_info(repo, base):
    vendor_of = resolver(repo.trusted(tables.VENDORS))
    text = repo.file_at(base, tables.ROSTER)
    if text is None:
        return False, set(), set(), vendor_of, None
    try:
        roster = tables.roster(text, vendor_of)
    except ValueError as exc:
        return False, set(), set(), vendor_of, f"排班表无法解析（{exc}）"
    single, mismatch = choose.roster_consistency(repo, base, roster, vendor_of)
    return single, choose.roster_vendors(roster, vendor_of), choose.roster_pairs(roster, vendor_of), vendor_of, mismatch


def _alters_roster_trust(repo, head, base_vendors, base_pairs, vendor_of):
    if not base_vendors:
        return False
    text = repo.file_at(head, tables.ROSTER)
    if text is None:
        return True
    try:
        head_roster = tables.roster(text, vendor_of)
        head_vendors = choose.roster_vendors(head_roster, vendor_of)
        head_pairs = choose.roster_pairs(head_roster, vendor_of)
    except ValueError:
        return True
    return head_pairs != base_pairs or len(head_vendors) < 2


def _branch_has_active_fallback(state, repo, head):
    """True when the latest ok code (at head), spec, or plan review on this branch used temporary fallback."""
    rows = [row for _, row in ledger.records(state, repo.id, repo.branch)
            if row["role"] in {"reviewer", "risky_reviewer"} and row["result"] == "ok"
            and row.get("doc_review") is not True]
    code_reviews = [r for r in rows if r.get("head") == head and r.get("clean") is True]
    groups = [code_reviews] + [[r for r in rows if r.get(flag) is True] for flag in ("spec_review", "plan_review")]
    for role in journal.ROLES:
        for group in groups:
            tagged = [r for r in group if r["role"] == role]
            if tagged and tagged[-1].get("same_vendor_fallback") is True:
                return True
    return False


def check_review(repo, files, head, danger, always, *, single=False, allowed_vendors=None):
    risky = any(tables.matches(path, danger["code"] | danger["tests"]) for path in files)
    state = ledger.state_dir()
    active_fallback = _branch_has_active_fallback(state, repo, head)
    if not journal.history(repo) and files and not risky and not always and all(PurePosixPath(path.lower()).suffix in {".md", ".txt"} for path in files):
        return False, False, active_fallback, False
    vendor_of = resolver(repo.trusted(tables.VENDORS))
    roles = {"risky_reviewer"} if risky else {"reviewer", "risky_reviewer"}
    rows = list(ledger.records(state, repo.id, repo.branch))
    last = journal.effective(repo, [r for _, r in rows])
    if last is None:
        legacy = [(ts, r) for ts, r in rows if r["role"] in roles
                  and (r.get("head") == head or (not r.get("head") and r["result"] != "ok"))
                  and not any(r.get(k) for k in ("doc_review", "spec_review", "plan_review"))]
        if any(a[0] > b[0] for a, b in zip(legacy, legacy[1:])):
            raise ValueError("旧版审查回执乱序，请重新审查")
        if legacy and legacy[-1][1]["result"] != "ok" and any(r["result"] == "ok" and r.get("clean") for _, r in legacy):
            raise ValueError("复审未完成，已挂起")
        last = legacy[-1][1] if legacy else None
    if not last or last["role"] not in roles or last["result"] != "ok" or last.get("clean") is not True:
        who = "独立" if single else "另一家"
        raise ValueError(f"这一版还没有{who}审过，请派{'危险代码' if risky else ''}审查")
    if last.get("verdict") is not True:
        raise ValueError("审查没说通过，请改好再审")
    reviewer_vendor = vendor_of(last["model"])
    if single and allowed_vendors and reviewer_vendor not in allowed_vendors:
        raise ValueError("单家模式下审查型号必须属于排班里的唯一厂商，请重新审查")
    fallback = (last.get("same_vendor_fallback") is True) or active_fallback
    single_review = last.get("single_vendor_review") is True
    same_vendor = reviewer_vendor in repo.authors(state, vendor_of, head=head, worktree=False)
    if same_vendor and not single and not fallback and not single_review:
        raise ValueError("写的和审的是同一家，请换一家审")
    return risky, same_vendor, fallback, single_review


def run(cwd):
    from .dispatch import write_lock
    from .manual import refuse_second
    repo = Repo(cwd, load_base=False)
    with write_lock(repo):
        refuse_second(ledger.state_dir(), repo.id)
        return _locked(cwd)


def _locked(cwd):
    repo = Repo(cwd, load_base=False)
    if repo.local:
        raise ValueError("项目还没放上 GitHub，合并不了")
    if repo.branch == "main":
        raise ValueError("现在就在 main 上，请先切到要合并的分支")
    if repo.uncommitted():
        raise ValueError("还有没存档的改动，请先提交并推上去")

    def fetch():
        try:
            result = run_git(repo.root, "fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main", timeout=60)
        except subprocess.TimeoutExpired as exc:
            raise ValueError("更新主分支超时，请稍后重试") from exc
        if result.returncode:
            raise ValueError("Git 无法完成 fetch，请检查网络和仓库权限")

    fetch()
    repo = Repo(cwd)
    head, base, fork = repo.head, repo.base, repo.fork

    def check_unchanged():
        if (repo.git("branch", "--show-current").strip() != repo.branch
                or repo.git("rev-parse", "HEAD").strip() != head or repo.uncommitted()):
            raise ValueError("核对的时候项目变了，请再跑一次")

    origin = repo.git("remote", "get-url", "origin").strip()
    pr = pull_request(repo, origin, head)
    files = repo.changes(head, fork, worktree=False)
    danger = repo.danger(head, worktree=False)
    sub_paths = {os.fsdecode(p) for rev in (fork, head)
                 for p in guard.submodules(git_bytes(repo.root, "ls-tree", "-r", "-z", rev))}
    single, base_vendors, base_pairs, vendor_of, mismatch = _roster_info(repo, base)
    delegated = tables.delegated(repo.trusted(tables.RULES)) and not single and not mismatch
    small = {path for path in files if delegated and (
        (path == tables.ROSTER and not _alters_roster_trust(repo, head, base_vendors, base_pairs, vendor_of))
        or path.startswith("templates/岗位/")
    )}
    manual_files = [path for path in files if path in sub_paths or tables.matches(path, danger["person"])
                    or guard.rule_path(path) and path not in small]
    trusted_rules = repo.trusted(tables.RULES)
    if not (trusted_rules or "").strip():
        manual_files.append("主分支缺表 3，首次安装需本人核对")
    required = required_checks(trusted_rules)
    check_checks(pr["statusCheckRollup"], required)
    if findings := skips.check_repo(repo.root, (fork, head), untracked=False):
        raise ValueError(skips.format_findings(findings))
    for_person = manual_files or "**" in danger["person"]
    risky, same_vendor, fallback, single_review = check_review(
        repo, files, head, danger, always=bool(small or for_person),
        single=single, allowed_vendors=base_vendors)
    if for_person:
        print("\n".join([f"改到了要用户自己合并的文件：{pr['url']}", *manual_files]))
        return FOR_THE_PERSON
    if mismatch:
        print(f"表 1 和表 2 不一致（{mismatch}），请你自己核对并确认后合并：{pr['url']}")
        return FOR_THE_PERSON
    if single_review and not single:
        print(f"本次审查是在单家模式下做的，现在已升级为多家会员，请重新跨厂商审查或自己确认后合并：{pr['url']}")
        return FOR_THE_PERSON
    if fallback or (same_vendor and not single):
        print(f"本次为临时同家审查（另一家当时不可用），请你自己确认后合并：{pr['url']}")
        return FOR_THE_PERSON
    if (single or single_review) and risky:
        print(f"本次改动涉及危险代码，且处于单家模式（未跨厂商审查），请你自己确认后合并：{pr['url']}")
        return FOR_THE_PERSON
    check_unchanged()
    pr2 = pull_request(repo, origin, head)
    if pr2["number"] != pr["number"]:
        raise ValueError("主分支或合并请求刚变了，请再跑一次")
    check_checks(pr2["statusCheckRollup"], required)
    fetch()
    if repo.git("rev-parse", repo.base_ref).strip() != base:
        raise ValueError("主分支或合并请求刚变了，请再跑一次")
    check_unchanged()
    if check_review(repo, files, head, danger, always=bool(small or for_person),
                    single=single, allowed_vendors=base_vendors) != (risky, same_vendor, fallback, single_review):
        raise ValueError("审查状态变化，请重新核对")
    if gh(repo, "pr", "merge", str(pr["number"]), "--repo", origin, "--merge", "--match-head-commit", head).returncode:
        raise ValueError(f"GitHub 没让合并，请再跑一次；还是不行，就打开看看：{pr['url']}")
    print(f"合并好了（本次为同家另开窗口审查）：{pr['url']}" if (same_vendor or single or single_review) else f"合并好了：{pr['url']}")
    return 0
