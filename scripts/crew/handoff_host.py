"""Optional trusted host interface. Never deserialize these objects from a packet."""
from dataclasses import dataclass
from datetime import datetime
import re
from typing import Protocol
import unicodedata

STATES = ("已排程", "执行中", "等用户", "已证实中断", "终态", "未知或证据冲突")
MESSAGE_LIMIT, TOTAL_LIMIT = 8192, 32768


@dataclass(frozen=True)
class Task:
    task_id: str
    project: str
    worktree: str
    branch: str
    state: str


@dataclass(frozen=True)
class Inventory:
    tasks: tuple[Task, ...]
    account: str
    receiver_session: str
    owner_epoch: str
    same_domain: bool = False
    stopped_and_cleared: bool = False  # human confirmed all three switch conditions
    plan_valid: bool = False  # host checked one-shot id, expiry, cancellation and ownership


@dataclass(frozen=True)
class Binding:
    task: Task
    account: str
    session: str
    start: int
    end: int
    verified_predecessor: bool  # host excludes review copies and unrelated ranges


class Host(Protocol):
    expected_digest: str | None

    def inventory(self) -> Inventory: ...
    def bindings(self, task: Task) -> list[Binding]: ...
    def messages(self, binding: Binding, rounds: int, per_message: int, total: int):
        """Atomically revalidate binding and range. Raise on overflow, never truncate."""
        ...
    def quota(self):
        """Return (trusted vendor reset event or None, actual target model)."""
        ...


def reset(event, account, target, now):
    if (not account or not target or not isinstance(event, dict) or event.get("trusted") is not True
            or event.get("source") != "vendor_reset" or event.get("account") != account
            or event.get("target") != target or event.get("suspended") is not False):
        return None
    try:
        when = datetime.fromisoformat(event["at"])
        if when.utcoffset() is not None and when > now:
            return when.isoformat()
    except (KeyError, ValueError, TypeError, OverflowError):
        pass
    return None


def triage(repo, inventory, stamp, unknowns):
    tasks = []
    if inventory is None:
        unknowns.extend(["external_sessions", "in_flight", "ownership"])
        return tasks, None
    active = []
    seen = set()
    for task in inventory.tasks:
        state = task.state
        if (state not in STATES or task.task_id in seen or not task.task_id
                or not task.project or not task.worktree or not task.branch):
            state = STATES[-1]
        seen.add(task.task_id)
        tasks.append(dict(task_id=task.task_id, project=task.project, worktree=task.worktree,
                          branch=task.branch, state=state, source="host", collected_at_utc=stamp))
        if state == STATES[-1]:
            unknowns.append("task_conflict")
        if state != "终态":
            active.append(task)
    if len(active) != 1 or "task_conflict" in unknowns:
        unknowns.append("unique_focus")
        return tasks, None
    task = active[0]
    if (task.project, task.worktree, task.branch) != (repo.id, str(repo.root), repo.branch):
        unknowns.append("mapping")
        return tasks, None
    return tasks, task


def sanitize(messages):
    chunks = []
    size = 0
    for role, value in messages:
        if role not in ("user", "assistant") or type(value) is not str or len(chunks) >= 10:
            return None
        if len(value) > MESSAGE_LIMIT:
            return None
        n = len(value.encode())
        size += n
        if n > MESSAGE_LIMIT or size > TOTAL_LIMIT:
            return None
        chunks.append(value)
    if not chunks:
        return None
    # No role labels or separators inside a potentially split secret.
    text = unicodedata.normalize("NFKC", "".join(chunks))
    text = "".join(c for c in text if not unicodedata.category(c).startswith("C"))
    text, redacted = re.subn(
        r"(?i)(?:sk-|gh[pousr]_|github_pat_|AKIA|bearer\b|password|token|api[_ -]?key|"
        r"secret|密码|密钥|-----BEGIN|https?://|[\w.+-]{1,128}@|[A-Za-z0-9_+/=-]{24}).*",
        "", text, flags=re.S)
    text = "".join(c if c.isalnum() or c in " ，。！？" else f"\\u{ord(c):04x}" for c in text)
    if redacted:
        text += "[已省略]"
    return text.encode()[:6144].decode("utf-8", "ignore")


def tail(host, inventory, task):
    if (not task or not inventory.same_domain or not inventory.account or not inventory.receiver_session
            or not inventory.owner_epoch):
        return None
    matches = [b for b in host.bindings(task) if b.task == task and b.account == inventory.account
               and b.verified_predecessor is True and b.session and b.session != inventory.receiver_session
               and 0 <= b.start < b.end]
    if len(matches) != 1 or host.inventory() != inventory:
        return None
    result = sanitize(host.messages(matches[0], 5, MESSAGE_LIMIT, TOTAL_LIMIT))
    return result if host.inventory() == inventory else None
