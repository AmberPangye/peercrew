import fcntl
import json
import os
from datetime import datetime, timedelta
from pathlib import Path
import re
import sys
import tempfile

from .tables import POOL


def state_dir():
    return Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local/state") / "ai-crew"


def private_dir(path):
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)


def validate(row):
    for key in ("repo", "branch", "ts", "role", "pool", "model", "result"):
        if not isinstance(row[key], str) or not row[key].strip():
            raise ValueError
    ts = datetime.fromisoformat(row["ts"])
    if not re.fullmatch("[0-9a-f]{16}", row["repo"]) or not re.fullmatch(POOL, row["pool"]):
        raise ValueError
    if ts.utcoffset() != timedelta(0) or type(row["wrote"]) is not bool:
        raise ValueError
    return ts


def append(state, row):
    try:
        validate(row)
    except (KeyError, TypeError, ValueError) as e:
        raise ValueError("usage.jsonl：请填全派活记录，时间用 UTC，wrote 填 true 或 false") from e
    private_dir(state)
    with os.fdopen(os.open(state / "usage.jsonl", os.O_CREAT | os.O_RDWR | os.O_APPEND, 0o600), "a+b") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        os.fchmod(f.fileno(), 0o600)
        if f.seek(0, os.SEEK_END):
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                f.write(b"\n")
        f.write(json.dumps(row, ensure_ascii=False).encode() + b"\n")


def records(state, repo, branch):
    path = state / "usage.jsonl"
    try:
        f = path.open("rb")
    except FileNotFoundError:
        return
    with f:
        fcntl.flock(f, fcntl.LOCK_SH)
        for n, line in enumerate(f, 1):
            try:
                row = json.loads(line)
                if any(not isinstance(row[k], str) or not row[k] for k in ("repo", "branch")):
                    raise ValueError
                if (row["repo"], row["branch"]) == (repo, branch):
                    yield validate(row), row
            except (ValueError, TypeError, KeyError) as e:
                raise ValueError(f"{path} 第 {n} 行：记录损坏，请按原记录补齐后再派活") from e


def cooldown_path(state, pool):
    if not re.fullmatch(POOL, pool):
        raise ValueError("额度池名请用小写字母开头，只含小写字母、数字或短横线")
    return state / "cooldown" / pool


def set_cooldown(state, pool, end, *, source=None):
    path = cooldown_path(state, pool)
    if end.utcoffset() is None:
        raise ValueError("冷却结束时间请带上时区")
    private_dir(state)
    private_dir(path.parent)
    src_path = path.with_name(path.name + ".source")
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(end.isoformat().encode())
            f.flush()
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)
    if source:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
            try:
                f.write(source.encode())
                f.flush()
                os.replace(f.name, src_path)
            finally:
                Path(f.name).unlink(missing_ok=True)
    else:
        src_path.unlink(missing_ok=True)


def cooling(state, pool, now, *, source=None):
    if now.utcoffset() is None:
        raise ValueError("当前时间请带上时区")
    if pool == "manual":
        return None
    path = cooldown_path(state, pool)
    try:
        end = datetime.fromisoformat(path.read_text(encoding="utf-8").strip())
        if end.utcoffset() is None:
            raise ValueError
        if end <= now:
            return None
        if source is not None:
            src_path = path.with_name(path.name + ".source")
            try:
                stored = src_path.read_text(encoding="utf-8").strip()
            except FileNotFoundError:
                stored = ""
            if stored and stored != source:
                return None
        return end
    except FileNotFoundError:
        return None
    except ValueError:
        print(f"{path}：冷却时间损坏，这次按没有冷却处理", file=sys.stderr)
        return None


# Do not include timeout/fail/error/missing: a caller could spoof them via --timeout or PATH.
UNAVAILABLE_RESULTS = {"auth", "not_included"}
FAILURE_WINDOW = timedelta(minutes=30)


def _event_ts(row, fallback):
    raw = row.get("finished_ts")
    if raw is None:
        return fallback
    if not isinstance(raw, str):
        raise ValueError
    ts = datetime.fromisoformat(raw)
    if ts.utcoffset() != timedelta(0):
        raise ValueError
    return ts


def last_ok_source(state, pool):
    """Return the `source` fingerprint of the most recent `ok` entry for `pool`, or None."""
    if pool == "manual":
        return None
    path = state / "usage.jsonl"
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return None
    latest_ts = None
    latest_src = None
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        for n, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("repo"), str) or not row["repo"]:
                    raise ValueError
                ts = _event_ts(row, validate(row))
            except (ValueError, TypeError, KeyError, RecursionError) as e:
                raise ValueError(f"{path} 第 {n} 行：记录损坏，请按原记录补齐后再派活") from e
            if row["pool"] == pool and row["result"] == "ok" and isinstance(row.get("source"), str) and row["source"]:
                if latest_ts is None or ts >= latest_ts:
                    latest_ts = ts
                    latest_src = row["source"]
    return latest_src


def recent_failure(state, repo, pool, model, now, window=FAILURE_WINDOW, *, source=None):
    """Return latest failure timestamp if (repo, pool, model) failed within [now-window, now] and has no newer `ok`."""
    if now.utcoffset() is None:
        raise ValueError("当前时间请带上时区")
    if pool == "manual":
        return None
    path = state / "usage.jsonl"
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        return None
    cutoff = now - window
    target = (pool, model.lower())
    latest_fail = None
    latest_ok = None
    known_ok_ts = None
    known_ok_src = None
    with stream:
        fcntl.flock(stream, fcntl.LOCK_SH)
        for n, line in enumerate(stream, 1):
            try:
                row = json.loads(line)
                if not isinstance(row, dict) or not isinstance(row.get("repo"), str) or not row["repo"]:
                    raise ValueError
                ts = _event_ts(row, validate(row))
            except (ValueError, TypeError, KeyError, RecursionError) as e:
                raise ValueError(f"{path} 第 {n} 行：记录损坏，请按原记录补齐后再派活") from e
            if ts > now:
                continue
            if row["pool"] == pool and row["result"] == "ok" and isinstance(row.get("source"), str) and row["source"]:
                if known_ok_ts is None or ts >= known_ok_ts:
                    known_ok_ts = ts
                    known_ok_src = row["source"]
            if row["repo"] != repo or (row["pool"], row["model"].lower()) != target:
                continue
            if row["result"] == "ok":
                if latest_ok is None or ts > latest_ok:
                    latest_ok = ts
            elif row["result"] in UNAVAILABLE_RESULTS and ts >= cutoff:
                if source is not None and row.get("source") != source:
                    continue
                if latest_fail is None or ts > latest_fail:
                    latest_fail = ts
    if source is not None and known_ok_src is not None and source != known_ok_src:
        return None
    if latest_fail is not None and (latest_ok is None or latest_fail > latest_ok):
        return latest_fail
    return None
