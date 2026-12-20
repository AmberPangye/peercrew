"""Code review journal. Mutations run under the repository lock, including manual delivery."""
from datetime import UTC, datetime
import hashlib
import json
import os
import sys
from uuid import uuid4

from . import guard, ledger, manual, tables
from .process_io import output_directory, publish, read_result
from .repo import Repo

ROLES = {"reviewer", "risky_reviewer"}


def path(repo):
    key = hashlib.sha256(os.fsencode(repo.branch)).hexdigest()
    state = ledger.state_dir().resolve()
    if state.is_relative_to(repo.root) or state.is_relative_to(repo.common):
        raise ValueError("复审记录必须放在项目外")
    return state / "reviews" / repo.id / (key + ".json")


def history(repo):
    try:
        data = json.loads(path(repo).read_bytes())
        if not isinstance(data, list) or not data:
            raise ValueError
        for n, item in enumerate(data, 1):
            if (not isinstance(item, dict) or type(item.get("schema_version", 1)) is not int
                    or item.get("schema_version", 1) != 1 or item.get("number") != n or item.get("role") not in ROLES
                    or not all(isinstance(item.get(k), str) and item[k] for k in ("id", "head", "base", "at"))):
                raise ValueError
        ids = {item["id"] for item in data}
        if len(ids) != len(data):
            raise ValueError
        return data
    except FileNotFoundError:
        return []
    except ValueError as exc:
        raise ValueError("复审记录损坏，请核实后再操作") from exc


def save(repo, data):
    target = path(repo)
    ledger.private_dir(target.parent)
    with output_directory(target) as directory:
        publish(target, json.dumps(data), directory)


def now():
    return datetime.now(UTC).isoformat()


def stopped(repo, data):
    limit, _ = tables.rules(repo.trusted(tables.RULES))
    failures = 0
    for item in reversed(data):
        if item["role"] != "risky_reviewer" or not item.get("receipt"):
            continue
        if item.get("verdict") is True:
            break
        failures += 1
    if failures >= limit:
        raise ValueError("已达表 3 危险审查轮数上限，请用户裁决，不再自动派活")
    # Free-form reviews cannot reliably prove a decrease in serious findings.
    return failures >= 2


def begin(repo, role):
    data = history(repo)
    validate_ids(data, [r for _, r in ledger.records(ledger.state_dir(), repo.id, repo.branch)])
    if role == "risky_reviewer" and stopped(repo, data):
        approval = data[-1].get("continue")
        if (not isinstance(approval, dict) or approval.get("head") != repo.head or approval.get("base") != repo.base
                or approval.get("via") != "tty" or approval.get("uid") != os.getuid()):
            raise ValueError("危险代码审查达到停点，请用户核实修复情况后亲自运行 continue-review 决定是否再审一轮")
    item = dict(schema_version=1, number=len(data) + 1, id=uuid4().hex, role=role, at=now(), head=repo.head, base=repo.base)
    save(repo, data + [item])
    return {"schema_version": 1, "review_id": item["id"], "round": item["number"], "base": repo.base, "head": repo.head}


def attest(entry, output, text):
    if read_result(output.parent, output.name) != text:
        raise ValueError("审查结果未完整交付")
    entry["digest"] = hashlib.sha256(text.encode()).hexdigest()


def fingerprint(row):
    return hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest()


def finish(repo, review_id, result, row=None):
    data = history(repo)
    if not data or data[-1]["id"] != review_id:
        raise ValueError("本轮审查记录缺失或已变，请核查")
    item = data[-1]
    if item.get("result") == result and item.get("receipt") == (fingerprint(row) if row else None):
        return
    if "result" in item:
        raise ValueError("复审已结束或轮次改变，请核查")
    item.update(result=result, finished=now())
    item["partial"] = sorted({fingerprint(r) for _, r in ledger.records(ledger.state_dir(), repo.id, repo.branch)
                              if r.get("review_id") == review_id and r.get("partial_negative")})
    if row is not None:
        item.update(receipt=fingerprint(row), verdict=row.get("verdict"))
    save(repo, data)


