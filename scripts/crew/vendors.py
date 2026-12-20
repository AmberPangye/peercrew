import re

from .tables import VENDORS, tables

PART = r"[A-Za-z0-9_.:-]+"
BUILTIN = {"claude": "anthropic", "gpt": "openai", "codex": "openai", "gemini": "google",
           "qwen": "alibaba", "deepseek": "deepseek", "grok": "xai",
           **{f"o{i}": "openai" for i in range(10)}}


def resolver(text=None):
    prefixes = BUILTIN.copy()
    if text is not None:
        found = False
        seen = set()
        for _, n, header, rows in tables(text, VENDORS, {"型号开头", "model prefix"}):
            found = True
            if len(header) != 2 or header[1] not in {"厂商", "vendor"}:
                raise ValueError(f"{VENDORS} 第 {n} 行：表头请写「型号开头 | 厂商」")
            for n, (prefix, vendor) in rows:
                prefix, vendor = prefix.lower(), vendor.lower()
                if not prefix or not vendor:
                    raise ValueError(f"{VENDORS} 第 {n} 行：请填全型号开头和厂商")
                if not re.fullmatch(PART, prefix):
                    raise ValueError(f"{VENDORS} 第 {n} 行：型号开头只能用英文字母、数字和 . _ : -")
                if prefix in seen:
                    raise ValueError(f"{VENDORS} 第 {n} 行：型号开头「{prefix}」重复，请只留一行")
                seen.add(prefix)
                for known, owner in BUILTIN.items():
                    if owner != vendor and (prefix.startswith(known) or known.startswith(prefix)):
                        raise ValueError(f"{VENDORS} 第 {n} 行：{known} 已归 {owner}，请改用不冲突的型号开头")
                prefixes[prefix] = vendor
        if not found:
            raise ValueError(f"{VENDORS}：请补上「型号开头 | 厂商」表")

    ordered = sorted(prefixes, key=len, reverse=True)

    def vendor_of(entry):
        match = re.fullmatch(rf"(?:{PART}/)?({PART})(?:@[\w-]+)?", entry.strip())
        if not match:
            raise ValueError("请只填一个型号；多人合写时，每个型号单写一行 Implemented-By: 尾注")
        model = match[1].lower()
        for prefix in ordered:
            if model.startswith(prefix):
                return prefixes[prefix]
        raise ValueError(f"认不出型号「{model}」，请在 {VENDORS} 补上型号开头和厂商")
    return vendor_of
