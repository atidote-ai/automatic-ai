"""纯 Python 确定性大写金额解析模块（同时支持中文大写金额与英文大写金额 -> Decimal）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional

_QUANTIZE_CENT = Decimal("0.01")

# ---------------------------------------------------------------------------
# 中文大写金额字符映射
# ---------------------------------------------------------------------------

_CN_DIGITS: dict[str, int] = {
    "零": 0,
    "〇": 0,
    "○": 0,
    "壹": 1,
    "一": 1,
    "弌": 1,
    "贰": 2,
    "貳": 2,
    "貮": 2,
    "二": 2,
    "两": 2,
    "兩": 2,
    "叁": 3,
    "參": 3,
    "参": 3,
    "弎": 3,
    "三": 3,
    "肆": 4,
    "四": 4,
    "伍": 5,
    "五": 5,
    "陆": 6,
    "陸": 6,
    "六": 6,
    "柒": 7,
    "七": 7,
    "捌": 8,
    "八": 8,
    "玖": 9,
    "九": 9,
}

_CN_SMALL_UNITS: dict[str, int] = {
    "拾": 10,
    "十": 10,
    "佰": 100,
    "百": 100,
    "仟": 1000,
    "千": 1000,
}

_CN_BIG_UNITS: dict[str, int] = {
    "万": 10_000,
    "萬": 10_000,
    "亿": 100_000_000,
    "億": 100_000_000,
}

_CN_FRAC_UNITS: dict[str, tuple[str, Decimal]] = {
    "角": ("jiao", Decimal("0.1")),
    "毛": ("jiao", Decimal("0.1")),
    "分": ("fen", Decimal("0.01")),
    "厘": ("li", Decimal("0.001")),
}

_CN_YUAN_CHARS = ("元", "圆", "圓", "块", "塊")
_CN_PREFIX_RE = re.compile(
    r"^(?:[\s:：()（）\[\]【】¥￥$]|合计|合計|总计|總計|金额|金額|大写|大寫|人民币|人民幣|RMB|CNY)+",
    re.IGNORECASE,
)
_CN_DETECT_RE = re.compile(r"[零〇○壹一弌贰貳貮二两兩叁參参弎三肆四伍五陆陸六柒七捌八玖九拾十佰百仟千万萬亿億元圆圓块塊角毛分厘整正]")

# ---------------------------------------------------------------------------
# 英文大写金额词表
# ---------------------------------------------------------------------------

_EN_UNITS: dict[str, int] = {
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
}

_EN_TENS: dict[str, int] = {
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fourty": 40,  # 常见票据拼写容错
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}

_EN_SCALES: dict[str, int] = {
    "thousand": 1_000,
    "million": 1_000_000,
    "billion": 1_000_000_000,
    "trillion": 1_000_000_000_000,
}

_EN_CURRENCY_WORDS: set[str] = {
    "yuan",
    "renminbi",
    "rmb",
    "cny",
    "dollar",
    "dollars",
    "usd",
    "us",
    "euro",
    "euros",
    "eur",
    "pound",
    "pounds",
    "gbp",
    "hkd",
}

_EN_LEADING_NOISE: set[str] = {
    "say",
    "total",
    "amount",
    "in",
    "words",
    "grand",
    "sum",
    "of",
}

_EN_TRAILING_NOISE: set[str] = {"only", "exactly"}


@dataclass(frozen=True)
class AmountParseResult:
    """大写金额解析结果。"""

    value: Optional[Decimal]
    language: Optional[str] = None  # "zh" | "en" | None
    error: Optional[str] = None


def _parse_cn_integer(text: str) -> Decimal:
    """解析中文大写整数部分（不含“元”及小数部分）。"""
    if not text:
        return Decimal("0")

    total = 0
    section = 0
    current_num = 0
    has_num = False
    has_any_valid = False

    for ch in text:
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
            has_any_valid = True
            if digit == 0:
                current_num = 0
                has_num = False
            else:
                if has_num:
                    raise ValueError(f"中文整数部分存在相邻数字缺少进位单位: '{text}'")
                current_num = digit
                has_num = True
        elif ch in _CN_SMALL_UNITS:
            unit = _CN_SMALL_UNITS[ch]
            has_any_valid = True
            if not has_num:
                if unit == 10:
                    # 兼容“拾元整”“拾伍元”“壹万零拾元”等省略前导“壹”的写法
                    current_num = 1
                else:
                    raise ValueError(f"进位单位 '{ch}' 前缺少数字: '{text}'")
            section += current_num * unit
            current_num = 0
            has_num = False
        elif ch in _CN_BIG_UNITS:
            big_unit = _CN_BIG_UNITS[ch]
            has_any_valid = True
            section += current_num
            current_num = 0
            has_num = False
            if big_unit == 100_000_000:
                if total + section == 0:
                    raise ValueError(f"进位单位 '{ch}' 前缺少有效数值: '{text}'")
                total = (total + section) * big_unit
                section = 0
            else:
                if section == 0:
                    raise ValueError(f"进位单位 '{ch}' 前缺少有效数值: '{text}'")
                total += section * big_unit
                section = 0
        else:
            raise ValueError(f"包含无法识别的中文金额字符 '{ch}'")

    if not has_any_valid:
        raise ValueError("未包含有效的中文大写数字")

    total += section + current_num
    return Decimal(total)


def _parse_cn_fraction(text: str) -> Decimal:
    """解析中文大写小数部分（角/分/厘）。"""
    cleaned = text.strip()
    while cleaned.endswith(("整", "正")):
        cleaned = cleaned[:-1].strip()
    if not cleaned:
        return Decimal("0")

    frac_total = Decimal("0")
    seen_units: set[str] = set()
    pending_digit: Optional[int] = None

    for idx, ch in enumerate(cleaned):
        if ch in _CN_DIGITS:
            digit = _CN_DIGITS[ch]
            next_ch = cleaned[idx + 1] if idx + 1 < len(cleaned) else ""
            if digit == 0 and next_ch not in _CN_FRAC_UNITS:
                # 例如“壹佰元零伍分”中的占位“零”
                continue
            if pending_digit is not None:
                raise ValueError(f"角分部分存在相邻数字缺少单位: '{text}'")
            pending_digit = digit
        elif ch in _CN_FRAC_UNITS:
            unit_key, unit_weight = _CN_FRAC_UNITS[ch]
            if pending_digit is None:
                raise ValueError(f"小数单位 '{ch}' 前缺少数字: '{text}'")
            if unit_key in seen_units:
                raise ValueError(f"小数单位 '{ch}' 重复出现: '{text}'")
            frac_total += Decimal(pending_digit) * unit_weight
            seen_units.add(unit_key)
            pending_digit = None
        else:
            raise ValueError(f"角分部分包含无法识别字符 '{ch}'")

    if pending_digit is not None and pending_digit != 0:
        raise ValueError(f"小数部分尾部数字缺少角/分单位: '{text}'")

    return frac_total


def parse_chinese_amount(raw_text: str) -> AmountParseResult:
    """确定性解析中文大写金额 -> Decimal。"""
    text = raw_text.strip()
    if not text:
        return AmountParseResult(value=None, language="zh", error="金额文本为空")

    # 去除常见前缀、空格与尾缀括号/标点
    cleaned = re.sub(r"[\s，,。\.：:（）()【】\[\]]+", "", text)
    cleaned = _CN_PREFIX_RE.sub("", cleaned)

    negative = False
    if cleaned.startswith(("负", "負")):
        negative = True
        cleaned = cleaned[1:]

    if not cleaned:
        return AmountParseResult(value=None, language="zh", error="去除前缀后无有效中文大写内容")

    # 若以“整/正”结尾但无“元/角/分”，先剥离“整/正”
    yuan_positions = [i for i, ch in enumerate(cleaned) if ch in _CN_YUAN_CHARS]
    if len(yuan_positions) > 1:
        return AmountParseResult(value=None, language="zh", error="金额文本中出现多个“元/圆”单位")

    try:
        if len(yuan_positions) == 1:
            pos = yuan_positions[0]
            int_part_str = cleaned[:pos]
            frac_part_str = cleaned[pos + 1 :]
            if not int_part_str:
                return AmountParseResult(value=None, language="zh", error="“元/圆”前缺少有效金额数字")
            int_val = _parse_cn_integer(int_part_str)
            frac_val = _parse_cn_fraction(frac_part_str)
        else:
            if any(u in cleaned for u in _CN_FRAC_UNITS):
                int_val = Decimal("0")
                frac_val = _parse_cn_fraction(cleaned)
            else:
                body = cleaned.rstrip("整正")
                if not body:
                    return AmountParseResult(value=None, language="zh", error="缺少有效数字")
                int_val = _parse_cn_integer(body)
                frac_val = Decimal("0")
    except ValueError as exc:
        return AmountParseResult(value=None, language="zh", error=str(exc))

    result = int_val + frac_val
    if negative:
        result = -result
    return AmountParseResult(value=result, language="zh")


def _parse_en_integer_tokens(tokens: list[str]) -> Decimal:
    """将英文数词 token 列表解析为精确整数 Decimal。"""
    if not tokens:
        raise ValueError("英文金额数字部分为空")

    total = 0
    current = 0
    has_number = False

    for token in tokens:
        if token == "and":
            continue
        if token in _EN_UNITS:
            current += _EN_UNITS[token]
            has_number = True
        elif token in _EN_TENS:
            current += _EN_TENS[token]
            has_number = True
        elif token == "hundred":
            if current == 0:
                current = 1
            current *= 100
            has_number = True
        elif token in _EN_SCALES:
            scale = _EN_SCALES[token]
            if current == 0:
                raise ValueError(f"英文量级词 '{token}' 前缺少数字")
            total += current * scale
            current = 0
            has_number = True
        else:
            raise ValueError(f"包含无法识别的英文金额词 '{token}'")

    if not has_number:
        raise ValueError("未包含有效的英文数词")
    return Decimal(total + current)


def _parse_en_fraction_part(tokens: list[str]) -> Decimal:
    """解析英文小数部分（cents / cent / jiao / fen / XX/100）。"""
    filtered = [t for t in tokens if t not in {"and", "only", "exactly"}]
    if not filtered:
        return Decimal("0")

    # 1. 支持 45/100 形式
    if len(filtered) == 1 and re.fullmatch(r"\d{1,2}/100", filtered[0]):
        cents_int = int(filtered[0].split("/")[0])
        return Decimal(cents_int) / Decimal("100")

    # 2. 支持 jiao / fen 拼音形式（如 "five jiao six fen"）
    if "jiao" in filtered or "fen" in filtered:
        frac_total = Decimal("0")
        buf: list[str] = []
        seen: set[str] = set()
        for tok in filtered:
            if tok in {"jiao", "fen"}:
                if tok in seen or not buf:
                    raise ValueError(f"英文角分格式错误: '{' '.join(tokens)}'")
                val = _parse_en_integer_tokens(buf)
                weight = Decimal("0.1") if tok == "jiao" else Decimal("0.01")
                frac_total += val * weight
                seen.add(tok)
                buf = []
            else:
                buf.append(tok)
        if buf:
            raise ValueError(f"英文角分尾部存在多余内容: '{' '.join(buf)}'")
        return frac_total

    # 3. 支持 "fifty cents" / "cents fifty" / "50 cents"
    if "cent" in filtered or "cents" in filtered:
        num_tokens = [t for t in filtered if t not in {"cent", "cents"}]
        if not num_tokens:
            raise ValueError("cents 缺少具体数值")
        if len(num_tokens) == 1 and num_tokens[0].isdigit():
            cents_val = Decimal(int(num_tokens[0]))
        else:
            cents_val = _parse_en_integer_tokens(num_tokens)
        if cents_val < 0 or cents_val >= 100:
            raise ValueError(f"cents 数值超出 0~99 范围: {cents_val}")
        return cents_val / Decimal("100")

    raise ValueError(f"无法解析英文小数部分: '{' '.join(tokens)}'")


def parse_english_amount(raw_text: str) -> AmountParseResult:
    """确定性解析英文大写金额 -> Decimal。"""
    text = raw_text.strip()
    if not text:
        return AmountParseResult(value=None, language="en", error="金额文本为空")

    # 保留 45/100 形式中的斜杠，把连字符和标点替换为空格
    normalized = text.lower()
    normalized = re.sub(r"[,:;()\[\]\.\"]+", " ", normalized)
    normalized = normalized.replace("-", " ")
    raw_tokens = [t for t in normalized.split() if t]

    # 剥离前导噪声词（say, total, rmb, us dollars 等）
    start = 0
    while start < len(raw_tokens) and (
        raw_tokens[start] in _EN_LEADING_NOISE or raw_tokens[start] in _EN_CURRENCY_WORDS
    ):
        start += 1
    tokens = raw_tokens[start:]

    # 剥离尾部噪声词（only, exactly）
    while tokens and tokens[-1] in _EN_TRAILING_NOISE:
        tokens.pop()

    if not tokens:
        return AmountParseResult(value=None, language="en", error="去除前缀/后缀后无有效英文金额词")

    negative = False
    if tokens[0] in {"minus", "negative"}:
        negative = True
        tokens = tokens[1:]
        if not tokens:
            return AmountParseResult(value=None, language="en", error="负号后缺少金额数值")

    try:
        # 场景 A：含 "point" 小数点（如 "three thousand four hundred point five six yuan"）
        if "point" in tokens:
            point_idx = tokens.index("point")
            int_tokens = [t for t in tokens[:point_idx] if t not in _EN_CURRENCY_WORDS]
            dec_tokens = [t for t in tokens[point_idx + 1 :] if t not in _EN_CURRENCY_WORDS]
            int_val = _parse_en_integer_tokens(int_tokens)
            if not dec_tokens:
                raise ValueError("'point' 后缺少小数数字")
            digits: list[str] = []
            for dt in dec_tokens:
                if dt in _EN_UNITS and 0 <= _EN_UNITS[dt] <= 9:
                    digits.append(str(_EN_UNITS[dt]))
                elif dt.isdigit():
                    digits.append(dt)
                else:
                    raise ValueError(f"'point' 后出现非单个数字词 '{dt}'")
            frac_val = Decimal(f"0.{''.join(digits)}")
            result = int_val + frac_val
            return AmountParseResult(value=-result if negative else result, language="en")

        # 场景 B：按主货币单位拆分整数和小数（如 "... Yuan and Fifty Cents Only"）
        currency_indices = [i for i, t in enumerate(tokens) if t in _EN_CURRENCY_WORDS]
        if currency_indices:
            split_idx = currency_indices[0]
            int_tokens = tokens[:split_idx]
            rest_tokens = [t for t in tokens[split_idx + 1 :] if t not in _EN_CURRENCY_WORDS]
            int_val = _parse_en_integer_tokens(int_tokens)
            frac_val = _parse_en_fraction_part(rest_tokens) if rest_tokens else Decimal("0")
            result = int_val + frac_val
            return AmountParseResult(value=-result if negative else result, language="en")

        # 场景 C：无主货币单位，但含 cents / jiao / fen / XX/100
        frac_markers = [
            i
            for i, t in enumerate(tokens)
            if t in {"cent", "cents", "jiao", "fen"} or re.fullmatch(r"\d{1,2}/100", t)
        ]
        if frac_markers:
            # 寻找小数段起始的最后一个 "and"（位于第一个小数标记之前）
            first_marker = frac_markers[0]
            and_positions = [i for i in range(first_marker) if tokens[i] == "and"]
            if and_positions:
                split_idx = and_positions[-1]
                int_val = _parse_en_integer_tokens(tokens[:split_idx])
                frac_val = _parse_en_fraction_part(tokens[split_idx + 1 :])
            elif first_marker > 0 and re.fullmatch(r"\d{1,2}/100", tokens[first_marker]):
                int_val = _parse_en_integer_tokens(tokens[:first_marker])
                frac_val = _parse_en_fraction_part(tokens[first_marker:])
            else:
                int_val = Decimal("0")
                frac_val = _parse_en_fraction_part(tokens)
            result = int_val + frac_val
            return AmountParseResult(value=-result if negative else result, language="en")

        # 场景 D：纯整数英文词
        result = _parse_en_integer_tokens(tokens)
        return AmountParseResult(value=-result if negative else result, language="en")
    except ValueError as exc:
        return AmountParseResult(value=None, language="en", error=str(exc))


def parse_amount_in_words(raw_text: Optional[str]) -> AmountParseResult:
    """自动识别中文大写金额或英文大写金额，确定性转换为 Decimal。"""
    if raw_text is None or not raw_text.strip():
        return AmountParseResult(value=None, language=None, error="大写金额为空")

    text = raw_text.strip()
    if _CN_DETECT_RE.search(text):
        return parse_chinese_amount(text)
    if re.search(r"[A-Za-z]", text):
        return parse_english_amount(text)
    return AmountParseResult(
        value=None,
        language=None,
        error=f"未识别到有效的中文或英文大写金额内容: '{text}'",
    )