def validate_ids(data, rows):
    by_id = {item["id"]: item for item in data}
    seen = {}
    complete = set()
    partial = {}
    for row in rows:
        if "review_id" not in row:
            continue
        rid = row["review_id"]
        item = by_id.get(rid) if isinstance(rid, str) else None
        if item is None:
            raise ValueError("复审记录缺失，已挂起")
        attempt = row.get("attempt")
        if (type(row.get("schema_version", 1)) is not int
                or row.get("schema_version") != item.get("schema_version")
                or type(attempt) is not int or attempt < 0 or row.get("round") != item["number"]
                or any(row.get(k) != item[k] for k in ("head", "base", "role"))
                or seen.setdefault((rid, attempt), row) != row):
            raise ValueError("审查记录版本或回执冲突，已挂起")
        # Cross-check old rounds too. A late denial cannot disappear behind a newer pass.
        if row.get("partial_negative"):
            partial.setdefault(rid, set()).add(fingerprint(row))
        if row["result"] == "ok":
            complete.add(rid)
        if row["result"] == "ok" and item.get("receipt") != fingerprint(row):
            raise ValueError("未对账或迟到回执冲突，请人工核查，已挂起")
    if any(sorted(partial.get(item["id"], set())) != item.get("partial", []) for item in data):
        raise ValueError("迟到或缺失的中断提示与回执冲突，请人工核查")
    if any(item.get("result") == "ok" and item["id"] not in complete for item in data):
        raise ValueError("历史已完成轮次的回执缺失，已挂起")


def verified(item, rows):
    if item.get("partial"):
        raise ValueError("本轮含部分否决，不可恢复，已挂起，请重新审查")
    if "schema_version" not in item:
        raise ValueError("旧版审查只作历史记录，请重新审查")
    attempts = {}
    for row in rows:
        if row.get("review_id") != item["id"]:
            continue
        key = row.get("attempt")
        if type(key) is not int or attempts.setdefault(key, row) != row:
            raise ValueError("同一尝试的回执冲突，已挂起")
    successes = [r for r in attempts.values() if r["result"] == "ok"]
    if len(successes) != 1 or fingerprint(successes[0]) != item.get("receipt"):
        raise ValueError("完成记录与审查回执不一致，已挂起")
    return successes[0]


def source(repo, data, rows):
    validate_ids(data, rows)
    current = data[-1]
    if current["head"] != repo.head or current["base"] != repo.base:
        raise ValueError("提交或基线已变化，请重新审查")
    if current["role"] == "reviewer" and any(
            r["head"] == repo.head and r["role"] == "risky_reviewer" for r in data):
        raise ValueError("普通审查不可替代危险代码审查，请按危险代码重审")
    interrupted = set()
    for old in reversed(data):
        if any(old[k] != current[k] for k in ("head", "base", "role")):
            raise ValueError("提交、基线或岗位有变，请重新审查")
        if old.get("result") not in {"quota", "cancelled", "network_unreachable", "service_unavailable"}:
            break
        if "schema_version" not in old:
            raise ValueError("旧版中断不能恢复，请重新审查")
        interrupted.add(old["id"])
    if not interrupted:
        raise ValueError("本轮没有可恢复的中断记录")
    if old.get("result") != "ok" or old.get("verdict") is not True:
        raise ValueError("上轮未通过或记录不完整，请重新审查")
    attempts = {}
    for row in rows:
        if row.get("review_id") in interrupted:
            key = (row["review_id"], row.get("attempt"))
            if (type(key[1]) is not int or attempts.setdefault(key, row) != row
                    or row.get("partial_negative") or row["result"] not in {"quota", "network_unreachable", "service_unavailable"}):
                raise ValueError("中断轮次出现冲突或不可恢复的回执，已挂起")
    for item in data:
        if item["id"] in interrupted and item["result"] != "cancelled" and not any(
                rid == item["id"] and r["result"] == item["result"] for (rid, _), r in attempts.items()):
            raise ValueError("中断轮次缺少对应原因的回执，不可恢复，请重新审查")
    row = verified(old, rows)
    from . import choose
    from .merge import _roster_info
    single, vendors, _, vendor_of, mismatch = _roster_info(repo, repo.base)
    if mismatch or (row.get("single_vendor_review") and not single):
        raise ValueError("单家模式或排班资格已变化，请重审")
    if vendors and vendor_of(row["model"]) not in vendors:
        raise ValueError("原审查厂商已不在排班中，请重审")
    if row.get("same_vendor_fallback") and not choose.fallback_evidence(
            repo, old["role"], None, ledger.state_dir(), datetime.now(UTC), head=repo.head):
        raise ValueError("临时同家资格已变化，请重新跨厂商审查")
    return row


