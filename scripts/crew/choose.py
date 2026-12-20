from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache, partial

from . import engines, ledger, tables

from .tables import ROSTER, role_key
from .vendors import resolver


def review_row(role):
    return "risky_reviewer" if role == "risky_implementer" else "reviewer"


def roster_vendors(roster, vendor_of=None):
    vendor_of = vendor_of or resolver()
    return {vendor_of(c) for role in ("implementer", "chores", "risky_implementer", "reviewer", "risky_reviewer", "researcher")
            for c in roster.get(role, ())}


def is_single_vendor(roster, vendor_of=None):
    return len(roster_vendors(roster, vendor_of)) == 1


def roster_pools(roster):
    from . import make_roster
    return {make_roster.needs(c) for role in ("implementer", "chores", "risky_implementer", "reviewer", "risky_reviewer", "researcher")
            for c in roster.get(role, ())}


def roster_pairs(roster, vendor_of=None):
    from . import make_roster
    vendor_of = vendor_of or resolver()
    return {(make_roster.needs(c), vendor_of(c))
            for role in ("implementer", "chores", "risky_implementer", "reviewer", "risky_reviewer", "researcher")
            for c in roster.get(role, ())}


def _custom_vendors(repo, base):
    text = repo.file_at(base, tables.VENDORS)
    if not text:
        return set()
    try:
        return {row[1].strip().lower()
                for _, _, _, rows in tables.tables(text, tables.VENDORS, {"型号开头", "model prefix"})
                for _, row in rows if len(row) >= 2 and row[1].strip()}
    except ValueError:
        return set()


def roster_consistency(repo, base, roster, vendor_of=None):
    """Return (single_vendor, mismatch_reason) by comparing Table 2 against Table 1 on `base`."""
    vendor_of = vendor_of or resolver()
    vendors = roster_vendors(roster, vendor_of)
    from . import make_roster
    sub_text = repo.file_at(base, make_roster.SUBSCRIPTIONS)
    if sub_text is None:
        return False, None
    try:
        have, _ = make_roster.pools(sub_text)
        sub_vendors = {vendor_of(make_roster.PLANS[item][1] if item in make_roster.PLANS else item) for item in have}
    except ValueError:
        return False, "表 1（我的订阅）格式有误，无法核对厂商"
    if not sub_vendors:
        return False, "表 1（我的订阅）里没有可用的会员，与排班表不一致"
    if len(sub_vendors) == 1:
        if vendors != sub_vendors or not (roster_pools(roster) <= set(have)):
            return False, "表 1 只有一家会员，但排班表包含表 1 以外的厂商或工具"
        return True, None
    if len(vendors) < 2:
        return False, "表 1 有多家会员，但排班表只剩一家厂商"
    extra = vendors - sub_vendors - _custom_vendors(repo, base)
    if extra:
        return False, f"排班表包含表 1 里没有的厂商（{'、'.join(sorted(extra))}），请重新排班或补到表 1"
    return False, None


def repo_single_vendor(repo, base, roster, vendor_of=None):
    """Single-vendor mode applies only when Table 1 and Table 2 both exist and name the same single vendor."""
    single, mismatch = roster_consistency(repo, base, roster, vendor_of)
    return single and mismatch is None


def check_roster(roster, vendor_of=None, *, allow_single=None):
    vendor_of = vendor_of or resolver()
    for role in ("implementer", "chores", "risky_implementer"):
        review = review_row(role)
        reviewers = {vendor_of(c) for c in roster[review]}
        if not reviewers:
            line = f" 第 {roster.lines[review]} 行" if hasattr(roster, "lines") else ""
            raise ValueError(f"{ROSTER}{line}：请给 {review} 岗位至少填一个候选")
    single = is_single_vendor(roster, vendor_of) if allow_single is None else allow_single
    if single and is_single_vendor(roster, vendor_of):
        return
    for role in ("implementer", "chores", "risky_implementer"):
        review = review_row(role)
        reviewers = {vendor_of(c) for c in roster[review]}
        for candidate in roster[role]:
            if not reviewers - {vendor_of(candidate)}:
                line = f" 第 {roster.lines[role]} 行" if hasattr(roster, "lines") else ""
                raise ValueError(f"{ROSTER}{line} 的 {role} 岗位：{candidate} 写完没人能审，请在 {review} 行加另一家厂商")


