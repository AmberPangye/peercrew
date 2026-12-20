"""Write table 2 (who does what) from table 1 (what the person pays for)."""
from datetime import date
import hashlib
import re

from . import tables
from .choose import check_roster, roster_pools, roster_vendors
from .engines import SEARCHERS
from .repo import markdown
from .vendors import resolver

SUBSCRIPTIONS = "tables/1-我的订阅.md"
# What we have used ourselves, checked 2026-12-07: the words that name a plan, and its model.
PLANS = {
    "claude": (("claude", "anthropic"), "claude-opus-5-5"),
    "codex": (("gpt", "codex", "openai"), "gpt-6.2-astra"),
    "antigravity": (("gemini", "google", "谷歌", "antigravity"), "gemini-4-neon"),
    "grok": (("grok",), "grok-4.7"),
}
# Plans that scripts may not call: the words that name one, and the models a person carries work to.
BY_HAND = {
    r"阿里.*token\s*plan": ("manual/qwen", "manual/deepseek"),
    r"阿里.*coding\s*plan": ("manual/qwen",),
}
CARRIED = {model for models in BY_HAND.values() for model in models}
# Who is best at what, best first, and how long to think.
ORDER = {
    "实现": ("高", "codex claude antigravity grok"),
    "危险代码实现": ("很高", "codex claude antigravity grok"),
    "审查": ("高", "antigravity claude codex grok"),
    "危险代码审查": ("很高", "antigravity codex claude grok"),
    "体力活": ("中", "grok codex antigravity claude"),
    "查资料": ("中", "grok antigravity claude codex"),
}
SINGLE_EFFORT = {
    "实现": "中",
    "危险代码实现": "高",
    "审查": "高",
    "危险代码审查": "很高",
    "体力活": "中",
    "查资料": "中",
}
NOTES = """
- 每格是「工具/型号@想多久」。想得越久越仔细，也越费额度。
- manual 开头的不许自动调用，轮到它时要你帮忙粘贴一下。
- 每个岗位先找第 1 个，用不了再找下一个。真派活时，有两家以上时这次写过的那家不会去审。
- **只有一家时，另开干净窗口审查（默认写比审低一档思考），危险代码和改规矩留给你自己确认合并；加到两家并重新排班后自动升级成跨厂商互审。**
- **只有两家时，一次改动由一家写到底，另一家审。**
- 换了订阅，跟 AI 说「重新排班」。想让谁先上，也跟它说，改过的行会留着。
"""


def pools(text):
    """Return the tools and by-hand models the person can use, and a line for each plan to mention."""
    found, notes = [], []
    for _, _, _, rows in tables.tables(text, SUBSCRIPTIONS, {"我有什么", "i have"}):
        for _, (name, *_) in rows:
            if not name:
                continue
            plain = name.lower()
            mine = [pool for pool, (words, _) in PLANS.items() if any(word in plain for word in words)]
            by_hand = [models for words, models in BY_HAND.items() if re.search(words, plain)]
            # Two names in one row is a reseller, not a plan we know.
            if re.search(r"按量|\bapi\b", plain, re.ASCII) or len(mine) + len(by_hand) != 1:
                notes.append(f"「{name}」还没接好，这次没排进去")
                continue
            if by_hand:
                notes.append(f"「{name}」不许自动调用，轮到它时要你帮忙粘贴一下")
                mine = by_hand[0]
            found += [item for item in mine if item not in found]
    return found, notes


def subscription_vendors(text, vendor_of=None):
    vendor_of = vendor_of or resolver()
    have, _ = pools(text)
    return {vendor_of(PLANS[item][1] if item in PLANS else item) for item in have}


def needs(candidate):
    """What the person must have for this candidate: a tool, or a model to carry work to."""
    return next((model for model in CARRIED if candidate.lower().startswith(model)), candidate.split("/")[0])


def row_line(role, candidates, width):
    return "| " + " | ".join([role, *candidates, *[""] * (width - len(candidates))]) + " |"


