"""SQLite 本地存储、防重单检测、人工修改留痕与双日期查账汇总模块（纯标准库 sqlite3 + Decimal）。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Iterator, Optional

from app.config import PROJECT_ROOT
from app.models import (
    ISSUE_TITLES,
    DeliveryNote,
    IssueCode,
    LightStatus,
    LineItem,
    ReconciliationReport,
    ValidationIssue,
)
from app.reconciler import reconcile_delivery_note
from app.schemas_api import (
    ConfirmStatus,
    DateFilterField,
    DocumentDetailResponse,
    DocumentFilterSummary,
    DocumentListResponse,
    DocumentSummaryItem,
    FieldDiffEntry,
)

TZ_CN = timezone(timedelta(hours=8))
DEFAULT_DATA_DIR = PROJECT_ROOT / "data"
QUANTIZE_TWO = Decimal("0.01")


def now_cn_str() -> str:
    """返回东八区当前时间字符串 YYYY-MM-DD HH:MM:SS。"""
    return datetime.now(TZ_CN).strftime("%Y-%m-%d %H:%M:%S")


def format_decimal_str(value: Optional[Decimal], money: bool = False) -> Optional[str]:
    """将 Decimal 转为精确字符串落库或做修改留痕对比（绝不经过 float）。"""
    if value is None:
        return None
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


def safe_parse_db_decimal(text: Optional[str]) -> Optional[Decimal]:
    """安全将数据库 TEXT 字段还原为 Decimal。"""
    if text is None or not str(text).strip():
        return None
    try:
        return Decimal(str(text).strip())
    except InvalidOperation:
        return None


def validate_iso_date_param(raw: Optional[str], param_cn: str) -> Optional[str]:
    """校验查询参数中的 YYYY-MM-DD 日期格式。"""
    if raw is None or not raw.strip():
        return None
    cleaned = raw.strip()
    try:
        parsed = date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ValueError(f"{param_cn}「{raw}」格式无效，请使用 YYYY-MM-DD 格式。") from exc
    return parsed.isoformat()


@dataclass(frozen=True)
class DuplicateMatch:
    """防重单命中结果。"""

    duplicate_of_id: int
    matched_field: str
    message: str


def apply_duplicate_warning(
    report: ReconciliationReport,
    dup_match: Optional[DuplicateMatch],
) -> ReconciliationReport:
    """在基础确定性核账报告上幂等更新防重单黄灯告警，并在 GREEN 时自动降级为 YELLOW。"""
    filtered_yellows = [
        w for w in report.yellow_warnings if w.code != IssueCode.DUPLICATE_DOCUMENT
    ]
    if dup_match is not None:
        filtered_yellows.append(
            ValidationIssue(
                code=IssueCode.DUPLICATE_DOCUMENT,
                level="YELLOW",
                title=ISSUE_TITLES[IssueCode.DUPLICATE_DOCUMENT],
                row_index=None,
                field=dup_match.matched_field,
                location_label="整单",
                message=dup_match.message,
            )
        )

    if report.red_errors:
        new_status = LightStatus.RED
    elif filtered_yellows:
        new_status = LightStatus.YELLOW
    else:
        new_status = LightStatus.GREEN

    return ReconciliationReport(
        status=new_status,
        red_errors=list(report.red_errors),
        yellow_warnings=filtered_yellows,
        computed_items_total=report.computed_items_total,
        parsed_words_amount=report.parsed_words_amount,
    )


def _decimals_equal(a: Optional[Decimal], b: Optional[Decimal]) -> bool:
    if a is None and b is None:
        return True
    if a is None or b is None:
        return False
    return a == b


def compute_edit_diff(
    ai_raw_note: DeliveryNote,
    final_note: DeliveryNote,
) -> list[FieldDiffEntry]:
    """对比永不覆盖的 AI 原始提取结果与当前生效单据数据，生成规范的人工修改留痕。"""
    diffs: list[FieldDiffEntry] = []

    header_and_summary_text = (
        ("supplier_name", "抬头 · 供应商名称", ai_raw_note.supplier_name, final_note.supplier_name),
        ("customer_name", "抬头 · 客户名称", ai_raw_note.customer_name, final_note.customer_name),
        ("document_date", "抬头 · 单据日期", ai_raw_note.document_date, final_note.document_date),
        ("order_no", "抬头 · 单号", ai_raw_note.order_no, final_note.order_no),
        (
            "total_amount_words",
            "底部汇总 · 大写金额",
            ai_raw_note.total_amount_words,
            final_note.total_amount_words,
        ),
    )
    for field_key, label, before_val, after_val in header_and_summary_text:
        if (before_val or None) != (after_val or None):
            diffs.append(
                FieldDiffEntry(
                    field=field_key,
                    location_label=label,
                    before=before_val,
                    after=after_val,
                )
            )

    if not _decimals_equal(ai_raw_note.total_amount_figures, final_note.total_amount_figures):
        diffs.append(
            FieldDiffEntry(
                field="total_amount_figures",
                location_label="底部汇总 · 小写合计",
                before=format_decimal_str(ai_raw_note.total_amount_figures, money=True)
                or ai_raw_note.raw_total_amount_figures,
                after=format_decimal_str(final_note.total_amount_figures, money=True)
                or final_note.raw_total_amount_figures,
            )
        )

    max_rows = max(len(ai_raw_note.items), len(final_note.items))
    for idx in range(max_rows):
        row_no = idx + 1
        old_item: Optional[LineItem] = (
            ai_raw_note.items[idx] if idx < len(ai_raw_note.items) else None
        )
        new_item: Optional[LineItem] = (
            final_note.items[idx] if idx < len(final_note.items) else None
        )

        if old_item is None and new_item is not None:
            diffs.append(
                FieldDiffEntry(
                    field=f"items[{row_no}]",
                    location_label=f"第 {row_no} 行 · 新增明细",
                    before=None,
                    after=(
                        f"{new_item.product_name or '-'} | "
                        f"数量 {format_decimal_str(new_item.quantity) or '-'} | "
                        f"单价 {format_decimal_str(new_item.unit_price, money=True) or '-'} | "
                        f"小计 {format_decimal_str(new_item.amount, money=True) or '-'}"
                    ),
                )
            )
            continue

        if old_item is not None and new_item is None:
            diffs.append(
                FieldDiffEntry(
                    field=f"items[{row_no}]",
                    location_label=f"第 {row_no} 行 · 删除明细",
                    before=(
                        f"{old_item.product_name or '-'} | "
                        f"数量 {format_decimal_str(old_item.quantity) or '-'} | "
                        f"单价 {format_decimal_str(old_item.unit_price, money=True) or '-'} | "
                        f"小计 {format_decimal_str(old_item.amount, money=True) or '-'}"
                    ),
                    after=None,
                )
            )
            continue

        assert old_item is not None and new_item is not None
        for sub_field, sub_cn, b_txt, a_txt in (
            ("product_name", "品名", old_item.product_name, new_item.product_name),
            ("unit", "单位", old_item.unit, new_item.unit),
        ):
            if (b_txt or None) != (a_txt or None):
                diffs.append(
                    FieldDiffEntry(
                        field=f"items[{row_no}].{sub_field}",
                        location_label=f"第 {row_no} 行 · {sub_cn}",
                        before=b_txt,
                        after=a_txt,
                    )
                )

        for sub_field, sub_cn, b_dec, a_dec, b_raw, a_raw, is_money in (
            (
                "quantity",
                "数量",
                old_item.quantity,
                new_item.quantity,
                old_item.raw_quantity,
                new_item.raw_quantity,
                False,
            ),
            (
                "unit_price",
                "单价",
                old_item.unit_price,
                new_item.unit_price,
                old_item.raw_unit_price,
                new_item.raw_unit_price,
                True,
            ),
            (
                "amount",
                "小计金额",
                old_item.amount,
                new_item.amount,
                old_item.raw_amount,
                new_item.raw_amount,
                True,
            ),
        ):
            if not _decimals_equal(b_dec, a_dec) or (
                b_dec is None and a_dec is None and (b_raw or None) != (a_raw or None)
            ):
                diffs.append(
                    FieldDiffEntry(
                        field=f"items[{row_no}].{sub_field}",
                        location_label=f"第 {row_no} 行 · {sub_cn}",
                        before=format_decimal_str(b_dec, money=is_money) or b_raw,
                        after=format_decimal_str(a_dec, money=is_money) or a_raw,
                    )
                )

    return diffs


class DocumentRepository:
    """基于标准库 sqlite3 的送货单持久化仓储。"""

    def __init__(self, data_dir: Path | str = DEFAULT_DATA_DIR) -> None:
        self.data_dir = Path(data_dir)
        self.uploads_dir = self.data_dir / "uploads"
        self.db_path = self.data_dir / "reconciliation.db"
        self._write_lock = threading.Lock()
        self.init_storage()

    def init_storage(self) -> None:
        """初始化 data/、data/uploads/ 目录及 SQLite 表与索引。"""
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)

        with self._connect() as conn:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    original_filename TEXT NOT NULL,
                    stored_filename TEXT NOT NULL,
                    image_url TEXT NOT NULL,
                    uploaded_at TEXT NOT NULL,
                    document_date TEXT,
                    supplier_name TEXT,
                    customer_name TEXT,
                    order_no TEXT,
                    total_amount_figures TEXT,
                    total_amount_words TEXT,
                    status TEXT NOT NULL,
                    confirm_status TEXT NOT NULL,
                    is_duplicate INTEGER NOT NULL DEFAULT 0,
                    duplicate_of_id INTEGER,
                    ai_raw_json TEXT NOT NULL,
                    final_data_json TEXT NOT NULL,
                    validation_report_json TEXT NOT NULL,
                    is_manually_edited INTEGER NOT NULL DEFAULT 0,
                    edit_diff_json TEXT NOT NULL DEFAULT '[]',
                    rounds_used INTEGER NOT NULL DEFAULT 1,
                    elapsed_seconds REAL NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_uploaded_at ON documents(uploaded_at DESC);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_document_date ON documents(document_date);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_order_no ON documents(order_no);"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_docs_status ON documents(status, confirm_status);"
            )
            conn.commit()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        try:
            yield conn
        finally:
            conn.close()

    def _find_duplicate_in_conn(
        self,
        conn: sqlite3.Connection,
        note: DeliveryNote,
        exclude_doc_id: Optional[int] = None,
    ) -> Optional[DuplicateMatch]:
        """在现有记录中检测防重单条件 A（同单号）或条件 B（同客户+同单据日期+同金额）。"""
        # 条件 A：order_no 非空且库中已存在相同单号
        if note.order_no and note.order_no.strip():
            order_clean = note.order_no.strip()
            if exclude_doc_id is not None:
                row = conn.execute(
                    """
                    SELECT id, order_no FROM documents
                    WHERE order_no IS NOT NULL
                      AND LOWER(TRIM(order_no)) = LOWER(?)
                      AND id != ?
                    ORDER BY id ASC LIMIT 1
                    """,
                    (order_clean, exclude_doc_id),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT id, order_no FROM documents
                    WHERE order_no IS NOT NULL
                      AND LOWER(TRIM(order_no)) = LOWER(?)
                    ORDER BY id ASC LIMIT 1
                    """,
                    (order_clean,),
                ).fetchone()

            if row is not None:
                dup_id = int(row["id"])
                return DuplicateMatch(
                    duplicate_of_id=dup_id,
                    matched_field="order_no",
                    message=(
                        f"与历史单据 #{dup_id} 的单号「{order_clean}」完全一致，"
                        "请核实是否重复上传。"
                    ),
                )

        # 条件 B：customer_name、document_date、total_amount_figures 均非空且三者一致
        if (
            note.customer_name
            and note.customer_name.strip()
            and note.document_date
            and note.total_amount_figures is not None
        ):
            cust_clean = note.customer_name.strip()
            doc_date = note.document_date.strip()
            params: list[Any] = [cust_clean, doc_date]
            exclude_sql = ""
            if exclude_doc_id is not None:
                exclude_sql = " AND id != ?"
                params.append(exclude_doc_id)

            candidates = conn.execute(
                f"""
                SELECT id, total_amount_figures FROM documents
                WHERE customer_name IS NOT NULL
                  AND TRIM(customer_name) = ?
                  AND document_date = ?
                  AND total_amount_figures IS NOT NULL
                  {exclude_sql}
                ORDER BY id ASC
                """,
                params,
            ).fetchall()

            for cand in candidates:
                cand_amt = safe_parse_db_decimal(cand["total_amount_figures"])
                if cand_amt is not None and cand_amt == note.total_amount_figures:
                    dup_id = int(cand["id"])
                    amt_str = format_decimal_str(note.total_amount_figures, money=True)
                    return DuplicateMatch(
                        duplicate_of_id=dup_id,
                        matched_field="total_amount_figures",
                        message=(
                            f"与历史单据 #{dup_id} 的客户「{cust_clean}」、"
                            f"单据日期「{doc_date}」及合计金额 {amt_str} 完全一致，"
                            "请核实是否重复上传。"
                        ),
                    )

        return None

    def find_duplicate(
        self,
        note: DeliveryNote,
        exclude_doc_id: Optional[int] = None,
    ) -> Optional[DuplicateMatch]:
        """对外只读重单查询（用于 revalidate 实时预览）。"""
        with self._connect() as conn:
            return self._find_duplicate_in_conn(
                conn=conn,
                note=note,
                exclude_doc_id=exclude_doc_id,
            )

    def create_from_pipeline(
        self,
        *,
        original_filename: str,
        stored_filename: str,
        image_url: str,
        final_note: DeliveryNote,
        base_report: ReconciliationReport,
        rounds_used: int,
        elapsed_seconds: float,
        total_tokens: int,
        uploaded_at: Optional[str] = None,
    ) -> DocumentSummaryItem:
        """加写锁执行入库前防重单检测 + 状态自动降级 + 事务写入。"""
        with self._write_lock, self._connect() as conn:
            dup_match = self._find_duplicate_in_conn(conn, final_note, exclude_doc_id=None)
            final_report = apply_duplicate_warning(base_report, dup_match)

            is_duplicate = 1 if dup_match is not None else 0
            duplicate_of_id = dup_match.duplicate_of_id if dup_match is not None else None
            confirm_status = (
                ConfirmStatus.AUTO_PASSED
                if final_report.status == LightStatus.GREEN
                else ConfirmStatus.PENDING
            )

            ts = uploaded_at or now_cn_str()
            note_json = final_note.model_dump_json()
            report_json = final_report.model_dump_json()
            amount_text = format_decimal_str(final_note.total_amount_figures, money=True)

            cursor = conn.execute(
                """
                INSERT INTO documents (
                    original_filename, stored_filename, image_url,
                    uploaded_at, document_date,
                    supplier_name, customer_name, order_no,
                    total_amount_figures, total_amount_words,
                    status, confirm_status,
                    is_duplicate, duplicate_of_id,
                    ai_raw_json, final_data_json, validation_report_json,
                    is_manually_edited, edit_diff_json,
                    rounds_used, elapsed_seconds, total_tokens, updated_at
                ) VALUES (
                    ?, ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?,
                    ?, ?, ?,
                    0, '[]',
                    ?, ?, ?, ?
                )
                """,
                (
                    original_filename,
                    stored_filename,
                    image_url,
                    ts,
                    final_note.document_date,
                    final_note.supplier_name,
                    final_note.customer_name,
                    final_note.order_no,
                    amount_text,
                    final_note.total_amount_words,
                    final_report.status.value,
                    confirm_status.value,
                    is_duplicate,
                    duplicate_of_id,
                    note_json,  # ai_raw_json 落库后永不覆盖
                    note_json,
                    report_json,
                    rounds_used,
                    elapsed_seconds,
                    total_tokens,
                    ts,
                ),
            )
            new_id = int(cursor.lastrowid)
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (new_id,)).fetchone()
            conn.commit()
            assert row is not None
            return self._row_to_summary(row)

    def get_row(self, doc_id: int) -> Optional[sqlite3.Row]:
        with self._connect() as conn:
            return conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()

    def get_detail(self, doc_id: int) -> Optional[DocumentDetailResponse]:
        row = self.get_row(doc_id)
        if row is None:
            return None
        return self._row_to_detail(row)

    def update_document(
        self,
        doc_id: int,
        edited_note: DeliveryNote,
        confirm: bool = False,
    ) -> Optional[DocumentDetailResponse]:
        """更新单据数据、重算核账与防重单、对比 ai_raw_json 生成修改留痕（绝不覆盖 ai_raw_json）。"""
        with self._write_lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()
            if row is None:
                return None

            ai_raw_note = DeliveryNote.model_validate_json(row["ai_raw_json"])
            diffs = compute_edit_diff(ai_raw_note=ai_raw_note, final_note=edited_note)
            is_manually_edited = 1 if len(diffs) > 0 else 0

            base_report = reconcile_delivery_note(edited_note)
            dup_match = self._find_duplicate_in_conn(
                conn=conn,
                note=edited_note,
                exclude_doc_id=doc_id,
            )
            final_report = apply_duplicate_warning(base_report, dup_match)
            is_duplicate = 1 if dup_match is not None else 0
            duplicate_of_id = dup_match.duplicate_of_id if dup_match is not None else None

            if confirm:
                new_confirm_status = ConfirmStatus.CONFIRMED
            else:
                prev_confirm = ConfirmStatus(row["confirm_status"])
                if final_report.status in (LightStatus.RED, LightStatus.YELLOW):
                    new_confirm_status = ConfirmStatus.PENDING
                elif is_manually_edited:
                    # 人工修改后若尚未点击 confirm=True，保持已确认或置为待确认草稿
                    new_confirm_status = (
                        ConfirmStatus.CONFIRMED
                        if prev_confirm == ConfirmStatus.CONFIRMED
                        else ConfirmStatus.PENDING
                    )
                else:
                    new_confirm_status = ConfirmStatus.AUTO_PASSED

            updated_at = now_cn_str()
            amount_text = format_decimal_str(edited_note.total_amount_figures, money=True)
            diff_json = json.dumps(
                [d.model_dump() for d in diffs],
                ensure_ascii=False,
            )

            conn.execute(
                """
                UPDATE documents
                SET document_date = ?,
                    supplier_name = ?,
                    customer_name = ?,
                    order_no = ?,
                    total_amount_figures = ?,
                    total_amount_words = ?,
                    status = ?,
                    confirm_status = ?,
                    is_duplicate = ?,
                    duplicate_of_id = ?,
                    final_data_json = ?,
                    validation_report_json = ?,
                    is_manually_edited = ?,
                    edit_diff_json = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (
                    edited_note.document_date,
                    edited_note.supplier_name,
                    edited_note.customer_name,
                    edited_note.order_no,
                    amount_text,
                    edited_note.total_amount_words,
                    final_report.status.value,
                    new_confirm_status.value,
                    is_duplicate,
                    duplicate_of_id,
                    edited_note.model_dump_json(),
                    final_report.model_dump_json(),
                    is_manually_edited,
                    diff_json,
                    updated_at,
                    doc_id,
                ),
            )
            updated_row = conn.execute(
                "SELECT * FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
            conn.commit()
            assert updated_row is not None
            return self._row_to_detail(updated_row)

    def delete_document(self, doc_id: int) -> Optional[str]:
        """删除单据记录并返回 stored_filename 以便调用方清理磁盘图片；不存在返回 None。"""
        with self._write_lock, self._connect() as conn:
            row = conn.execute(
                "SELECT stored_filename FROM documents WHERE id = ?", (doc_id,)
            ).fetchone()
            if row is None:
                return None
            stored_filename = str(row["stored_filename"])
            conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
            conn.commit()

        file_path = self.uploads_dir / stored_filename
        if file_path.is_file():
            try:
                file_path.unlink()
            except OSError:
                pass
        return stored_filename

    def _query_filtered_rows(
        self,
        *,
        date_field: DateFilterField = DateFilterField.uploaded_at,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        status: Optional[LightStatus] = None,
        confirm_status: Optional[ConfirmStatus] = None,
        keyword: Optional[str] = None,
        only_confirmed: bool = False,
    ) -> list[sqlite3.Row]:
        where_clauses: list[str] = []
        params: list[Any] = []

        if date_field == DateFilterField.uploaded_at:
            if start_date:
                where_clauses.append("substr(uploaded_at, 1, 10) >= ?")
                params.append(start_date)
            if end_date:
                where_clauses.append("substr(uploaded_at, 1, 10) <= ?")
                params.append(end_date)
        else:
            if start_date or end_date:
                where_clauses.append("document_date IS NOT NULL AND document_date != ''")
            if start_date:
                where_clauses.append("document_date >= ?")
                params.append(start_date)
            if end_date:
                where_clauses.append("document_date <= ?")
                params.append(end_date)

        if status is not None:
            where_clauses.append("status = ?")
            params.append(status.value)

        if confirm_status is not None:
            where_clauses.append("confirm_status = ?")
            params.append(confirm_status.value)

        if only_confirmed:
            where_clauses.append("confirm_status IN ('AUTO_PASSED', 'CONFIRMED')")

        if keyword and keyword.strip():
            kw_like = f"%{keyword.strip()}%"
            where_clauses.append(
                "("
                "COALESCE(customer_name, '') LIKE ? OR "
                "COALESCE(supplier_name, '') LIKE ? OR "
                "COALESCE(order_no, '') LIKE ? OR "
                "COALESCE(original_filename, '') LIKE ?"
                ")"
            )
            params.extend([kw_like, kw_like, kw_like, kw_like])

        where_sql = (" WHERE " + " AND ".join(where_clauses)) if where_clauses else ""
        sql = f"SELECT * FROM documents{where_sql} ORDER BY uploaded_at DESC, id DESC"

        with self._connect() as conn:
            return conn.execute(sql, params).fetchall()

    def list_documents(
        self,
        *,
        date_field: DateFilterField = DateFilterField.uploaded_at,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        status: Optional[LightStatus] = None,
        confirm_status: Optional[ConfirmStatus] = None,
        keyword: Optional[str] = None,
    ) -> DocumentListResponse:
        """执行组合筛选并使用 Decimal 精确计算顶部统计看板。"""
        rows = self._query_filtered_rows(
            date_field=date_field,
            start_date=start_date,
            end_date=end_date,
            status=status,
            confirm_status=confirm_status,
            keyword=keyword,
            only_confirmed=False,
        )

        items = [self._row_to_summary(r) for r in rows]

        green_count = 0
        yellow_count = 0
        red_count = 0
        pending_count = 0
        confirmed_total = Decimal("0.00")
        all_total = Decimal("0.00")

        for item in items:
            if item.status == LightStatus.GREEN:
                green_count += 1
            elif item.status == LightStatus.YELLOW:
                yellow_count += 1
            elif item.status == LightStatus.RED:
                red_count += 1

            if item.confirm_status == ConfirmStatus.PENDING:
                pending_count += 1

            if item.total_amount_figures is not None:
                all_total += item.total_amount_figures
                if item.confirm_status in (
                    ConfirmStatus.AUTO_PASSED,
                    ConfirmStatus.CONFIRMED,
                ):
                    confirmed_total += item.total_amount_figures

        summary = DocumentFilterSummary(
            total_count=len(items),
            green_count=green_count,
            yellow_count=yellow_count,
            red_count=red_count,
            pending_count=pending_count,
            confirmed_total_amount=confirmed_total.quantize(QUANTIZE_TWO),
            all_total_amount=all_total.quantize(QUANTIZE_TWO),
        )
        return DocumentListResponse(summary=summary, items=items)

    def list_details_for_export(
        self,
        *,
        date_field: DateFilterField = DateFilterField.uploaded_at,
        start_date: Optional[str] = None,
        end_date: Optional[str] = None,
        status: Optional[LightStatus] = None,
        confirm_status: Optional[ConfirmStatus] = None,
        keyword: Optional[str] = None,
        only_confirmed: bool = False,
    ) -> list[DocumentDetailResponse]:
        """按与列表完全一致的筛选参数（外加 only_confirmed）查询完整单据供 Excel 导出。"""
        rows = self._query_filtered_rows(
            date_field=date_field,
            start_date=start_date,
            end_date=end_date,
            status=status,
            confirm_status=confirm_status,
            keyword=keyword,
            only_confirmed=only_confirmed,
        )
        return [self._row_to_detail(r) for r in rows]

    @staticmethod
    def _row_to_summary(row: sqlite3.Row) -> DocumentSummaryItem:
        report = ReconciliationReport.model_validate_json(row["validation_report_json"])
        all_issues = report.issues
        seen_titles: list[str] = []
        for iss in all_issues:
            if iss.title not in seen_titles:
                seen_titles.append(iss.title)

        return DocumentSummaryItem(
            id=int(row["id"]),
            original_filename=row["original_filename"],
            stored_filename=row["stored_filename"],
            image_url=row["image_url"],
            uploaded_at=row["uploaded_at"],
            updated_at=row["updated_at"],
            document_date=row["document_date"],
            supplier_name=row["supplier_name"],
            customer_name=row["customer_name"],
            order_no=row["order_no"],
            total_amount_figures=safe_parse_db_decimal(row["total_amount_figures"]),
            total_amount_words=row["total_amount_words"],
            status=LightStatus(row["status"]),
            confirm_status=ConfirmStatus(row["confirm_status"]),
            is_duplicate=bool(row["is_duplicate"]),
            duplicate_of_id=row["duplicate_of_id"],
            is_manually_edited=bool(row["is_manually_edited"]),
            rounds_used=int(row["rounds_used"]),
            elapsed_seconds=float(row["elapsed_seconds"]),
            total_tokens=int(row["total_tokens"]),
            issue_count=len(all_issues),
            issue_titles=seen_titles,
            issues=all_issues,
        )

    @staticmethod
    def _row_to_detail(row: sqlite3.Row) -> DocumentDetailResponse:
        ai_raw_data = DeliveryNote.model_validate_json(row["ai_raw_json"])
        final_data = DeliveryNote.model_validate_json(row["final_data_json"])
        report = ReconciliationReport.model_validate_json(row["validation_report_json"])
        raw_diffs = json.loads(row["edit_diff_json"] or "[]")
        edit_diff = [FieldDiffEntry.model_validate(d) for d in raw_diffs]

        return DocumentDetailResponse(
            id=int(row["id"]),
            original_filename=row["original_filename"],
            stored_filename=row["stored_filename"],
            image_url=row["image_url"],
            uploaded_at=row["uploaded_at"],
            updated_at=row["updated_at"],
            document_date=row["document_date"],
            supplier_name=row["supplier_name"],
            customer_name=row["customer_name"],
            order_no=row["order_no"],
            total_amount_figures=safe_parse_db_decimal(row["total_amount_figures"]),
            total_amount_words=row["total_amount_words"],
            status=LightStatus(row["status"]),
            confirm_status=ConfirmStatus(row["confirm_status"]),
            is_duplicate=bool(row["is_duplicate"]),
            duplicate_of_id=row["duplicate_of_id"],
            is_manually_edited=bool(row["is_manually_edited"]),
            ai_raw_data=ai_raw_data,
            final_data=final_data,
            validation_report=report,
            edit_diff=edit_diff,
            rounds_used=int(row["rounds_used"]),
            elapsed_seconds=float(row["elapsed_seconds"]),
            total_tokens=int(row["total_tokens"]),
        )
