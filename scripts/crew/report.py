"""Usage statistics and consecutive-failure warnings from usage.jsonl."""
from datetime import timedelta
import fcntl
import json

from . import ledger, tables

ROLE_NAMES = {key: name for name, key in tables.ROLES.items()}
STREAK_THRESHOLD = 3


def role_name(role):
    return ROLE_NAMES.get(role, role)


def is_review(role):
    return role.endswith("reviewer")


def read_all(state):
    """Read every valid row from usage.jsonl, skipping and counting corrupt lines."""
    path = state / "usage.jsonl"
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return [], 0
    entries, bad = [], 0
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        for line in stream:
            try:
                row = json.loads(line)
                if not isinstance(row, dict):
                    raise ValueError
                ts = ledger.validate(row)
            except (ValueError, TypeError, KeyError, RecursionError):
                bad += 1
                continue
            entries.append((ts, row))
    return entries, bad


def row_tokens(row):
    valid = [row.get(k) for k in ("tokens_in", "tokens_out") if type(row.get(k)) is int and row.get(k) >= 0]
    return sum(valid) if valid else None


def format_warning(model, role, count, last_ts, tz=None):
    day = last_ts.astimezone(tz).date().isoformat()
    return f"注意：{model} 当{role_name(role)}，最近连着 {count} 次没成，最后一次是 {day}。先换一家做，忙完再查原因。"


def streaks(entries):
    """Return {(model_lower, role): (model_display, role, count, last_ts)} for streaks >= 3."""
    grouped = {}
    for ts, row in entries:
        key = (row["model"].lower(), row["role"])
        grouped.setdefault(key, []).append((ts, row))
    found = {}
    for key, items in grouped.items():
        items.sort(key=lambda pair: pair[0])
        count = 0
        last_ts = None
        display = items[-1][1]["model"]
        for ts, row in reversed(items):
            result = row["result"]
            if result == "quota":
                continue
            if result == "ok":
                break
            count += 1
            if last_ts is None:
                last_ts = ts
        if count >= STREAK_THRESHOLD:
            found[key] = (display, key[1], count, last_ts)
    return found


def streak_warning(state, model, role, tz=None):
    try:
        entries, _ = read_all(state)
    except OSError:
        return None
    info = streaks(entries).get((model.lower(), role))
    return format_warning(*info, tz=tz) if info else None


def render(state, days, now, tz=None):
    if days <= 0:
        raise ValueError("天数请填正整数")
    if now.utcoffset() is None:
        raise ValueError("当前时间请带上时区")

    entries, bad = read_all(state)
    lines = []
    if not entries:
        lines.append("还没有派活记录")
    else:
        cutoff = now - timedelta(days=days)
        recent = [(ts, row) for ts, row in entries if ts >= cutoff]
        if not recent:
            lines.append(f"最近 {days} 天没有派活记录")
        else:
            groups = {}
            for _, row in recent:
                key = (row["model"].lower(), row["role"])
                stats = groups.setdefault(key, {
                    "model": row["model"], "role": row["role"],
                    "total": 0, "ok": 0, "quota": 0, "other": 0,
                    "tokens": 0, "has_tokens": False, "passed": 0,
                })
                stats["model"] = row["model"]
                stats["total"] += 1
                result = row["result"]
                if result == "ok":
                    stats["ok"] += 1
                elif result == "quota":
                    stats["quota"] += 1
                else:
                    stats["other"] += 1
                tokens = row_tokens(row)
                if tokens is not None:
                    stats["tokens"] += tokens
                    stats["has_tokens"] = True
                if is_review(row["role"]) and row.get("verdict") is True:
                    stats["passed"] += 1

            ordered = sorted(groups.values(), key=lambda s: (-s["total"], s["model"].lower(), role_name(s["role"])))
            has_review = any(is_review(s["role"]) for s in ordered)
            headers = ["型号", "岗位", "派了几次", "成了几次", "到额度几次", "其他没成几次", "用了多少 token"]
            if has_review:
                headers.append("说通过的次数")
            lines.append("| " + " | ".join(headers) + " |")
            lines.append("|" + "---|" * len(headers))
            for s in ordered:
                cells = [
                    s["model"],
                    role_name(s["role"]),
                    str(s["total"]),
                    str(s["ok"]),
                    str(s["quota"]),
                    str(s["other"]),
                    f"{s['tokens']:,}" if s["has_tokens"] else "没有记录",
                ]
                if has_review:
                    cells.append(str(s["passed"]) if is_review(s["role"]) else "—")
                lines.append("| " + " | ".join(cells) + " |")

            total = sum(s["total"] for s in ordered)
            ok = sum(s["ok"] for s in ordered)
            fail_pct = round((total - ok) * 100 / total)
            lines.append(f"一共 {total} 次，成了 {ok} 次，没成占 {fail_pct}%")

        all_streaks = sorted(streaks(entries).values(), key=lambda item: (-item[2], item[0].lower(), role_name(item[1])))
        for item in all_streaks:
            lines.append(format_warning(*item, tz=tz))

    if bad:
        lines.append(f"有 {bad} 行记录坏了，没算进去")
    return "\n".join(lines)


def run(state, days, now):
    print(render(state, days, now))
    return 0
