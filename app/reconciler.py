"""确定性核账引擎（纯 Python + Decimal，统一产出 ValidationIssue）。"""

from __future__ import annotations

import re
from decimal import Decimal
from typing import Literal, Optional

from app.amount_parser import parse_amount_in_words
from app.models import (
    ISSUE_TITLES,
    DeliveryNote,
    IssueCode,
    LightStatus,
    ReconciliationReport,
    ValidationIssue,
    VisualRiskType,
)

TOLERANCE = Decimal("0.01")
_SINGLE_ROW_RE = re.compile(r"^第\s*(\d+)\s*行(?![、,，/~～\-至到及和\d])")

_RISK_TYPE_TO_CODE: dict[VisualRiskType, IssueCode] = {
    VisualRiskType.ALTERATION: IssueCode.VISUAL_ALTERATION,
    VisualRiskType.STAMP_OCCLUSION: IssueCode.VISUAL_STAMP_OCCLUSION,
    VisualRiskType.BLUR_OR_LOW_CONFIDENCE: IssueCode.VISUAL_BLUR,
}


def _fmt_number(value: Decimal, money: bool = False) -> str:
    """格式化 Decimal 用于中文告警展示（保留高精度，金额默认至少 2 位小数）。"""
    plain = format(value, "f")
    if "." in plain:
        plain = plain.rstrip("0").rstrip(".")
    if plain in ("", "-0"):
        plain = "0"

    if not money:
        return plain

    if "." not in plain:
        return f"{plain}.00"
    if len(plain.split(".", 1)[1]) == 1:
        return f"{plain}0"
    return plain


def _make_issue(
    code: IssueCode,
    level: Literal["RED", "YELLOW"],
    field: str,
    location_label: str,
    message: str,
    row_index: Optional[int] = None,
) -> ValidationIssue:
    """构造标准化 ValidationIssue，标题由错误码确定性映射。"""
    return ValidationIssue(
        code=code,
        level=level,
        title=ISSUE_TITLES[code],
        row_index=row_index,
        field=field,
        location_label=location_label,
        message=message,
    )


def _infer_single_row_index(location: str) -> Optional[int]:
    """若视觉风险位置明确仅指向某单一行（如「第 1 行数量与金额」），提取行号供前端高亮。"""
    if any(sep in location for sep in ("底部", "合计", "总计", "抬头")):
        return None
    match = _SINGLE_ROW_RE.match(location.strip())
    if not match:
        return None
    return int(match.group(1))


def _format_risk_message(detail: str) -> str:
    """规范化单条视觉风险文案，保证不套叠括号且句尾干练。"""
    cleaned = detail.strip().rstrip("。.;；，, ")
    if not cleaned:
        return "检测到视觉风险，请人工复核。"
    if any(k in cleaned for k in ("复核", "核对", "核实", "确认")):
        return f"{cleaned}。"
    return f"{cleaned}，请人工复核。"


