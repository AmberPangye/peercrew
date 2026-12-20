import re
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo, available_timezones


def classify(diagnostic):
    text = diagnostic.replace("’", "'")
    if re.search(r"\bnot included in (?:your|the)\b[^\n.]{0,100}\b(?:usage|plan)\b", text, re.I):
        return "not_included"
    for kind, code, phrases in (
        ("auth", "401", r"\b(?:unauthorized|not logged in|please run /login|token (?:has )?expired|invalid[ _]api[ _]key|authentication[ _](?:failed|error)|invalid_grant|"
                         r"account (?:is )?(?:on hold|suspended|restricted|disabled|banned)|can't use claude code)\b|请先登录|登录已过期"),
        ("quota", "429", r"\b(?:rate[ _-]limit(?:ed|_error)?|usage limit|\d+[ -]hour limit reached|you(?:'ve| have) hit your limit|session limit|"
                         r"quota[ _]exceeded|rate_limit_exceeded|resource[ _]exhausted|insufficient_quota|insufficient balance|arrearage|too many requests)\b|余额不足|额度(?:已)?用完")):
        status = (rf"^\s*(?:{code}(?:\s*$|:)|\({code}\))|"
                  rf"""\b(?:http(?:/[\d.]+)?|status(?:[ _]?code)?|(?:http)?error(?:[ _]?code)?|code)[\s:="'(]+{code}\b""")
        if re.search(phrases, text, re.I) or re.search(status, text, re.I | re.M):
            return kind
    return None


UNIT = r"(\d+)\s*(days?|d|hours?|hrs?|h|minutes?|mins?|m|seconds?|secs?|s)(?![a-z])"
DURATION = UNIT + r"(?:[ \t]*(?:,[ \t]*)?(?:and[ \t]+)?" + UNIT + r")*"
CUE = r"""\b(try again (?:at|in)|retry (?:at|in)|resets?(?:[ _](?:at|in|on|after))?|retry[-_ ]after|until)\b["':= \t]*(?:about[ \t]+)?~?[ \t]*"""
CLOCK = r"(\d{1,2})(?::(\d{2})(?::(\d{2}))?)?[ \t]*(am|pm)?"
ZONE = r"(?:[ \t]*(\((?:utc|gmt|z)\)|utc|gmt|z|\([a-z_]+(?:/[a-z0-9_+-]+)+\)))?"
END = r"""(?=[ \t]*(?:$|[\r\n;})!"'，。；！）]|,(?!\d)|\.(?!\d)))"""
NUMBER_END = r"""(?=[ \t]*(?:,(?!\d)|[}\r\n"']|\.(?!\d)|$))"""
MONTHS = "jan feb mar apr may jun jul aug sep oct nov dec".split()


def zone_of(text, local):
    if not text:
        return local
    name = text.strip("()")
    if "/" not in name:
        return UTC
    # The text was lowercased, and zone names are files: Linux tells upper case from lower.
    for zone in available_timezones():
        if zone.lower() == name:
            return ZoneInfo(zone)
    raise ValueError(name)


def relative_duration(value, now):
    m = re.match(DURATION + END, value)
    if m:
        seconds = sum(int(n) * {"d": 86400, "h": 3600, "m": 60, "s": 1}[u[0]]
                      for n, u in re.findall(UNIT, m[0]))
        return now + timedelta(seconds=seconds)


def after_cue(cue, value, now, local):
    if cue.endswith("in"):
        return relative_duration(value, now)
    if "after" in cue and (m := re.match(r"(\d+)" + NUMBER_END, value)):
        return now + timedelta(seconds=int(m[1]))
    m = re.match(r"(\d{4}-\d\d-\d\d[t ]\d\d:\d\d(?::\d\d(?:\.\d+)?)?(?:[+-]\d\d:?\d\d)?)" + ZONE + END, value)
    if m:
        end = datetime.fromisoformat(m[1])
        if end.tzinfo and m[2]:
            return None
        return end if end.tzinfo else end.replace(tzinfo=zone_of(m[2], local))
    m = re.match(r"(\d{13}|\d{10})" + NUMBER_END, value)
    if m:
        return datetime.fromtimestamp(int(m[0]) / (1000 if len(m[0]) == 13 else 1), UTC)
    m = re.match(r"(?:([a-z]{3,9}) (\d{1,2}),? (?:(\d{4}),? )?(?:at )?)?" + CLOCK + ZONE + END, value)
    if m:
        month, day, year, hour, minute, second, ampm, zone = m.groups()
        h = int(hour)
        if not (minute or ampm) or (ampm and not 1 <= h <= 12):
            return None
        today = now.astimezone(zone_of(zone, local))
        date = today
        if month:
            date = today.replace(year=int(year or today.year), month=MONTHS.index(month[:3]) + 1, day=int(day))
        end = date.replace(hour=(h % 12 + 12 * (ampm == "pm")) if ampm else h,
                           minute=int(minute or 0), second=int(second or 0), microsecond=0)
        if month:
            # In late December, a date in January is next year's.
            return end.replace(year=end.year + 1) if not year and today - end > timedelta(days=180) else end
        # A service can refuse for a moment after the time it named: that reset is now, not a day away.
        since = (today - end) % timedelta(days=1)
        return now + timedelta(minutes=2) if since <= timedelta(minutes=15) else today - since + timedelta(days=1)
    return relative_duration(value, now)


def reset_time(text, now, local):
    text = text.strip().lower()
    for cue in re.finditer(CUE, text):
        try:
            end = after_cue(cue[1], text[cue.end():], now, local)
        except (ValueError, OverflowError, OSError):
            continue
        if end is not None:
            return end
    m = re.search(r"(?<![\d.+-])(?=\d)(?:(\d+)\s*天\s*)?(?:(\d+)\s*小时\s*)?(?:(\d+)\s*分钟\s*)?(?:(\d+)\s*秒\s*)?后", text)
    if m:
        days, hours, minutes, seconds = (int(n or 0) for n in m.groups())
        return now + timedelta(days=days, hours=hours, minutes=minutes, seconds=seconds)
    return relative_duration(text, now)


def cooldown_end(text, now, default, local_tz):
    now = now.astimezone(UTC)
    try:
        end = reset_time(text, now, local_tz)
        if end is not None:
            end = end.astimezone(UTC)
            if now < end <= now + timedelta(days=7):
                return max(now + timedelta(seconds=60), end)
    except (ValueError, OverflowError, OSError):
        pass
    return now + default
