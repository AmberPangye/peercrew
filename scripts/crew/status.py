"""Read-only handoff summary. Do not print project notes or private paths."""
from datetime import date
import re

from . import guard, ledger, manual, reviews
from .process_io import BoundaryError, read_result, OutputLimit
from .repo import Repo


def progress(root, last):
    try:
        text = read_result(root, "进度.md", limit=65536, raw=True).decode()
    except FileNotFoundError:
        return "缺失", "未知"
    except (BoundaryError, OSError, OutputLimit, UnicodeError):
        return "无法读取", "未知"
    answers = re.findall(r"^- 在等用户：[ \t]*(.*)$", text, re.M)
    stamps = re.findall(r"^- 更新：[ \t]*(\d{4}-\d\d-\d\d)", text, re.M)
    waiting = "未知"
    if answers and not any(not a.strip() or a.startswith("<") for a in answers):
        waiting = "有" if any(a.strip() != "无" for a in answers) else "无"
    try:
        dates = [date.fromisoformat(s) for s in stamps]
    except ValueError:
        dates = []
    if not dates or len(dates) != len(answers):
        return "日期待核对", waiting
    return ("可能过期" if last and min(dates) < last.astimezone().date() else "有记录"), waiting


def snapshot(cwd, *, handoff=False):
    repo = Repo(cwd)
    state = ledger.state_dir()
    dirty = repo.uncommitted()
    hidden = guard.hidden_index(repo.root)
    missing = []

    def collect(name, read, default):
        try:
            return read()
        except (OSError, ValueError):
            if not handoff:
                raise ValueError("状态记录无法核实，请先检查派活账本、审查和手交记录") from None
            missing.append(name)
            return default

    rows = collect("ledger", lambda: list(ledger.records(state, repo.id, repo.branch)), [])
    job = collect("manual", lambda: manual.pending(state, repo.id), None)
    data = collect("reviews", lambda: reviews.history(repo), [])
    if handoff and (hidden or "进度.md" in dirty):
        note, waiting = "无法读取", "未知"
    else:
        note, waiting = progress(repo.root, max((ts for ts, _ in rows), default=None))
    error = None
    try:
        row = None if missing else reviews.effective(repo, [r for _, r in rows])
    except ValueError as exc:
        error = str(exc)
        row = None
    return dict(repo=repo, dirty=dirty, hidden=hidden, job=job, data=data, rows=[r for _, r in rows],
                note=note, waiting=waiting, row=row, error=error, missing=missing)


def run(cwd):
    snap = snapshot(cwd)
    repo, dirty, hidden, job, data, note, waiting, row, error = (
        snap[k] for k in ("repo", "dirty", "hidden", "job", "data", "note", "waiting", "row", "error"))
    print(f"分支：{repo.branch}  HEAD：{repo.head}")
    if hidden:
        print("工作树：索引隐藏了文件，无法确认")
    else:
        print(f"工作树：{len(dirty)} 处未提交改动" if dirty else "工作树：干净")
    print("手交待办：" + ("有" if job else "无"))
    print(f"进度.md：{note}  待答：{waiting}")
    if data:
        last = data[-1]
        print(f"本机审查编号：{last['id']}")
        print(f"第 {last['number']} 轮 {last['role']}：{last.get('result', '未交付')}")
    conflict = False
    if error is not None:
        print(f"代码审查：{error}")
        conflict = any(word in error for word in ("冲突", "损坏", "缺失", "缺少", "不一致", "不匹配"))
    else:
        if row:
            verdict = "通过" if row.get("verdict") is True else "未通过"
            mode = "临时同家" if row.get("same_vendor_fallback") else "单家" if row.get("single_vendor_review") else "跨厂商"
            restored = "（已恢复）" if data[-1].get("restore") else ""
            print(f"代码审查：第 {row['round']} 轮 {row['model']} {mode} {verdict}{restored}")
        else:
            print("代码审查：没有可核实的新版本回执")
    if conflict:
        action = "暂停合并，人工核对冲突记录"
    elif job:
        action = "先交回或取消手动任务"
    elif dirty or hidden:
        action = "先核对未提交改动"
    elif waiting != "无" or note != "有记录":
        action = "核对进度和待答问题"
    elif not row or row.get("verdict") is not True:
        action = "核对审查要求及中断原因"
    else:
        action = "核对其余检查及人工合并要求"
    print("下一步：" + action)
    return 2 if conflict else 0
