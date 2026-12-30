"""双 Sheet 财务级 Excel 内存导出模块（1080p 一屏宽、原生公式汇总、紧凑动态行高）。"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from io import BytesIO
import math
import re
from typing import Sequence
import unicodedata

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.worksheet import Worksheet

try:
    from openpyxl.worksheet.errors import IgnoredError, IgnoredErrors
except ImportError:  # pragma: no cover
    IgnoredError = None  # type: ignore[assignment]
    IgnoredErrors = None  # type: ignore[assignment]

from app.database import TZ_CN
from app.models import IssueCode, LightStatus
from app.schemas_api import ConfirmStatus, DocumentDetailResponse

MONEY_FORMAT = "#,##0.00"
QTY_FORMAT = "#,##0.##"
TEXT_FORMAT = "@"

# Sheet 1（10 列，总宽 = 165）
SHEET1_COLUMNS: tuple[tuple[str, float], ...] = (
    ("序号", 6),
    ("单据日期", 12),
    ("送货单号", 16),
    ("客户", 22),
    ("供应商", 20),
    ("单据金额(元)", 15),
    ("核账灯", 9),
    ("审核状态", 15),
    ("上传时间", 16),
    ("备注说明", 34),
)

# Sheet 2（9 列，总宽 = 133）
SHEET2_COLUMNS: tuple[tuple[str, float], ...] = (
    ("序号", 6),
    ("单据日期", 12),
    ("送货单号", 16),
    ("客户", 22),
    ("品名", 30),
    ("单位", 10),
    ("数量", 10),
    ("单价", 12),
    ("小计金额", 15),
)

_STATUS_CN: dict[LightStatus, str] = {
    LightStatus.GREEN: "绿灯",
    LightStatus.YELLOW: "黄灯",
    LightStatus.RED: "红灯",
}

# 柔和低饱和状态灯语义配色
_STATUS_STYLE: dict[LightStatus, tuple[PatternFill, Font]] = {
    LightStatus.GREEN: (
        PatternFill(fill_type="solid", fgColor="ECFDF5"),
        Font(name="Microsoft YaHei", size=10, bold=True, color="047857"),
    ),
    LightStatus.YELLOW: (
        PatternFill(fill_type="solid", fgColor="FFFBEB"),
        Font(name="Microsoft YaHei", size=10, bold=True, color="B45309"),
    ),
    LightStatus.RED: (
        PatternFill(fill_type="solid", fgColor="FEF2F2"),
        Font(name="Microsoft YaHei", size=10, bold=True, color="B91C1C"),
    ),
}

# 统一字号与配色规范
_TITLE_FONT = Font(name="Microsoft YaHei", size=15, bold=True, color="0F172A")
_META_FONT = Font(name="Microsoft YaHei", size=9.5, color="64748B")
_HEADER_FONT = Font(name="Microsoft YaHei", size=10.5, bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill(fill_type="solid", fgColor="1E293B")

_BODY_FONT = Font(name="Microsoft YaHei", size=10, color="1E293B")
_AMOUNT_FONT = Font(name="Microsoft YaHei", size=10, bold=True, color="0F172A")
_MUTED_FONT = Font(name="Microsoft YaHei", size=10, color="64748B")

_ZEBRA_ODD_FILL = PatternFill(fill_type="solid", fgColor="FFFFFF")
_ZEBRA_EVEN_FILL = PatternFill(fill_type="solid", fgColor="F8FAFC")

_TOTAL_FONT = Font(name="Microsoft YaHei", size=10.5, bold=True, color="0F172A")
_TOTAL_FILL = PatternFill(fill_type="solid", fgColor="F1F5F9")

_THIN_GRID = Side(border_style="thin", color="CBD5E1")
_HEADER_SIDE = Side(border_style="thin", color="334155")
_TOTAL_TOP = Side(border_style="thin", color="64748B")
_TOTAL_BOTTOM_DOUBLE = Side(border_style="double", color="0F172A")

_DATA_BORDER = Border(
    left=_THIN_GRID,
    right=_THIN_GRID,
    top=_THIN_GRID,
    bottom=_THIN_GRID,
)
_HEADER_BORDER = Border(
    left=_HEADER_SIDE,
    right=_HEADER_SIDE,
    top=_HEADER_SIDE,
    bottom=_HEADER_SIDE,
)
_TOTAL_BORDER = Border(
    left=_THIN_GRID,
    right=_THIN_GRID,
    top=_TOTAL_TOP,
    bottom=_TOTAL_BOTTOM_DOUBLE,
)

_DIFF_RE = re.compile(r"差额\s*([0-9]+(?:\.[0-9]+)?)")


def _line_display_width(text: str) -> int:
    """按中文全角宽字符记 2、ASCII 字母数字记 1 计算单段渲染宽度。"""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
    return width


def _calc_wrapped_row_height(cells_with_widths: Sequence[tuple[str, float]]) -> float:
    """遍历允许换行的列精准估算渲染行数，单行统一 24pt，多行严格套用 max(24, lines*15 + 10)。"""
    max_lines = 1
    for text, col_width in cells_with_widths:
        if not text:
            continue
        effective_chars = max(6, int(col_width) - 2)
        lines = sum(
            max(1, math.ceil(_line_display_width(para) / effective_chars))
            for para in text.split("\n")
        )
        if lines > max_lines:
            max_lines = lines

    if max_lines <= 1:
        return 24.0
    return float(max(24, max_lines * 15 + 10))


def _shorten_location(loc: str) -> str:
    """精简位置描述（去空格与冗长前缀），用于财务短备注。"""
    cleaned = re.sub(r"\s+", "", (loc or "").strip())
    if not cleaned:
        return "整单"
    cleaned = cleaned.replace("底部汇总·小写合计", "底部合计")
    cleaned = cleaned.replace("底部汇总·大写金额", "底部大写")
    cleaned = cleaned.replace("底部汇总·", "底部")
    cleaned = cleaned.replace("抬头·", "")
    # 针对“第1行数量与金额栏”等偏长描述做适度压缩
    cleaned = cleaned.replace("数量与金额栏", "数量金额")
    cleaned = cleaned.replace("数量与小计金额", "数量金额")
    return cleaned


def _format_confirm_status(doc: DocumentDetailResponse) -> str:
    """将是否人工修改合并进审核状态展示。"""
    if doc.confirm_status == ConfirmStatus.AUTO_PASSED:
        return "自动通过"
    if doc.confirm_status == ConfirmStatus.CONFIRMED:
        return "已人工通过(改)" if doc.is_manually_edited else "已人工通过"
    return "待人工审核(改)" if doc.is_manually_edited else "待人工审核"


def _format_concise_remark(doc: DocumentDetailResponse) -> str:
    """将结构化核账告警归并精炼为干练财务短摘要（杜绝流程废话与口语化描述）。"""
    report = doc.validation_report
    clauses: list[str] = []

    # 1. 红灯核心错账摘要（保留行号与差额）
    missing_locs: list[str] = []
    for err in report.red_errors:
        diff_match = _DIFF_RE.search(err.message or "")
        diff_str = diff_match.group(1) if diff_match else None

        if err.code == IssueCode.ROW_MATH_MISMATCH:
            parts: list[str] = []
            if err.row_index is not None:
                parts.append(f"第{err.row_index}行")
            if diff_str:
                parts.append(f"差{diff_str}")
            suffix = f"({', '.join(parts)})" if parts else ""
            clauses.append(f"乘法不符{suffix}")
        elif err.code == IssueCode.TOTAL_SUM_MISMATCH:
            clauses.append(f"合计不符(差{diff_str})" if diff_str else "合计不符")
        elif err.code == IssueCode.WORDS_FIGURES_MISMATCH:
            if diff_str:
                clauses.append(f"大小写矛盾(差{diff_str})")
            else:
                clauses.append("大写金额无法解析")
        elif err.code == IssueCode.MISSING_REQUIRED_VALUE:
            loc = _shorten_location(err.location_label)
            if loc not in missing_locs:
                missing_locs.append(loc)
        else:
            clauses.append(err.title)

    if missing_locs:
        clauses.append(f"数值缺失({'、'.join(missing_locs)})")

    # 2. 黄灯风控按类型归并（只留短标签 + 位置）
    grouped_yellows: dict[IssueCode, list[str]] = {}
    yellow_order: list[IssueCode] = []
    for warn in report.yellow_warnings:
        if warn.code not in grouped_yellows:
            grouped_yellows[warn.code] = []
            yellow_order.append(warn.code)
        loc = _shorten_location(warn.location_label)
        if loc not in grouped_yellows[warn.code]:
            grouped_yellows[warn.code].append(loc)

    for code in yellow_order:
        locs = grouped_yellows[code]
        if code == IssueCode.DUPLICATE_DOCUMENT:
            if doc.duplicate_of_id:
                clauses.append(f"疑似重单(与#{doc.duplicate_of_id}重复)")
            else:
                clauses.append("疑似重单")
        elif code == IssueCode.VISUAL_ALTERATION:
            clauses.append(f"手写涂改({'、'.join(locs)})")
        elif code == IssueCode.VISUAL_STAMP_OCCLUSION:
            clauses.append(f"印章遮挡({'、'.join(locs)})")
        elif code == IssueCode.VISUAL_BLUR:
            clauses.append(f"字迹模糊({'、'.join(locs)})")
        elif code == IssueCode.MISSING_HEADER_FIELD:
            clauses.append(f"抬头缺失({'、'.join(locs)})")

    if clauses:
        return "；".join(clauses)
    if doc.is_manually_edited:
        return "已人工核改"
    return "-"


def _configure_sheet_chrome(
    ws: Worksheet,
    *,
    title_text: str,
    meta_text: str,
    columns: Sequence[tuple[str, float]],
) -> None:
    """统一配置 3 行财务门面抬头、深色表头、隐藏网格线、冻结窗格与横向打印自适应。"""
    col_count = len(columns)
    last_col_letter = get_column_letter(col_count)

    # 隐藏表外默认网格线，保证清爽财务报表画布
    ws.views.sheetView[0].showGridLines = False

    # 第 1 行：报表主标题（合并居中，34pt）
    ws.merge_cells(f"A1:{last_col_letter}1")
    title_cell = ws["A1"]
    title_cell.value = title_text
    title_cell.font = _TITLE_FONT
    title_cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.row_dimensions[1].height = 34

    # 第 2 行：导出元信息条（合并左对齐，22pt）
    ws.merge_cells(f"A2:{last_col_letter}2")
    meta_cell = ws["A2"]
    meta_cell.value = meta_text
    meta_cell.font = _META_FONT
    meta_cell.alignment = Alignment(horizontal="left", vertical="center")
    ws.row_dimensions[2].height = 22

    # 第 3 行：深石板蓝专业表头（28pt）
    ws.row_dimensions[3].height = 28
    for col_idx, (header_name, width) in enumerate(columns, start=1):
        cell = ws.cell(row=3, column=col_idx, value=header_name)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = _HEADER_BORDER
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    # 冻结前 3 行，滚动时标题与表头常驻顶部
    ws.freeze_panes = "A4"

    # 横向 A4 打印、自适应 1 页宽，翻页重复前 3 行
    ws.page_setup.orientation = ws.ORIENTATION_LANDSCAPE
    ws.page_setup.paperSize = ws.PAPERSIZE_A4
    ws.sheet_properties.pageSetUpPr.fitToPage = True
    ws.page_setup.fitToWidth = 1
    ws.page_setup.fitToHeight = 0
    ws.print_title_rows = "1:3"


def _suppress_number_as_text_warning(ws: Worksheet, sqref: str) -> None:
    """消除纯数字单号/日期在 Excel 中的绿色小三角告警。"""
    if IgnoredError is None or IgnoredErrors is None or not sqref:
        return
    ws.ignored_errors = IgnoredErrors(
        ignoredError=[IgnoredError(sqref=sqref, numberStoredAsText=True)]
    )


def _format_upload_time_short(uploaded_at: str) -> str:
    """精简上传时间为 YYYY-MM-DD HH:MM（去掉秒）。"""
    text = (uploaded_at or "").strip()
    return text[:16] if len(text) >= 16 else text


def build_reconciliation_workbook_bytes(
    documents: Sequence[DocumentDetailResponse],
    *,
    scope_label: str = "含全部筛选结果",
) -> bytes:
    """在内存中构建财务级双 Sheet 对账报表（单据汇总表 + 商品明细表）。"""
    wb = Workbook()
    exported_at = datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M")

    # ==================================================================
    # Sheet 1：单据汇总表（10 列，总宽 165）
    # ==================================================================
    ws_summary = wb.active
    assert ws_summary is not None
    ws_summary.title = "单据汇总表"

    summary_meta = (
        f"导出时间：{exported_at}  ｜  单据数量：{len(documents)} 笔  ｜  范围：{scope_label}"
    )
    _configure_sheet_chrome(
        ws_summary,
        title_text="送货单对账汇总表",
        meta_text=summary_meta,
        columns=SHEET1_COLUMNS,
    )

    first_data_row = 4
    for seq_no, doc in enumerate(documents, start=1):
        curr_row = first_data_row + seq_no - 1
        zebra_fill = _ZEBRA_EVEN_FILL if seq_no % 2 == 0 else _ZEBRA_ODD_FILL

        customer_str = doc.customer_name or ""
        supplier_str = doc.supplier_name or ""
        remark_str = _format_concise_remark(doc)
        confirm_str = _format_confirm_status(doc)
        upload_short = _format_upload_time_short(doc.uploaded_at)

        row_values = [
            seq_no,
            str(doc.document_date or ""),
            str(doc.order_no or ""),
            customer_str,
            supplier_str,
            doc.total_amount_figures,
            _STATUS_CN[doc.status],
            confirm_str,
            upload_short,
            remark_str,
        ]

        for col_idx, val in enumerate(row_values, start=1):
            cell = ws_summary.cell(row=curr_row, column=col_idx, value=val)
            cell.font = _BODY_FONT
            cell.fill = zebra_fill
            cell.border = _DATA_BORDER

            if col_idx == 1:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 2:
                cell.number_format = TEXT_FORMAT
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 3:
                cell.number_format = TEXT_FORMAT
                cell.alignment = Alignment(horizontal="left", vertical="center")
            elif col_idx in (4, 5):
                cell.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
            elif col_idx == 6:
                cell.font = _AMOUNT_FONT
                cell.number_format = MONEY_FORMAT
                cell.alignment = Alignment(horizontal="right", vertical="center")
            elif col_idx == 7:
                # 核账灯使用低饱和独立语义配色，不被斑马纹覆盖
                st_fill, st_font = _STATUS_STYLE[doc.status]
                cell.fill = st_fill
                cell.font = st_font
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 8:
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 9:
                cell.number_format = TEXT_FORMAT
                cell.font = _MUTED_FONT
                cell.alignment = Alignment(horizontal="center", vertical="center")
            elif col_idx == 10:
                if remark_str == "-":
                    cell.font = _MUTED_FONT
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                else:
                    cell.alignment = Alignment(
                        horizontal="left", vertical="center", wrap_text=True
                    )

        ws_summary.row_dimensions[curr_row].height = _calc_wrapped_row_height(
            [
                (customer_str, SHEET1_COLUMNS[3][1]),
                (supplier_str, SHEET1_COLUMNS[4][1]),
                (remark_str, SHEET1_COLUMNS[9][1]),
            ]
        )

    last_s1_data_row = first_data_row + len(documents) - 1
    if documents:
        _suppress_number_as_text_warning(
            ws_summary,
            f"B{first_data_row}:C{last_s1_data_row} I{first_data_row}:I{last_s1_data_row}",
        )

    # Sheet 1 合计行（浅灰蓝底 + 财务双实线下边框 + 原生 =SUM 公式）
    s1_total_row = first_data_row + len(documents)
    ws_summary.row_dimensions[s1_total_row].height = 28
    s1_sum_value: object = (
        f"=SUM(F{first_data_row}:F{last_s1_data_row})" if documents else Decimal("0.00")
    )
    s1_total_cells = [
        "合计",
        f"共 {len(documents)} 笔",
        "",
        "",
        "",
        s1_sum_value,
        "",
        "",
        "",
        "",
    ]
    for col_idx, val in enumerate(s1_total_cells, start=1):
        cell = ws_summary.cell(row=s1_total_row, column=col_idx, value=val)
        cell.font = _TOTAL_FONT
        cell.fill = _TOTAL_FILL
        cell.border = _TOTAL_BORDER
        if col_idx == 6:
            cell.number_format = MONEY_FORMAT
            cell.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx in (1, 2):
            cell.alignment = Alignment(horizontal="center", vertical="center")
        else:
            cell.alignment = Alignment(horizontal="left", vertical="center")

    # ==================================================================
    # Sheet 2：商品明细表（9 列，总宽 133）
    # ==================================================================
    ws_items = wb.create_sheet(title="商品明细表")
    total_item_count = sum(len(doc.final_data.items) for doc in documents)
    items_meta = (
        f"导出时间：{exported_at}  ｜  单据数量：{len(documents)} 笔  ｜  "
        f"明细行数：{total_item_count} 条  ｜  范围：{scope_label}"
    )
    _configure_sheet_chrome(
        ws_items,
        title_text="送货单商品明细表",
        meta_text=items_meta,
        columns=SHEET2_COLUMNS,
    )

    item_seq = 0
    for doc in documents:
        customer_str = doc.customer_name or ""
        doc_date_str = str(doc.document_date or "")
        order_no_str = str(doc.order_no or "")

        for item in doc.final_data.items:
            item_seq += 1
            curr_row = first_data_row + item_seq - 1
            zebra_fill = _ZEBRA_EVEN_FILL if item_seq % 2 == 0 else _ZEBRA_ODD_FILL
            product_str = item.product_name or ""

            row_values = [
                item_seq,
                doc_date_str,
                order_no_str,
                customer_str,
                product_str,
                item.unit or "",
                item.quantity,
                item.unit_price,
                item.amount,
            ]
            for col_idx, val in enumerate(row_values, start=1):
                cell = ws_items.cell(row=curr_row, column=col_idx, value=val)
                cell.font = _BODY_FONT
                cell.fill = zebra_fill
                cell.border = _DATA_BORDER

                if col_idx in (1, 6):
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif col_idx == 2:
                    cell.number_format = TEXT_FORMAT
                    cell.alignment = Alignment(horizontal="center", vertical="center")
                elif col_idx == 3:
                    cell.number_format = TEXT_FORMAT
                    cell.alignment = Alignment(horizontal="left", vertical="center")
                elif col_idx in (4, 5):
                    cell.alignment = Alignment(
                        horizontal="left", vertical="center", wrap_text=True
                    )
                elif col_idx == 7:
                    cell.number_format = QTY_FORMAT
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                elif col_idx == 8:
                    cell.number_format = MONEY_FORMAT
                    cell.alignment = Alignment(horizontal="right", vertical="center")
                elif col_idx == 9:
                    cell.font = _AMOUNT_FONT
                    cell.number_format = MONEY_FORMAT
                    cell.alignment = Alignment(horizontal="right", vertical="center")

            ws_items.row_dimensions[curr_row].height = _calc_wrapped_row_height(
                [
                    (customer_str, SHEET2_COLUMNS[3][1]),
                    (product_str, SHEET2_COLUMNS[4][1]),
                ]
            )

    last_s2_data_row = first_data_row + item_seq - 1
    if item_seq > 0:
        _suppress_number_as_text_warning(
            ws_items,
            f"B{first_data_row}:C{last_s2_data_row}",
        )

    # Sheet 2 合计行（原生 =SUM 公式 + 财务双实线下边框）
    s2_total_row = first_data_row + item_seq
    ws_items.row_dimensions[s2_total_row].height = 28
    s2_sum_value: object = (
        f"=SUM(I{first_data_row}:I{last_s2_data_row})" if item_seq > 0 else Decimal("0.00")
    )
    s2_total_cells = [
        "合计",
        "",
        "",
        "",
        f"共 {item_seq} 条明细",
        "",
        "",
        "",
        s2_sum_value,
    ]
    for col_idx, val in enumerate(s2_total_cells, start=1):
        cell = ws_items.cell(row=s2_total_row, column=col_idx, value=val)
        cell.font = _TOTAL_FONT
        cell.fill = _TOTAL_FILL
        cell.border = _TOTAL_BORDER
        if col_idx == 9:
            cell.number_format = MONEY_FORMAT
            cell.alignment = Alignment(horizontal="right", vertical="center")
        elif col_idx == 1:
            cell.alignment = Alignment(horizontal="center", vertical="center")
        else:
            cell.alignment = Alignment(horizontal="left", vertical="center")

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
