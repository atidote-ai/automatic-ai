"""送货单结构化数据模型、Decimal 业务模型与统一核账告警定义。"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal, InvalidOperation
from enum import Enum
from typing import Any, Literal, Optional

from pydantic import BaseModel, Field

_NULL_TOKENS = {"", "null", "none", "n/a", "na", "-", "--", "—", "/", "\\", "无"}
_FULLWIDTH_TRANS = str.maketrans(
    "０１２３４５６７８９．，－＋　",
    "0123456789.,-+ ",
)
_NUMERIC_DECORATION_RE = re.compile(
    r"^(?:rmb|cny|usd|hkd|¥|￥|\$|\s)+|(?:元|圆|圓|块|塊|\s)+$",
    re.IGNORECASE,
)
_DATE_YMD_RE = re.compile(
    r"(?<!\d)(?P<y>(?:19|20)\d{2})\s*[-/.年]\s*(?P<m>\d{1,2})\s*[-/.月]\s*(?P<d>\d{1,2})\s*日?(?!\d)"
)
_DATE_COMPACT_RE = re.compile(r"^(?P<y>(?:19|20)\d{2})(?P<m>\d{2})(?P<d>\d{2})$")


def clean_optional_text(value: Optional[str]) -> Optional[str]:
    """清理字符串首尾空白，并将空值占位词统一转为 None。"""
    if value is None:
        return None
    text = value.strip()
    if text.lower() in _NULL_TOKENS:
        return None
    return text


def normalize_document_date(raw_date: Optional[str]) -> Optional[str]:
    """将日期文本确定性标准化为 YYYY-MM-DD；无效或缺失返回 None。"""
    text = clean_optional_text(raw_date)
    if text is None:
        return None
    normalized = text.translate(_FULLWIDTH_TRANS).strip()

    match = _DATE_YMD_RE.search(normalized) or _DATE_COMPACT_RE.match(normalized)
    if not match:
        return None

    try:
        parsed = date(int(match.group("y")), int(match.group("m")), int(match.group("d")))
    except ValueError:
        return None
    return parsed.isoformat()


def parse_decimal_value(
    raw_value: Optional[str | int | Decimal],
) -> tuple[Optional[Decimal], Optional[str]]:
    """安全地将字符串/整数/Decimal 转为 Decimal，严禁经过 float。"""
    if raw_value is None:
        return None, None
    if isinstance(raw_value, Decimal):
        if raw_value.is_nan() or raw_value.is_infinite():
            return None, f"非法数值 {raw_value!r}"
        return raw_value, None
    if isinstance(raw_value, bool):
        return None, f"布尔值不能作为数值 {raw_value!r}"
    if isinstance(raw_value, int):
        return Decimal(raw_value), None
    if isinstance(raw_value, float):
        raise TypeError("禁止使用 float 进行财务数值解析，请传入 str 或 Decimal。")

    text = str(raw_value).translate(_FULLWIDTH_TRANS).strip()
    if text.lower() in _NULL_TOKENS:
        return None, None

    cleaned = _NUMERIC_DECORATION_RE.sub("", text).strip()
    cleaned = cleaned.replace(",", "").replace(" ", "")
    if not cleaned:
        return None, None

    try:
        dec = Decimal(cleaned)
    except InvalidOperation:
        return None, f"原始文本「{raw_value}」无法解析为有效十进制数字"

    if dec.is_nan() or dec.is_infinite():
        return None, f"原始文本「{raw_value}」为非法数值"
    return dec, None


# ---------------------------------------------------------------------------
# 1. 视觉风险结构化模型与 Gemini Structured Output Schema
# ---------------------------------------------------------------------------


class VisualRiskType(str, Enum):
    """视觉风险类型固定枚举。"""

    ALTERATION = "ALTERATION"  # 手写涂改/划掉重写
    STAMP_OCCLUSION = "STAMP_OCCLUSION"  # 印章压字遮挡
    BLUR_OR_LOW_CONFIDENCE = "BLUR_OR_LOW_CONFIDENCE"  # 字迹模糊/反光低置信度


class VisualRiskItem(BaseModel):
    """单条独立的视觉风险记录（不同风险必须拆分为独立条目，严禁混写）。"""

    risk_type: VisualRiskType = Field(
        description=(
            "视觉风险类型枚举：ALTERATION（数据被划掉重写/手写涂改）、"
            "STAMP_OCCLUSION（印章压住关键文字或金额数字）、"
            "BLUR_OR_LOW_CONFIDENCE（严重模糊、强反光或字迹无法辨认）。"
        )
    )
    location: str = Field(
        description=(
            "该项风险所在的简短中文位置，如「第 1 行数量与小计金额」「第 2、3 行金额栏」「底部汇总 · 小写合计」。"
        )
    )
    detail: str = Field(
        description=(
            "仅针对当前这一项风险本身的简短中文现象说明（例如「原打印数量 20 被划掉并手写改为 28」），"
            "严禁把其他类型的风险（如印章或其他位置问题）混写进本字段。"
        )
    )


class ExtractedLineItem(BaseModel):
    """模型直接提取的单条商品明细（数字用字符串传递，杜绝 JSON 浮点精度误差）。"""

    product_name: Optional[str] = Field(
        description="品名/商品名称，原样提取；实在无法辨认填 null。"
    )
    unit: Optional[str] = Field(
        description="计量单位（如 个、箱、件、套、kg 等）；无或无法辨认填 null。"
    )
    quantity: Optional[str] = Field(
        description="数量，原样抄录纸面有效数字字符串（如 '28' 或 '12.5'），严禁推算；无法辨认填 null。"
    )
    unit_price: Optional[str] = Field(
        description="单价，原样抄录纸面有效数字字符串（如 '45.00'），严禁推算；无法辨认填 null。"
    )
    amount: Optional[str] = Field(
        description="该行小计金额，原样抄录纸面所写有效数字字符串（如 '760.00'），即使与数量×单价不符也必须原样抄录；无法辨认填 null。"
    )


class ExtractedDeliveryNote(BaseModel):
    """模型结构化输出 Schema：包含单据抬头、明细列表、底部汇总与结构化视觉风险列表。"""

    supplier_name: Optional[str] = Field(
        description="供应商/销货单位/开单厂名，通常在单据顶部标题或底部盖章处；缺失填 null。"
    )
    customer_name: Optional[str] = Field(
        description="客户/收货单位/购货单位名称；缺失填 null。"
    )
    document_date: Optional[str] = Field(
        description="单据/送货日期，统一标准化为 YYYY-MM-DD 格式；缺失或无法识别填 null。"
    )
    order_no: Optional[str] = Field(
        description="单号/送货单号；缺失填 null。"
    )
    items: list[ExtractedLineItem] = Field(
        description="商品明细列表，按纸面从上到下顺序提取，仅包含明细行，不含表头和底部合计行。"
    )
    total_amount_words: Optional[str] = Field(
        description="底部合计大写金额原文（保留中文大写或英文大写原貌，不翻译不改写）；缺失填 null。"
    )
    total_amount_figures: Optional[str] = Field(
        description="底部合计小写金额数字字符串（如 '3425.00'），必须原样抄录严禁自行加总替换；无法辨认填 null。"
    )
    visual_risks: list[VisualRiskItem] = Field(
        description=(
            "结构化视觉风险列表。无任何涂改、印章压字遮挡或严重模糊时必须返回空数组 []；"
            "若同时存在多种或不同位置的风险，必须拆分为多条独立的 VisualRiskItem，严禁合并混写。"
        )
    )


# ---------------------------------------------------------------------------
# 2. 业务层 Domain Models（全链路严格使用 Decimal）
# ---------------------------------------------------------------------------


class LineItem(BaseModel):
    """业务层明细行（所有数值均为 Decimal 或 None）。"""

    line_no: int
    product_name: Optional[str] = None
    unit: Optional[str] = None
    quantity: Optional[Decimal] = None
    unit_price: Optional[Decimal] = None
    amount: Optional[Decimal] = None
    raw_quantity: Optional[str] = None
    raw_unit_price: Optional[str] = None
    raw_amount: Optional[str] = None
    parse_errors: dict[str, str] = Field(default_factory=dict)


class DeliveryNote(BaseModel):
    """业务层送货单对象（供确定性核账与后续 FastAPI/SQLite 直接复用）。"""

    supplier_name: Optional[str] = None
    customer_name: Optional[str] = None
    document_date: Optional[str] = None
    raw_document_date: Optional[str] = None
    order_no: Optional[str] = None
    items: list[LineItem] = Field(default_factory=list)
    total_amount_words: Optional[str] = None
    total_amount_figures: Optional[Decimal] = None
    raw_total_amount_figures: Optional[str] = None
    parse_errors: dict[str, str] = Field(default_factory=dict)
    visual_risks: list[VisualRiskItem] = Field(default_factory=list)

    @property
    def has_alteration(self) -> bool:
        return any(r.risk_type == VisualRiskType.ALTERATION for r in self.visual_risks)

    @property
    def has_stamp_occlusion(self) -> bool:
        return any(r.risk_type == VisualRiskType.STAMP_OCCLUSION for r in self.visual_risks)

    @property
    def has_blur_or_low_confidence(self) -> bool:
        return any(
            r.risk_type == VisualRiskType.BLUR_OR_LOW_CONFIDENCE for r in self.visual_risks
        )

    @classmethod
    def from_extracted(cls, extracted: ExtractedDeliveryNote) -> DeliveryNote:
        """将模型输出的原始结构安全转换为全 Decimal 业务对象。"""
        items: list[LineItem] = []
        for idx, raw_item in enumerate(extracted.items, start=1):
            qty, qty_err = parse_decimal_value(raw_item.quantity)
            price, price_err = parse_decimal_value(raw_item.unit_price)
            amt, amt_err = parse_decimal_value(raw_item.amount)

            item_errors: dict[str, str] = {}
            if qty_err:
                item_errors["quantity"] = qty_err
            if price_err:
                item_errors["unit_price"] = price_err
            if amt_err:
                item_errors["amount"] = amt_err

            items.append(
                LineItem(
                    line_no=idx,
                    product_name=clean_optional_text(raw_item.product_name),
                    unit=clean_optional_text(raw_item.unit),
                    quantity=qty,
                    unit_price=price,
                    amount=amt,
                    raw_quantity=clean_optional_text(raw_item.quantity),
                    raw_unit_price=clean_optional_text(raw_item.unit_price),
                    raw_amount=clean_optional_text(raw_item.amount),
                    parse_errors=item_errors,
                )
            )

        total_fig, total_err = parse_decimal_value(extracted.total_amount_figures)
        note_errors: dict[str, str] = {}
        if total_err:
            note_errors["total_amount_figures"] = total_err

        raw_doc_date = clean_optional_text(extracted.document_date)
        normalized_date = normalize_document_date(raw_doc_date)

        cleaned_risks: list[VisualRiskItem] = []
        seen_keys: set[tuple[VisualRiskType, str, str]] = set()
        for risk in extracted.visual_risks:
            loc = (clean_optional_text(risk.location) or "整单").strip()
            detail = (clean_optional_text(risk.detail) or "").strip()
            if not detail:
                continue
            dedup_key = (risk.risk_type, loc, detail)
            if dedup_key in seen_keys:
                continue
            seen_keys.add(dedup_key)
            cleaned_risks.append(
                VisualRiskItem(
                    risk_type=risk.risk_type,
                    location=loc,
                    detail=detail,
                )
            )

        return cls(
            supplier_name=clean_optional_text(extracted.supplier_name),
            customer_name=clean_optional_text(extracted.customer_name),
            document_date=normalized_date,
            raw_document_date=raw_doc_date,
            order_no=clean_optional_text(extracted.order_no),
            items=items,
            total_amount_words=clean_optional_text(extracted.total_amount_words),
            total_amount_figures=total_fig,
            raw_total_amount_figures=clean_optional_text(extracted.total_amount_figures),
            parse_errors=note_errors,
            visual_risks=cleaned_risks,
        )


# ---------------------------------------------------------------------------
# 3. 统一核账告警模型 ValidationIssue、报告与统一 API 错误结构
# ---------------------------------------------------------------------------


class LightStatus(str, Enum):
    """红黄绿三色核账状态灯。"""

    GREEN = "GREEN"
    YELLOW = "YELLOW"
    RED = "RED"


class IssueCode(str, Enum):
    """固定核账告警错误码枚举（红黄灯共用）。"""

    ROW_MATH_MISMATCH = "ROW_MATH_MISMATCH"
    TOTAL_SUM_MISMATCH = "TOTAL_SUM_MISMATCH"
    WORDS_FIGURES_MISMATCH = "WORDS_FIGURES_MISMATCH"
    MISSING_REQUIRED_VALUE = "MISSING_REQUIRED_VALUE"
    VISUAL_ALTERATION = "VISUAL_ALTERATION"
    VISUAL_STAMP_OCCLUSION = "VISUAL_STAMP_OCCLUSION"
    VISUAL_BLUR = "VISUAL_BLUR"
    MISSING_HEADER_FIELD = "MISSING_HEADER_FIELD"
    DUPLICATE_DOCUMENT = "DUPLICATE_DOCUMENT"


ISSUE_TITLES: dict[IssueCode, str] = {
    IssueCode.ROW_MATH_MISMATCH: "乘法不符",
    IssueCode.TOTAL_SUM_MISMATCH: "合计不符",
    IssueCode.WORDS_FIGURES_MISMATCH: "大小写矛盾",
    IssueCode.MISSING_REQUIRED_VALUE: "关键数值缺失",
    IssueCode.VISUAL_ALTERATION: "手写涂改",
    IssueCode.VISUAL_STAMP_OCCLUSION: "印章遮挡",
    IssueCode.VISUAL_BLUR: "字迹模糊",
    IssueCode.MISSING_HEADER_FIELD: "抬头缺失",
    IssueCode.DUPLICATE_DOCUMENT: "疑似重单",
}


class ValidationIssue(BaseModel):
    """红灯与黄灯统一核账告警结构。

    注意：`field` 与 `row_index` 仅供程序/前端精准定位高亮使用，严禁直接拼接到用户展示文案中。
    """

    code: IssueCode
    level: Literal["RED", "YELLOW"]
    title: str
    row_index: Optional[int] = None
    field: str
    location_label: str
    message: str


class ReconciliationReport(BaseModel):
    """确定性核账引擎输出报告。"""

    status: LightStatus
    red_errors: list[ValidationIssue] = Field(default_factory=list)
    yellow_warnings: list[ValidationIssue] = Field(default_factory=list)
    computed_items_total: Optional[Decimal] = None
    parsed_words_amount: Optional[Decimal] = None

    @property
    def issues(self) -> list[ValidationIssue]:
        return [*self.red_errors, *self.yellow_warnings]


class ApiErrorResponse(BaseModel):
    """统一 API 异常响应模型（供后续 FastAPI 全局异常处理器直接返回）。"""

    error_code: str
    message: str
    detail: Optional[Any] = None


class TokenUsage(BaseModel):
    """单次或累计 Token 消耗统计。"""

    input_tokens: int = 0
    output_tokens: int = 0
    thought_tokens: int = 0
    total_tokens: int = 0

    def __add__(self, other: TokenUsage) -> TokenUsage:
        return TokenUsage(
            input_tokens=self.input_tokens + other.input_tokens,
            output_tokens=self.output_tokens + other.output_tokens,
            thought_tokens=self.thought_tokens + other.thought_tokens,
            total_tokens=self.total_tokens + other.total_tokens,
        )


class ExtractionRoundResult(BaseModel):
    """单轮 Gemini 提取结果与性能元数据。"""

    round_no: int
    note: DeliveryNote
    elapsed_seconds: float
    usage: TokenUsage
    raw_json: Optional[str] = None


class PipelineResult(BaseModel):
    """流水线统一返回对象（完整记录 1~2 轮过程与最终结论）。"""

    file_path: str
    file_name: str
    image_info: dict[str, Any] = Field(default_factory=dict)
    first_round: ExtractionRoundResult
    second_round: Optional[ExtractionRoundResult] = None
    final_extraction: DeliveryNote
    first_report: ReconciliationReport
    final_report: ReconciliationReport
    rounds_executed: int
    total_elapsed_seconds: float
    total_usage: TokenUsage
    model_name: str
    thinking_level: str
