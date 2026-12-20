"""读取 Markdown 表格，保留原文件行号供报错使用。"""
from datetime import timedelta
from pathlib import PurePosixPath
import re

ROSTER, RULES, RISK, VENDORS = ("tables/" + name + ".md" for name in ("2-排班", "3-规则", "危险文件", "厂商"))
ROLES = dict(zip("实现 危险代码实现 审查 危险代码审查 体力活 查资料".split(),
                 "implementer risky_implementer reviewer risky_reviewer chores researcher".split()))
EFFORT = dict(zip("低 中 高 很高 最高".split(), "low medium high xhigh max".split()))
POOL = r"[a-z][a-z0-9-]*"


def role_key(name):
    key = name.strip().lower().replace(" ", "_").replace("-", "_")
    key = ROLES.get(key, key)
    if key not in ROLES.values():
        raise ValueError(f"岗位「{name}」看不懂，请填{'、'.join(ROLES)}之一")
    return key


def cells(line):
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    return [v.strip().replace(r"\|", "|") for v in re.split(r"(?<!\\)\|", line)]


def tables(text, path, keys):
    """按首列表头找表，返回小节名、表头行号、列名和带行号的数据行。"""
    lines = text.splitlines()
    fence = ""
    for i, line in enumerate(lines):
        marker = re.match(r"^ {0,3}(`{3,}|~{3,})(.*)$", line)
        if fence:
            lines[i] = ""
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif marker and "`" not in marker[2]:
            fence = marker[1]
            lines[i] = ""
    section = ""
    index = 0
    while index < len(lines):
        line = lines[index]
        index += 1
        if line.startswith("#"):
            section = line.lstrip("# ").strip().lower()
        header = [v.lower() for v in cells(line)]
        if "|" not in line or header[0] not in keys:
            continue
        if index == len(lines) or "-" not in lines[index] or not re.fullmatch(r"[|:\s-]+", lines[index]):
            continue
        sep = cells(lines[index])
        if len(sep) != len(header) or not all(re.fullmatch(r":?-+:?", v) for v in sep):
            raise ValueError(f"{path} 第 {index+1} 行：请给每一列填一格 --- 分隔线")
        rows, seen = [], set()
        start = index
        index += 1
        while index < len(lines) and "|" in lines[index]:
            row = cells(lines[index])
            index += 1
            if len(row) != len(header):
                raise ValueError(f"{path} 第 {index} 行：列数不对，请填满 {len(header)} 列，空格子也要保留")
            if row[0].casefold() in seen:
                raise ValueError(f"{path} 第 {index} 行：「{row[0]}」重复，请合成一行")
            seen.add(row[0].casefold())
            rows.append((index, row))
        yield section, start, header, rows


class Roster(dict):
    def __init__(self):
        super().__init__()
        self.lines = {}


def candidate(value):
    if "/" not in value and re.search(r"[（(]", value):
        raise ValueError("这还是示例，先生成排班")
    match = re.fullmatch(rf"({POOL})/([^@/\s]+)(?:@([^@/\s]+))?", value)
    if not match:
        raise ValueError(f"请把「{value}」写成 额度池/型号@档位，池名用小写字母开头，只含小写字母、数字或短横线")
    pool, model, effort = match.groups()
    entry = f"{pool}/{model.lower()}"
    if not effort:
        return entry
    effort = EFFORT.get(effort, effort.lower())
    if effort not in EFFORT.values():
        raise ValueError("档位请填低、中、高、很高或最高")
    return f"{entry}@{effort}"


def roster(text, vendor_of=None):
    result = Roster()
    for _, _, _, rows in tables(text, ROSTER, {"岗位", "role"}):
        for n, (name, *values) in rows:
            try:
                key = role_key(name)
                if key in result:
                    raise ValueError("同一岗位请只留一行")
                result.lines[key] = n
                result[key] = [candidate(v) for v in values if v]
                if not result[key]:
                    raise ValueError("请给这个岗位至少填一个候选")
                if len(result[key]) != len(set(result[key])):
                    raise ValueError("同一岗位的候选重复，请只留一次")
                if vendor_of:
                    for entry in result[key]:
                        vendor_of(entry)
            except ValueError as e:
                raise ValueError(f"{ROSTER} 第 {n} 行：{e}") from e
    missing = set(ROLES.values()) - {"researcher"} - result.keys()  # without it, the lead looks things up itself
    if missing:
        raise ValueError(f"{ROSTER}：请在岗位表补上 {', '.join(sorted(missing))}")
    return result


