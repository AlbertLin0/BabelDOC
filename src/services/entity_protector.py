"""实体占位符保护器：防止数值/日期/编号被篡改，同时不再一刀切跳过含数字文本。"""
from __future__ import annotations

import re
import unicodedata
from typing import Dict, Tuple

# 仅由数字、标点、货币符号、纯编号/代码构成的不可翻译文本
_PURE_NON_TRANSLATABLE_RE = re.compile(
    r"^[\s\d\.,:;/\\\-_+*%$€£¥฿#@()\[\]{}<>|=~`\"'°±×÷]+$"
)
# 纯货币代码、单位缩写、型号/单号（如 USD, INV-JGSG-065, 755-IV6905-028, A12345）
_PURE_CODE_RE = re.compile(
    r"^(?:USD|EUR|CNY|RMB|THB|GBP|JPY|HKD|SGD|VEF|CTMS|KG|MT|PCS|NO\.?|TEL|FAX|ID)$",
    re.IGNORECASE,
)
_ALPHANUM_CODE_RE = re.compile(
    r"^[A-Z0-9]{1,6}(?:[-/._][A-Z0-9]{1,12})+$|^[A-Za-z]{1,3}\d{4,}[A-Za-z0-9]*$"
)
# 带简短货币前缀的纯金额（如 "Bs. 75.031,96", "US$ 120.00", "RMB 500"）
_CURRENCY_AMOUNT_RE = re.compile(
    r"^(?:US\$|HK\$|NT\$|S\$|Bs\.?|Rs\.?|Rp\.?|RM|THB|USD|EUR|CNY|RMB|GBP|JPY|VEF)\s*[\d\.,\s-]+$",
    re.IGNORECASE,
)

# 需要在句内用占位符保护的实体（按优先级从长到短匹配）
_ENTITY_PATTERNS = [
    # Email / URL
    r"https?://\S+|www\.\S+|\b[\w.+-]+@[\w-]+\.[\w.-]+\b",
    # 带连字符/斜杠的复杂单号/发票号/合同号（至少包含一个数字）
    r"\b(?=[A-Z0-9\-/._]*\d)[A-Z]{1,6}[-/._][A-Z0-9\-/._]{2,}\b",
    r"\b\d{2,}[-/][A-Z0-9\-/]{2,}\b",
    # 日期格式：2025-07-01, 01/07/2025, 31.12.2025
    r"\b\d{1,4}[./-]\d{1,2}[./-]\d{1,4}\b",
    # 金额与数字（含千分位、小数点、百分比、货币符号）
    r"(?:[$€£¥฿]\s*)?\d{1,3}(?:,\d{3})+(?:\.\d+)?%?",
    r"(?:[$€£¥฿]\s*)?\d+(?:\.\d+)?%",
    r"[$€£¥฿]\s*\d+(?:\.\d+)?",
    # 独立长数字串（账号、税号、电话、邮编、数量）
    r"\b\d+(?:\.\d+)?\b",
]
_COMBINED_ENTITY_RE = re.compile("|".join(f"(?:{p})" for p in _ENTITY_PATTERNS))

# 泰文/中文大写金额（财务合规保留原样）
_THAI_AMOUNT_WORDS_RE = re.compile(r"บาท(?:ถ้วน|สตางค์)|บาท.{0,25}สตางค์")

# 匹配占位符（兼容 LLM 可能微调空格或括号的变体）
_PLACEHOLDER_TOKEN_RE = re.compile(r"(?:⟦|\[\[?)\s*E(\d+)\s*(?:⟧|\]\]?)")


def _extract_letters(text: str) -> str:
    return "".join(ch for ch in text if unicodedata.category(ch).startswith("L"))


def is_non_translatable(text: str) -> bool:
    """
    判断一段文本是否**完全不需要翻译**。
    与旧版 `protected()` 不同：包含数字但同时有可翻译词组的文本（如 "VAT 7%", "1st payment", "2000吨"）
    返回 False，交由实体占位符保护后正常翻译。
    """
    stripped = (text or "").strip()
    if not stripped:
        return True
    if _PURE_NON_TRANSLATABLE_RE.match(stripped):
        return True
    if _PURE_CODE_RE.match(stripped):
        return True
    if _ALPHANUM_CODE_RE.match(stripped) and any(c.isdigit() for c in stripped):
        return True
    if _CURRENCY_AMOUNT_RE.match(stripped):
        return True
    if _THAI_AMOUNT_WORDS_RE.search(stripped.replace(" ", "")):
        return True

    letters = _extract_letters(stripped)
    if not letters:
        return True
    # 单个 CJK 汉字（如 "吨", "件", "页", "税"）本身是完整可译词，不应跳过；仅跳过单个非 CJK 字母
    if len(letters) == 1 and not ("\u4e00" <= letters[0] <= "\u9fff"):
        return True
    return False


def mask_entities(text: str) -> Tuple[str, Dict[str, str]]:
    """
    将文本中的数值、金额、日期、编号替换为 ⟦E0⟧, ⟦E1⟧... 占位符。
    返回 (替换后文本, {占位符: 原文实体})。
    """
    if not text:
        return text, {}

    mapping: Dict[str, str] = {}
    counter = 0

    def _replace(match: re.Match) -> str:
        nonlocal counter
        token = f"⟦E{counter}⟧"
        mapping[token] = match.group(0)
        counter += 1
        return token

    masked = _COMBINED_ENTITY_RE.sub(_replace, text)
    return masked, mapping


def unmask_entities(text: str, mapping: Dict[str, str]) -> Tuple[str, bool]:
    """
    将译文中的占位符无损还原为原始数值/编号。
    返回 (还原后文本, 是否全部占位符均成功还原)。
    """
    if not mapping:
        return text, True

    restored = text
    used = set()

    # 1. 精确替换
    for token, original in mapping.items():
        if token in restored:
            restored = restored.replace(token, original)
            used.add(token)

    # 2. 容错替换（处理 LLM 把 ⟦E0⟧ 写成 [E0] 或 ⟦ E0 ⟧ 的情况）
    if len(used) < len(mapping):
        def _fuzzy_replace(match: re.Match) -> str:
            idx = match.group(1)
            key = f"⟦E{idx}⟧"
            if key in mapping:
                used.add(key)
                return mapping[key]
            return match.group(0)

        restored = _PLACEHOLDER_TOKEN_RE.sub(_fuzzy_replace, restored)

    all_restored = len(used) == len(mapping)
    return restored, all_restored