@dataclass
class Selection:
    candidates: list[str]
    reasons: list[str]
    earliest: datetime | None
    fallback: bool = False
    evidence: tuple[str, ...] = ()


def roster_row(role, risky):
    role = role_key(role)
    if risky and role == "chores":
        raise ValueError("危险代码不能派给体力活，请选危险代码实现")
    return "risky_" + role if risky and role in {"implementer", "reviewer"} else role


def conflict(row, model, roster, authors, vendor_of, *, single=None, allow_same_vendor=False):
    """Why this model's company may not take the job, or None."""
    if single is None:
        single = is_single_vendor(roster, vendor_of)
    if single:
        return None
    vendor = vendor_of(model)
    if row.endswith("reviewer"):
        if allow_same_vendor:
            return None
        return f"{vendor} 在本分支写过，不能审" if vendor in authors else None
    reviewers = {vendor_of(c) for c in roster[review_row(row)]}
    return None if reviewers - authors - {vendor} else "这家再写，就没有其他厂商能审了"


def _pool_model(candidate):
    pool, rest = candidate.split("/", 1)
    return pool, rest.partition("@")[0]


def choose(role, risky, roster, authors, vendor_of, cooling, *, allow_same_vendor=False, failed=None,
           single=None, fallback_authors=None):
    role = roster_row(role, risky)
    if single is None:
        single = is_single_vendor(roster, vendor_of)
    if allow_same_vendor and not role.endswith("reviewer"):
        raise ValueError("只有审查岗位能用 --allow-same-vendor 临时降级")
    selected, reasons, waits = [], [], []
    for row in ([role, "implementer"] if role == "chores" else [role]):
        healthy_row, failed_row = [], []
        for candidate in roster[row]:
            if reason := conflict(row, candidate, roster, authors, vendor_of, single=single):
                reasons.append(f"{candidate}：{reason}")
            elif (end := cooling(candidate.split("/")[0])) is not None:
                waits.append(end)
                reasons.append(f"{candidate}：额度池要等到 {end.astimezone():%Y-%m-%d %H:%M:%S %Z}")
            else:
                pool, model = _pool_model(candidate)
                if not allow_same_vendor and failed and (ts := failed(pool, model)) is not None:
                    reasons.append(f"{candidate}：最近一次调用失败（{ts.astimezone():%Y-%m-%d %H:%M:%S %Z}），先跳过试下一位")
                    failed_row.append(candidate)
                else:
                    healthy_row.append(candidate)
        selected = healthy_row or failed_row
        if selected:
            break
        if row == "chores":
            reasons.append("体力活暂时无人可派，接着看实现岗位")
    if not allow_same_vendor or single:
        return Selection(selected, reasons, min(waits, default=None))
    check_authors = authors if fallback_authors is None else fallback_authors
    other_candidates = [c for c in roster[role] if vendor_of(c) not in check_authors]
    if not other_candidates:
        raise ValueError("排班里的所有厂商都已在本分支写过，无法按「另一家不可用」降级审查；请从主分支开新分支重做或由用户决定")
    healthy, evidence = [], []
    for candidate in other_candidates:
        pool, model = _pool_model(candidate)
        if (end := cooling(pool)) is not None:
            evidence.append(f"cool:{pool}:{end.isoformat()}")
            continue
        if failed and (ts := failed(pool, model)) is not None:
            reasons.append(f"{candidate}：最近一次调用失败（{ts.astimezone():%Y-%m-%d %H:%M:%S %Z}），暂时不可用")
            evidence.append(f"fail:{pool}:{model.lower()}:{ts.isoformat()}")
            continue
        healthy.append(candidate)
    if healthy:
        raise ValueError(f"还有另一家可用（{'、'.join(healthy)}），不能降级成同一家审；请去掉 --allow-same-vendor 正常派审")
    fallback_selected, fallback_waits = [], []
    for candidate in roster[role]:
        if vendor_of(candidate) not in check_authors:
            continue
        if (end := cooling(candidate.split("/")[0])) is not None:
            fallback_waits.append(end)
            reasons.append(f"{candidate}：额度池要等到 {end.astimezone():%Y-%m-%d %H:%M:%S %Z}")
        else:
            fallback_selected.append(candidate)
    if fallback_selected:
        reasons.append("其他厂商暂时不可用，已按临时降级允许同一家另开干净窗口审查")
    return Selection(fallback_selected, reasons, min([*waits, *fallback_waits], default=None),
                     fallback=bool(fallback_selected), evidence=tuple(sorted(evidence)))


