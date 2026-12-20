"""Which plans for risky code another company has approved. Only dispatch writes these records."""
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from . import ledger

TASK = """审下面这份说明：照它去改危险的代码，行不行？还没有人开始写，不用审代码。
说明只有一页，写给不懂代码的人看。只挑照着做会出事、会做错的；怎么写代码、防哪些攻击，留给写的人和后面的代码审查。
第一行只写「结论：通过」或「结论：要改」。有 Critical 或 High，就是要改。

--- 说明 ---
"""


def record(state, repo, text):
    return state / "specs" / f"{repo}-{hashlib.sha256(text.encode()).hexdigest()}"


def approved(state, repo, text, *, single_vendor=None, branch=None, fallback_evidence=None):
    path = record(state, repo, text)
    if not path.is_file():
        return False
    try:
        marker = path.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if marker in {"", "cross"}:
        return True
    if marker.startswith("single:"):
        return bool(single_vendor and marker == f"single:{single_vendor}")
    if marker.startswith("{"):
        try:
            data = json.loads(marker)
        except ValueError:
            return False
        return (isinstance(data, dict) and data.get("mode") == "fallback"
                and branch is not None and data.get("branch") == branch
                and fallback_evidence is not None and data.get("evidence") == sorted(fallback_evidence))
    return False


def approve(state, repo, text, *, mode="", branch=None, evidence=None):
    path = record(state, repo, text)
    ledger.private_dir(state)
    ledger.private_dir(path.parent)
    if mode == "fallback":
        body = json.dumps({"mode": "fallback", "branch": branch, "evidence": sorted(evidence or ())},
                          ensure_ascii=False) + "\n"
    elif mode:
        body = f"{mode}\n"
    else:
        body = "cross\n"
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        try:
            f.write(body.encode("utf-8"))
            f.flush()
            os.chmod(f.name, 0o600)
            os.replace(f.name, path)
        finally:
            Path(f.name).unlink(missing_ok=True)


VERDICT = re.compile(r"^[ \t*#]*(?:最终|总体|总)?结论\W*[：:]\W*(.*?)\W*$", re.M)
SEVERITY = re.compile(r"^[ \t*#-]*(?:\d+[.、)])?[ \t*]*\b(critical|high|medium|low)\b[ \t*]*"
                      r"(?:[（(][^）)\n]*[）)])?[ \t*]*(?:$|[：:—–|｜]+[ \t*]*(.*)$)", re.I)
CELL_HIGH = re.compile(r"^[ \t*]*\b(critical|high)\b[ \t*]*(?:[（(][^）)\n]*[）)])?[ \t*]*$", re.I)
EMPTY = re.compile(r"^(?:无|没有(?:发现)?(?:问题)?|none(?: found)?|n/a|[-—–]+)\s*(?:[。.，,；;（(]|$)", re.I)


def _table_cells(line):
    line = line.strip().removeprefix("|")
    if line.endswith("|") and not line.endswith(r"\|"):
        line = line[:-1]
    return [cell.strip().replace(r"\|", "|") for cell in re.split(r"(?<!\\)\|", line)]


def _is_separator(line):
    if not line.lstrip().startswith("|"):
        return False
    cells = _table_cells(line)
    return bool(cells) and all(re.fullmatch(r":?-+:?", cell) for cell in cells)


def _is_empty(text):
    text = text.strip(" \t*-•")
    return not text or bool(EMPTY.match(text))


def heading_depth(line):
    return len(re.match(r"[ \t]*(#*)", line)[1])


def blocked(lines):
    """Whether anything is listed as critical or high, inline, under a heading, or in a table."""
    in_high, depth = False, 0
    for i, line in enumerate(lines):
        if line.lstrip().startswith("|"):
            if _is_separator(line) or (i + 1 < len(lines) and _is_separator(lines[i + 1])):
                continue
            cells = _table_cells(line)
            if in_high and any(not _is_empty(cell) for cell in cells):
                return True
            if any(CELL_HIGH.match(cell) and any(not _is_empty(other) for k, other in enumerate(cells) if k != j)
                   for j, cell in enumerate(cells)):
                return True
            continue
        if found := SEVERITY.match(line):
            level = found[1].lower()
            text = (found[2] or "").strip()
            if level in {"critical", "high"}:
                if text:
                    in_high = False
                    if not _is_empty(text):
                        return True
                else:
                    in_high, depth = True, heading_depth(line)
            else:
                in_high = False
            continue
        inner = in_high and 0 < depth < heading_depth(line)  # a heading under "High" is one of its problems
        if VERDICT.match(line) or (not inner and re.match(r"^[ \t]*#", line)):
            in_high = False
            continue
        if in_high and not _is_empty(line.strip(" \t#")):
            return True
    return False


def verdict(review):
    """Return what a review says: True, False (anything unclear), or None if it has no verdict at all."""
    verdicts = VERDICT.findall(review)
    if not verdicts:
        return None
    if not all(v == "通过" for v in verdicts):
        return False
    return not blocked([line for line in review.splitlines() if line.strip()])