def rules(text):
    if text is None:
        return 3, timedelta(hours=2)
    rounds = wait = None
    for _, n, header, rows in tables(text, RULES, {"规则", "rule"}):
        col = next((i for i, h in enumerate(header) if h in {"默认", "default", "值", "value"}), None)
        if col is None:
            raise ValueError(f"{RULES} 第 {n} 行：请补上「默认」列")
        for n, row in rows:
            key = row[0].lower().replace("_", " ")
            value = row[col].lower()
            if key in {"危险代码最多审几轮", "max review rounds", "max risky review rounds", "risky review rounds"}:
                m = re.fullmatch(r"(\d+)\s*(?:轮|rounds?)?", value)
                if rounds is not None or not m or int(m[1]) < 2:
                    raise ValueError(f"{RULES} 第 {n} 行：审查轮数只填一行，写至少 2 的整数")
                rounds = int(m[1])
            if key in {"额度用完，不知道什么时候恢复，等多久再试", "额度用完等多久", "quota wait", "quota cooldown", "default cooldown"}:
                m = re.fullmatch(r"(\d+)\s*(分钟|小时|天|minutes?|hours?|days?)", value)
                unit = {"分": 1, "m": 1, "小": 60, "h": 60, "天": 1440, "d": 1440}
                minutes = int(m[1]) * unit[m[2][0]] if m else 0
                if wait is not None or not 1 <= minutes <= 10080:
                    raise ValueError(f"{RULES} 第 {n} 行：等待时间只填一行，写 1 分钟到 7 天之间的时长")
                wait = timedelta(minutes=minutes)
    if rounds is None or wait is None:
        raise ValueError(f"{RULES}：请补齐「危险代码最多审几轮」和「额度用完等多久」两行")
    return rounds, wait


def delegated(text):
    """Whether the person lets another company's review stand in for theirs on small rules. Anything unclear is no."""
    values = [row[header.index("默认")] for _, _, header, rows in tables(text or "", RULES, {"规则"}) if "默认" in header
              for _, row in rows if row[0] == "改规矩"]
    return values == ["排班这类小规矩，另一家审过就自己改"]


def danger(text):
    groups = {"危险代码": "code", "risky code": "code", "守着它们的测试": "tests", "guard tests": "tests",
              "要你自己合并的": "person", "merge by hand": "person"}
    result = {}
    for title, _, _, rows in tables(text, RISK, {"文件", "路径", "file", "path"}):
        if title in groups:
            patterns = result.setdefault(groups[title], set())
            for n, row in rows:
                path = row[0].removeprefix("`").removesuffix("`")
                if not path or re.match(r"/|[a-zA-Z]:", path) or ".." in path.split("/") or "\\" in path:
                    raise ValueError(f"{RISK} 第 {n} 行：请用仓库内的相对路径，去掉 .. 和反斜杠")
                normalized = str(PurePosixPath(path))
                patterns.add("**" if normalized == "." else normalized + ("/" if path.endswith("/") else ""))
    if not {"code", "tests"} <= result.keys():
        raise ValueError(f"{RISK}：请在「危险代码」和「守着它们的测试」两节各放一张「文件」表")
    result.setdefault("person", set())
    return result


def matches(path, patterns):
    path = str(path).casefold()
    for pattern in patterns:
        parts = re.split(r"(\*\*/|\*\*|\*)", pattern.casefold())
        glob = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*"}
        regex = "".join(glob.get(s, re.escape(s)) for s in parts)
        if re.fullmatch(regex + (".*" if pattern.endswith("/") else ""), path, re.S):
            return True
    return False