@dataclass
class Prepared:
    selection: Selection
    risky: bool
    danger: dict
    authors: set
    quota_wait: timedelta
    single_vendor: bool = False
    sole_vendor: str | None = None
    roster_mismatch: str | None = None


def load_roster(repo, base):
    vendor_of = resolver(repo.file_at(base, tables.VENDORS))
    return tables.roster(repo.file_at(base, tables.ROSTER) or "", vendor_of), vendor_of


def _verified_checkers(repo, state, now, *, strict_source=False):
    src_of = cache(lambda pool: engines.source_id(pool, repo.root))
    ok_src = cache(lambda pool: ledger.last_ok_source(state, pool))

    @cache
    def cooling(pool):
        if pool == "manual":
            return None
        src = src_of(pool)
        if strict_source and src is None:
            return None
        known = ok_src(pool)
        if src is not None and known is not None and src != known:
            return None
        return ledger.cooling(state, pool, now, source=src)

    @cache
    def failed(pool, model):
        if pool == "manual":
            return None
        src = src_of(pool)
        if strict_source and src is None:
            return None
        return ledger.recent_failure(state, repo.id, pool, model, now, source=src)

    return cooling, failed


def fallback_evidence(repo, role, lead, state, now, *, head=None, worktree=False):
    """Return sorted unavailability evidence when all other-vendor reviewers are unavailable, else None."""
    roster, vendor_of = load_roster(repo, repo.base)
    single, mismatch = roster_consistency(repo, repo.base, roster, vendor_of)
    if single or mismatch is not None:
        return None
    authors = repo.authors(state, vendor_of, lead, head=head, worktree=worktree)
    other = [c for c in roster[role] if vendor_of(c) not in authors]
    if not other:
        return None
    return unavailable(repo, state, now, other)


def unavailable(repo, state, now, other):
    cooling, failed = _verified_checkers(repo, state, now, strict_source=True)
    evidence = []
    for candidate in other:
        pool, model = _pool_model(candidate)
        if (end := cooling(pool)) is not None:
            evidence.append(f"cool:{pool}:{end.isoformat()}")
            continue
        if (ts := failed(pool, model)) is not None:
            evidence.append(f"fail:{pool}:{model.lower()}:{ts.isoformat()}")
            continue
        return None
    return tuple(sorted(evidence))


def prepare(repo, role, requested_risk, lead, state, now, *, head=None, fork=None, worktree=True,
            allow_same_vendor=False, code_review=False):
    roster, vendor_of = load_roster(repo, repo.base)
    _, quota_wait = tables.rules(repo.trusted(tables.RULES))
    single, mismatch = roster_consistency(repo, repo.base, roster, vendor_of)
    if mismatch is not None:
        raise ValueError(f"表 1 和表 2 不一致（{mismatch}），已停止派活；请先修正表 1/表 2 并合并进主分支")
    check_roster(roster, vendor_of, allow_single=single)
    groups = repo.danger(head, worktree=worktree)
    patterns = groups["code"] | groups["tests"]
    risky = requested_risk or role_key(role).startswith("risky_") or any(
        tables.matches(p, patterns) for p in repo.changes(head, fork, worktree=worktree))
    authors = repo.authors(state, vendor_of, lead, head=head, worktree=worktree)
    fallback_authors = authors
    if code_review and allow_same_vendor:
        strict = repo.authors(state, vendor_of, None, head=head, worktree=worktree)
        if strict:
            fallback_authors = strict
    cooling, failed = _verified_checkers(repo, state, now, strict_source=allow_same_vendor)
    selection = choose(role, risky, roster, authors, vendor_of, cooling,
                       allow_same_vendor=allow_same_vendor, failed=failed, single=single,
                       fallback_authors=fallback_authors)
    sole = next(iter(roster_vendors(roster, vendor_of))) if single else None
    return Prepared(selection, risky, groups, authors, quota_wait, single, sole, mismatch)