def reconcile_delivery_note(note: DeliveryNote) -> ReconciliationReport:
    """对业务层送货单执行确定性 4 红线 + 2 黄线核账校验。"""
    red_errors: list[ValidationIssue] = []
    yellow_warnings: list[ValidationIssue] = []

    # ------------------------------------------------------------------
    # 红线规则 4：核心数值完整性与合法性（明细非空、数值非空且非负）
    # ------------------------------------------------------------------
    if not note.items:
        red_errors.append(
            _make_issue(
                code=IssueCode.MISSING_REQUIRED_VALUE,
                level="RED",
                field="items",
                location_label="整单",
                row_index=None,
                message="未识别到任何商品明细行，无法进行金额核对。",
            )
        )

    valid_row_amounts: list[Decimal] = []
    all_rows_have_valid_amount = len(note.items) > 0

    for item in note.items:
        product_prefix = f"品名「{item.product_name}」" if item.product_name else "该行"
        row_values_valid = True

        for field_name, field_cn, val in (
            ("quantity", "数量", item.quantity),
            ("unit_price", "单价", item.unit_price),
            ("amount", "小计金额", item.amount),
        ):
            loc_label = f"第 {item.line_no} 行 · {field_cn}"
            if field_name in item.parse_errors:
                row_values_valid = False
                if field_name == "amount":
                    all_rows_have_valid_amount = False
                red_errors.append(
                    _make_issue(
                        code=IssueCode.MISSING_REQUIRED_VALUE,
                        level="RED",
                        field=field_name,
                        location_label=loc_label,
                        row_index=item.line_no,
                        message=f"{product_prefix}{field_cn}无效：{item.parse_errors[field_name]}。",
                    )
                )
            elif val is None:
                row_values_valid = False
                if field_name == "amount":
                    all_rows_have_valid_amount = False
                red_errors.append(
                    _make_issue(
                        code=IssueCode.MISSING_REQUIRED_VALUE,
                        level="RED",
                        field=field_name,
                        location_label=loc_label,
                        row_index=item.line_no,
                        message=f"{product_prefix}的{field_cn}缺失或无法辨认。",
                    )
                )
            elif val < Decimal("0"):
                row_values_valid = False
                if field_name == "amount":
                    all_rows_have_valid_amount = False
                red_errors.append(
                    _make_issue(
                        code=IssueCode.MISSING_REQUIRED_VALUE,
                        level="RED",
                        field=field_name,
                        location_label=loc_label,
                        row_index=item.line_no,
                        message=f"{product_prefix}的{field_cn}不能为负数，当前值为 {_fmt_number(val)}。",
                    )
                )

        if item.amount is not None and item.amount >= Decimal("0"):
            valid_row_amounts.append(item.amount)

        # --------------------------------------------------------------
        # 红线规则 1：行内乘法核对 |数量 × 单价 - 小计| <= 0.01
        # --------------------------------------------------------------
        if (
            row_values_valid
            and item.quantity is not None
            and item.unit_price is not None
            and item.amount is not None
        ):
            expected_amount = item.quantity * item.unit_price
            diff = abs(expected_amount - item.amount)
            if diff > TOLERANCE:
                prefix = f"品名「{item.product_name}」" if item.product_name else ""
                red_errors.append(
                    _make_issue(
                        code=IssueCode.ROW_MATH_MISMATCH,
                        level="RED",
                        field="amount",
                        location_label=f"第 {item.line_no} 行 · 小计金额",
                        row_index=item.line_no,
                        message=(
                            f"{prefix}数量 {_fmt_number(item.quantity)} × "
                            f"单价 {_fmt_number(item.unit_price)} = "
                            f"{_fmt_number(expected_amount, money=True)}，"
                            f"与单据小计 {_fmt_number(item.amount, money=True)} 不符，"
                            f"差额 {_fmt_number(diff, money=True)}。"
                        ),
                    )
                )

    # 校验底部小写合计完整性与非负性
    total_figures_valid = True
    if "total_amount_figures" in note.parse_errors:
        total_figures_valid = False
        red_errors.append(
            _make_issue(
                code=IssueCode.MISSING_REQUIRED_VALUE,
                level="RED",
                field="total_amount_figures",
                location_label="底部汇总 · 小写合计",
                row_index=None,
                message=f"底部小写合计金额无效：{note.parse_errors['total_amount_figures']}。",
            )
        )
    elif note.total_amount_figures is None:
        total_figures_valid = False
        red_errors.append(
            _make_issue(
                code=IssueCode.MISSING_REQUIRED_VALUE,
                level="RED",
                field="total_amount_figures",
                location_label="底部汇总 · 小写合计",
                row_index=None,
                message="底部小写合计金额缺失或无法辨认。",
            )
        )
    elif note.total_amount_figures < Decimal("0"):
        total_figures_valid = False
        red_errors.append(
            _make_issue(
                code=IssueCode.MISSING_REQUIRED_VALUE,
                level="RED",
                field="total_amount_figures",
                location_label="底部汇总 · 小写合计",
                row_index=None,
                message=(
                    "底部小写合计金额不能为负数，当前值为 "
                    f"{_fmt_number(note.total_amount_figures, money=True)}。"
                ),
            )
        )

    # ------------------------------------------------------------------
    # 红线规则 2：纵向加总核对 |所有行小计之和 - 小写合计| <= 0.01
    # ------------------------------------------------------------------
    computed_items_total: Optional[Decimal] = (
        sum(valid_row_amounts, Decimal("0")) if valid_row_amounts else None
    )

    if (
        all_rows_have_valid_amount
        and total_figures_valid
        and computed_items_total is not None
        and note.total_amount_figures is not None
    ):
        sum_diff = abs(computed_items_total - note.total_amount_figures)
        if sum_diff > TOLERANCE:
            red_errors.append(
                _make_issue(
                    code=IssueCode.TOTAL_SUM_MISMATCH,
                    level="RED",
                    field="total_amount_figures",
                    location_label="底部汇总 · 小写合计",
                    row_index=None,
                    message=(
                        f"各行小计加总为 {_fmt_number(computed_items_total, money=True)}，"
                        f"与单据小写合计 {_fmt_number(note.total_amount_figures, money=True)} 不符，"
                        f"差额 {_fmt_number(sum_diff, money=True)}。"
                    ),
                )
            )

    # ------------------------------------------------------------------
    # 红线规则 3：大小写金额一致性（中文大写 / 英文大写 -> Decimal）
    # ------------------------------------------------------------------
    parsed_words_amount: Optional[Decimal] = None
    if note.total_amount_words:
        parse_result = parse_amount_in_words(note.total_amount_words)
        if parse_result.value is None:
            reason = parse_result.error or "格式不支持"
            red_errors.append(
                _make_issue(
                    code=IssueCode.WORDS_FIGURES_MISMATCH,
                    level="RED",
                    field="total_amount_words",
                    location_label="底部汇总 · 大写金额",
                    row_index=None,
                    message=(
                        f"大写金额「{note.total_amount_words}」无法确定性解析"
                        f"（{reason}），无法与小写合计核对。"
                    ),
                )
            )
        else:
            parsed_words_amount = parse_result.value
            if parsed_words_amount < Decimal("0"):
                red_errors.append(
                    _make_issue(
                        code=IssueCode.WORDS_FIGURES_MISMATCH,
                        level="RED",
                        field="total_amount_words",
                        location_label="底部汇总 · 大写金额",
                        row_index=None,
                        message=(
                            f"大写金额「{note.total_amount_words}」解析为负数 "
                            f"{_fmt_number(parsed_words_amount, money=True)}，金额非法。"
                        ),
                    )
                )
            elif total_figures_valid and note.total_amount_figures is not None:
                words_diff = abs(parsed_words_amount - note.total_amount_figures)
                if words_diff > TOLERANCE:
                    red_errors.append(
                        _make_issue(
                            code=IssueCode.WORDS_FIGURES_MISMATCH,
                            level="RED",
                            field="total_amount_words",
                            location_label="底部汇总 · 大写金额",
                            row_index=None,
                            message=(
                                f"大写「{note.total_amount_words}」折算为 "
                                f"{_fmt_number(parsed_words_amount, money=True)}，"
                                f"与小写合计 {_fmt_number(note.total_amount_figures, money=True)} 不符，"
                                f"差额 {_fmt_number(words_diff, money=True)}。"
                            ),
                        )
                    )

    # ------------------------------------------------------------------
    # 黄线风控 1：结构化视觉风险列表（逐条独立映射，杜绝串台重复）
    # ------------------------------------------------------------------
    for risk in note.visual_risks:
        issue_code = _RISK_TYPE_TO_CODE[risk.risk_type]
        yellow_warnings.append(
            _make_issue(
                code=issue_code,
                level="YELLOW",
                field="visual_risks",
                location_label=risk.location,
                row_index=_infer_single_row_index(risk.location),
                message=_format_risk_message(risk.detail),
            )
        )

    # ------------------------------------------------------------------
    # 黄线风控 2：非金额关键抬头缺失（单据日期或客户名称）
    # ------------------------------------------------------------------
    if not note.document_date:
        if note.raw_document_date:
            date_msg = f"单据日期「{note.raw_document_date}」无法标准化为有效日期，请人工核实补录。"
        else:
            date_msg = "未识别到单据日期，请人工核实补录。"
        yellow_warnings.append(
            _make_issue(
                code=IssueCode.MISSING_HEADER_FIELD,
                level="YELLOW",
                field="document_date",
                location_label="抬头 · 单据日期",
                row_index=None,
                message=date_msg,
            )
        )

    if not note.customer_name:
        yellow_warnings.append(
            _make_issue(
                code=IssueCode.MISSING_HEADER_FIELD,
                level="YELLOW",
                field="customer_name",
                location_label="抬头 · 客户名称",
                row_index=None,
                message="未识别到客户或收货单位名称，请人工核实补录。",
            )
        )

    if red_errors:
        status = LightStatus.RED
    elif yellow_warnings:
        status = LightStatus.YELLOW
    else:
        status = LightStatus.GREEN

    return ReconciliationReport(
        status=status,
        red_errors=red_errors,
        yellow_warnings=yellow_warnings,
        computed_items_total=computed_items_total,
        parsed_words_amount=parsed_words_amount,
    )