def effective(repo, rows):
    data = history(repo)
    validate_ids(data, rows)
    if not data:
        return None
    item = data[-1]
    if item["head"] != repo.head or item["base"] != repo.base:
        raise ValueError("提交或基线已变，请重新审查")
    if item["role"] == "reviewer" and any(
            r["head"] == repo.head and r["role"] == "risky_reviewer" for r in data):
        raise ValueError("本次提交曾要求危险代码审查，普通审查不能覆盖，请按危险代码重审")
    if item.get("restore"):
        row = source(repo, data, rows)
        auth = item["restore"]
        if (not isinstance(auth, dict) or auth.get("round_id") != item["id"]
                or auth.get("head") != repo.head or auth.get("base") != repo.base
                or auth.get("from") != row["review_id"]
                or auth.get("via") != "tty" or auth.get("uid") != os.getuid() or not auth.get("at")):
            raise ValueError("恢复记录不匹配")
        return row
    if item.get("result") != "ok":
        raise ValueError("审查挂起，请核对状态并重审，或由用户恢复符合条件的上次通过")
    return verified(item, rows)


def decide(cwd, *, resume=False):
    from .dispatch import check_not_child, write_lock
    check_not_child()
    with write_lock(Repo(cwd, load_base=False)):
        repo = Repo(cwd)
        state = ledger.state_dir()
        manual.refuse_second(state, repo.id)
        data = history(repo)
        if not data or (not resume and data[-1].get("restore")) or repo.uncommitted() or guard.hidden_index(repo.root):
            raise ValueError("没有待恢复的复审或待确认的停点，或工作区不干净")
        rows = [r for _, r in ledger.records(state, repo.id, repo.branch)]
        current = data[-1]
        print(f"{repo.root} {repo.branch} {repo.head} 基线 {repo.base}")
        if resume:
            validate_ids(data, rows)
            if not stopped(repo, data):
                raise ValueError("当前没有需要用户确认的危险审查停点")
            prior = current.get("continue")
            if isinstance(prior, dict) and prior.get("head") == repo.head and prior.get("base") == repo.base:
                raise ValueError("本次已确认，请派危险代码审查")
            phrase = f"再审 {repo.head[:12]} {current['id'][:12]}"
            print("连续未通过，无法确认高危问题是否减少。请先核对修复情况。")
            print("可停止或再派一轮危险审查，派活会消耗会员额度。确认不会清除否决，也不批准合并。")
        else:
            old = source(repo, data, rows)
            phrase = f"恢复 {old['review_id'][:12]} {current['id'][:12]}"
            print(f"第 {current['number']} 轮中断（{current['result']}）。上轮 {old['model']} 通过。")
            print("可等待或重审。恢复会少一次检查，可能漏掉问题，其他条件满足后可自动合并。")
        try:
            confirmed = sys.stdin.isatty() and sys.stdout.isatty() and input(
                f"仅限用户本人输入「{phrase}」确认，回车保持挂起：") == phrase
        except (EOFError, KeyboardInterrupt):
            confirmed = False
        if not confirmed:
            raise ValueError("未获本人确认，保持挂起")
        check = Repo(cwd)
        if ((check.branch, check.head, check.base) != (repo.branch, repo.head, repo.base)
                or check.uncommitted() or guard.hidden_index(check.root) or history(repo) != data):
            raise ValueError("确认期间项目有变，保持挂起")
        if resume:
            current["continue"] = {"head": repo.head, "base": repo.base, "at": now(), "uid": os.getuid(), "via": "tty"}
            save(repo, data)
            print("已允许对这次提交再派一轮危险审查，仍需取得通过结论。")
            return 0
        source(check, data, [r for _, r in ledger.records(state, repo.id, repo.branch)])
        current["restore"] = {"from": old["review_id"], "round_id": current["id"],
                              "head": repo.head, "base": repo.base, "reason": current["result"],
                              "at": now(), "uid": os.getuid(), "via": "tty"}
        save(repo, data)
        print("已恢复上次通过。合并前仍须核验其余条件。")
        return 0