def mark(role, candidates):
    return hashlib.sha256(" ".join([role, *candidates]).encode()).hexdigest()[:8]


def edited_rows(old):
    """Rows of an earlier table that someone changed by hand, as {role: candidates}."""
    comment = re.search(r"<!--\s*自动生成[^>]*?：([0-9a-f\s]*)-->", old)
    marks = comment[1].split() if comment else []
    rows = {}
    for _, _, _, lines in tables.tables(old, tables.ROSTER, {"岗位"}):
        for _, (role, *cells) in lines:
            cells = [c for c in cells if c]
            # Without the comment every row counts as edited, except those of our example.
            if mark(role, cells) not in marks and all("/" in c for c in cells):
                rows[role] = cells
    return rows


def make(subscriptions, old, vendors, today):
    """Return the new table 2 and what to tell the person."""
    have, notes = pools(subscriptions)
    vendor_of = resolver(vendors)
    sub_vendors = {vendor_of(PLANS[item][1] if item in PLANS else item) for item in have}
    vendor_count = len(sub_vendors)
    if vendor_count < 1:
        raise ValueError("；".join(["至少要有一家支持的会员，才能排班", *notes]))
    single = vendor_count == 1
    if single:
        notes.append("当前只有一家会员：会另开干净窗口和只读副本审查，但改到危险代码或规矩时仍留给你自己确认合并；以后加上第二家会员、说「重新排班」，自动升级成跨厂商互审")
    generated = {}
    for role, (effort, order) in ORDER.items():
        level = SINGLE_EFFORT[role] if single else effort
        generated[role] = [f"{pool}/{PLANS[pool][1]}@{level}" for pool in order.split()
                           if pool in have and (role != "查资料" or pool in SEARCHERS)]
        if role != "查资料":
            generated[role] += [f"{model}@{level}" for model in have if model in CARRIED]
    rows = {role: cells for role, cells in generated.items() if cells}
    for role, cells in edited_rows(old).items():
        if role not in ORDER or not cells:
            continue
        gone = sorted({needs(c) for c in cells} & (PLANS.keys() | CARRIED) - set(have))
        if gone:
            notes.append(f"「{role}」你改过，但里面的 {'、'.join(g.removeprefix('manual/') for g in gone)} 已经没有了，重新排了一次")
        else:
            rows[role] = cells
            del generated[role]  # a kept row stays an edited one, even if it happens to match
            notes.append(f"「{role}」你改过，照旧")
    width = max(map(len, rows.values()))
    text = "\n".join(["# 表 2：排班（自动生成，给你看）", "",
                      row_line("岗位", [f"第 {n} 个" for n in range(1, width + 1)], width),
                      "|" + "---|" * (width + 1),
                      *(row_line(role, cells, width) for role, cells in rows.items()), NOTES,
                      f"<!-- 自动生成于 {today}：{' '.join(mark(*item) for item in generated.items())} -->", ""])
    parsed = tables.roster(text, vendor_of)
    parsed_vendors = roster_vendors(parsed, vendor_of)
    if single and (parsed_vendors != sub_vendors or not (roster_pools(parsed) <= set(have))):
        raise ValueError("表 1 只有一家会员，排班表不能保留表 1 以外的厂商或工具")
    if not single and len(parsed_vendors) < 2:
        raise ValueError("表 1 有多家会员，排班表不能只留一家厂商")
    check_roster(parsed, vendor_of, allow_single=single)
    return text, notes


def run(cwd, today: date):
    def read(path):
        file = cwd / path
        return markdown(file.read_bytes(), path) if file.exists() else None
    subscriptions = read(SUBSCRIPTIONS)
    if subscriptions is None:
        raise ValueError(f"当前文件夹里没有 {SUBSCRIPTIONS}，请先进项目文件夹")
    target = cwd / tables.ROSTER
    text, notes = make(subscriptions, read(tables.ROSTER) or "", read(tables.VENDORS), today)
    target.write_text(text, encoding="utf-8")
    print("\n".join([*notes, f"排好了，在 {target}。合并进主分支后生效"]))
    return 0
