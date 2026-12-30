"""第 2 阶段 FastAPI 请求与响应数据模型（严格使用 Decimal 做金额表达）。"""

from __future__ import annotations

from decimal import Decimal
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field, model_validator

from app.models import (
    DeliveryNote,
    ExtractedDeliveryNote,
    ExtractedLineItem,
    LightStatus,
    ReconciliationReport,
    ValidationIssue,
    VisualRiskItem,
)


class ConfirmStatus(str, Enum):
    """单据人工复核/入账确认状态。"""

    AUTO_PASSED = "AUTO_PASSED"  # 绿灯自动放行
    PENDING = "PENDING"  # 红黄灯（含疑似重单）待人工复核
    CONFIRMED = "CONFIRMED"  # 人工已确认入账


class DateFilterField(str, Enum):
    """双日期查账筛选维度。"""

    uploaded_at = "uploaded_at"
    document_date = "document_date"


def _to_raw_numeric_str(value: Optional[Decimal | str | int]) -> Optional[str]:
    """将请求中的数值或字符串无损转为十进制字符串（禁止 float）。"""
    if value is None:
        return None
    if isinstance(value, float):
        raise ValueError("金额与数量字段禁止传入 float，请使用十进制字符串或精确数值。")
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, bool):
        raise ValueError("金额与数量字段不能为布尔值。")
    if isinstance(value, int):
        return str(value)
    return str(value)


class EditableLineItemInput(BaseModel):
    """前端/接口提交的单行明细编辑数据。"""

    product_name: Optional[str] = None
    unit: Optional[str] = None
    quantity: Optional[Decimal | str] = None
    unit_price: Optional[Decimal | str] = None
    amount: Optional[Decimal | str] = None


class EditableDeliveryNoteInput(BaseModel):
    """用于实时重算核账（revalidate）与保存修改（PUT）的单据表单数据。"""

    supplier_name: Optional[str] = None
    customer_name: Optional[str] = None
    document_date: Optional[str] = None
    order_no: Optional[str] = None
    items: list[EditableLineItemInput] = Field(default_factory=list)
    total_amount_words: Optional[str] = None
    total_amount_figures: Optional[Decimal | str] = None
    visual_risks: Optional[list[VisualRiskItem]] = Field(
        default=None,
        description="可选；若未传（null），默认保留该单据原有的视觉风险标记。",
    )

    def to_delivery_note(
        self,
        fallback_visual_risks: Optional[list[VisualRiskItem]] = None,
    ) -> DeliveryNote:
        """复用第 1 阶段标准化逻辑，转换为全 Decimal 的 DeliveryNote 对象。"""
        effective_risks = (
            self.visual_risks
            if self.visual_risks is not None
            else (fallback_visual_risks or [])
        )
        extracted = ExtractedDeliveryNote(
            supplier_name=self.supplier_name,
            customer_name=self.customer_name,
            document_date=self.document_date,
            order_no=self.order_no,
            items=[
                ExtractedLineItem(
                    product_name=item.product_name,
                    unit=item.unit,
                    quantity=_to_raw_numeric_str(item.quantity),
                    unit_price=_to_raw_numeric_str(item.unit_price),
                    amount=_to_raw_numeric_str(item.amount),
                )
                for item in self.items
            ],
            total_amount_words=self.total_amount_words,
            total_amount_figures=_to_raw_numeric_str(self.total_amount_figures),
            visual_risks=effective_risks,
        )
        return DeliveryNote.from_extracted(extracted)


class DocumentUpdateRequest(EditableDeliveryNoteInput):
    """PUT /api/documents/{doc_id} 请求体：包含编辑后的单据数据及是否确认入账。"""

    confirm: bool = Field(
        default=False,
        description="是否人工确认入账；为 true 时将 confirm_status 置为 CONFIRMED。",
    )

    @model_validator(mode="before")
    @classmethod
    def _unwrap_nested_payload(cls, data: Any) -> Any:
        """兼容扁平表单结构与 {'data': {...}, 'confirm': true} 嵌套结构。"""
        if isinstance(data, dict):
            for nested_key in ("data", "final_data", "note"):
                nested = data.get(nested_key)
                if isinstance(nested, dict):
                    merged = dict(nested)
                    if "confirm" in data:
                        merged["confirm"] = data["confirm"]
                    return merged
        return data


class FieldDiffEntry(BaseModel):
    """人工修改留痕单条对比记录（与 AI 原始提取结果对比）。"""

    field: str
    location_label: str
    before: Optional[str] = None
    after: Optional[str] = None


class DocumentSummaryItem(BaseModel):
    """列表页与上传返回的单据摘要结构。"""

    id: int
    original_filename: str
    stored_filename: str
    image_url: str
    uploaded_at: str
    updated_at: str
    document_date: Optional[str] = None
    supplier_name: Optional[str] = None
    customer_name: Optional[str] = None
    order_no: Optional[str] = None
    total_amount_figures: Optional[Decimal] = None
    total_amount_words: Optional[str] = None
    status: LightStatus
    confirm_status: ConfirmStatus
    is_duplicate: bool
    duplicate_of_id: Optional[int] = None
    is_manually_edited: bool
    rounds_used: int
    elapsed_seconds: float
    total_tokens: int
    issue_count: int = 0
    issue_titles: list[str] = Field(default_factory=list)
    issues: list[ValidationIssue] = Field(default_factory=list)


class DocumentFilterSummary(BaseModel):
    """列表查询顶部看板汇总指标（金额全部由 Decimal 精确累加）。"""

    total_count: int = 0
    green_count: int = 0
    yellow_count: int = 0
    red_count: int = 0
    pending_count: int = 0
    confirmed_total_amount: Decimal = Decimal("0.00")
    all_total_amount: Decimal = Decimal("0.00")


class DocumentListResponse(BaseModel):
    """GET /api/documents 响应结构。"""

    summary: DocumentFilterSummary
    items: list[DocumentSummaryItem]


class DocumentDetailResponse(BaseModel):
    """GET /api/documents/{doc_id} 完整单据详情响应。"""

    id: int
    original_filename: str
    stored_filename: str
    image_url: str
    uploaded_at: str
    updated_at: str
    document_date: Optional[str] = None
    supplier_name: Optional[str] = None
    customer_name: Optional[str] = None
    order_no: Optional[str] = None
    total_amount_figures: Optional[Decimal] = None
    total_amount_words: Optional[str] = None
    status: LightStatus
    confirm_status: ConfirmStatus
    is_duplicate: bool
    duplicate_of_id: Optional[int] = None
    is_manually_edited: bool
    ai_raw_data: DeliveryNote
    final_data: DeliveryNote
    validation_report: ReconciliationReport
    edit_diff: list[FieldDiffEntry] = Field(default_factory=list)
    rounds_used: int
    elapsed_seconds: float
    total_tokens: int


class RevalidateResponse(BaseModel):
    """POST /api/documents/{doc_id}/revalidate 实时核账预览响应（不落库）。"""

    doc_id: int
    is_duplicate: bool
    duplicate_of_id: Optional[int] = None
    normalized_data: DeliveryNote
    validation_report: ReconciliationReport


class UploadItemResult(BaseModel):
    """批量上传中单张图片的处理结果。"""

    original_filename: str
    success: bool
    document: Optional[DocumentSummaryItem] = None
    error_code: Optional[str] = None
    message: str


class UploadBatchResponse(BaseModel):
    """POST /api/documents/upload 批量上传响应。"""

    total_count: int
    success_count: int
    failed_count: int
    results: list[UploadItemResult]


class DeleteDocumentResponse(BaseModel):
    """DELETE /api/documents/{doc_id} 删除结果响应。"""

    deleted_id: int
    message: str
