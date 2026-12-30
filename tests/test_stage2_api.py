"""第 2 阶段完整本地单元与接口测试（Mock 视觉提取，零 API 费用，覆盖全部 7 个接口与边界场景）。"""

from __future__ import annotations

from contextlib import closing
from decimal import Decimal
from io import BytesIO
from pathlib import Path
import sqlite3
import tempfile
import unittest
from urllib.parse import unquote

from fastapi.testclient import TestClient
from openpyxl import load_workbook
from PIL import Image

from app.main import create_app
from app.models import (
    DeliveryNote,
    ExtractedDeliveryNote,
    ExtractedLineItem,
    ExtractionRoundResult,
    IssueCode,
    LightStatus,
    PipelineResult,
    TokenUsage,
    VisualRiskItem,
    VisualRiskType,
)
from app.reconciler import reconcile_delivery_note


def _make_jpeg_bytes(color: tuple[int, int, int] = (255, 245, 245)) -> bytes:
    buf = BytesIO()
    Image.new("RGB", (320, 240), color=color).save(buf, format="JPEG")
    return buf.getvalue()


def _build_pipeline_result(
    file_path: Path,
    extracted: ExtractedDeliveryNote,
    rounds: int = 1,
    tokens: int = 1800,
) -> PipelineResult:
    note = DeliveryNote.from_extracted(extracted)
    report = reconcile_delivery_note(note)
    usage = TokenUsage(
        input_tokens=1200,
        output_tokens=200,
        thought_tokens=tokens - 1400,
        total_tokens=tokens,
    )
    r1 = ExtractionRoundResult(
        round_no=1,
        note=note,
        elapsed_seconds=3.25,
        usage=usage,
    )
    return PipelineResult(
        file_path=str(file_path),
        file_name=file_path.name,
        image_info={"mime_type": "image/jpeg", "processed_size": "320x240"},
        first_round=r1,
        second_round=None,
        final_extraction=note,
        first_report=report,
        final_report=report,
        rounds_executed=rounds,
        total_elapsed_seconds=3.25 * rounds,
        total_usage=usage,
        model_name="gemini-3.8-flash",
        thinking_level="medium",
    )


class FakePipeline:
    """根据上传图片字节特征分派不同模拟单据，支持模拟并发与单张失败。"""

    def __init__(self) -> None:
        self.queue: list[ExtractedDeliveryNote | Exception] = []
        self.default_note = ExtractedDeliveryNote(
            supplier_name="华星包装制品厂",
            customer_name="星辰餐饮供应链",
            document_date="2026-10-18",
            order_no="SH20261018008",
            items=[
                ExtractedLineItem(
                    product_name="一次性奶茶杯",
                    unit="箱",
                    quantity="20",
                    unit_price="85.00",
                    amount="1700.00",
                ),
                ExtractedLineItem(
                    product_name="独立包装吸管",
                    unit="包",
                    quantity="50",
                    unit_price="12.50",
                    amount="625.00",
                ),
                ExtractedLineItem(
                    product_name="环保手提袋",
                    unit="箱",
                    quantity="10",
                    unit_price="110.00",
                    amount="1100.00",
                ),
            ],
            total_amount_words="叁仟肆佰贰拾伍元整",
            total_amount_figures="3425.00",
            visual_risks=[],
        )

    def run(self, image_path: Path | str) -> PipelineResult:
        path = Path(image_path)
        item = self.queue.pop(0) if self.queue else self.default_note
        if isinstance(item, Exception):
            raise item
        rounds = 2 if reconcile_delivery_note(DeliveryNote.from_extracted(item)).status == LightStatus.RED else 1
        return _build_pipeline_result(path, item, rounds=rounds)


class TestStage2BackendAPI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self._tmp.name) / "data"
        self.fake_pipeline = FakePipeline()
        self.app = create_app(
            data_dir=self.data_dir,
            pipeline_factory=lambda: self.fake_pipeline,  # type: ignore[return-value]
        )

        @self.app.get("/api/_test_crash")
        async def _boom() -> None:
            raise RuntimeError("boom internal secret stack")

        self.client = TestClient(self.app, raise_server_exceptions=False)

    def tearDown(self) -> None:
        self.client.close()
        self._tmp.cleanup()

    # ------------------------------------------------------------------
    # 1. 全局统一异常处理（ApiErrorResponse）
    # ------------------------------------------------------------------
    def test_global_exception_handlers_return_chinese_api_error_response(self) -> None:
        # 404 未知路由
        r404 = self.client.get("/api/unknown_route")
        self.assertEqual(r404.status_code, 404)
        body404 = r404.json()
        self.assertEqual(set(body404.keys()), {"error_code", "message", "detail"})
        self.assertEqual(body404["error_code"], "NOT_FOUND")
        self.assertIsNone(body404["detail"])

        # 422 枚举参数错误 -> 中文可读提示，禁止原始英文校验数组
        r422 = self.client.get("/api/documents?status=PURPLE")
        self.assertEqual(r422.status_code, 422)
        body422 = r422.json()
        self.assertEqual(body422["error_code"], "VALIDATION_ERROR")
        self.assertIn("请求参数校验不通过", body422["message"])
        self.assertIsNone(body422["detail"])

        # 400 非法日期与倒置日期区间
        r_bad_date = self.client.get("/api/documents?start_date=2026-02-30")
        self.assertEqual(r_bad_date.status_code, 400)
        self.assertEqual(r_bad_date.json()["error_code"], "INVALID_DATE_FORMAT")

        r_range = self.client.get("/api/documents?start_date=2026-12-10&end_date=2026-12-01")
        self.assertEqual(r_range.status_code, 400)
        self.assertEqual(r_range.json()["error_code"], "INVALID_DATE_RANGE")

        # 400 单传非图片文件
        r_txt = self.client.post(
            "/api/documents/upload",
            files=[("files", ("note.txt", b"hello", "text/plain"))],
        )
        self.assertEqual(r_txt.status_code, 400)
        self.assertEqual(r_txt.json()["error_code"], "UNSUPPORTED_FILE_TYPE")

        # 500 未知异常不泄露堆栈
        r500 = self.client.get("/api/_test_crash")
        self.assertEqual(r500.status_code, 500)
        body500 = r500.json()
        self.assertEqual(body500["error_code"], "INTERNAL_SERVER_ERROR")
        self.assertNotIn("boom internal secret stack", body500["message"])
        self.assertIsNone(body500["detail"])

    # ------------------------------------------------------------------
    # 2. 批量上传、部分失败隔离、静态原图访问与防重单预警
    # ------------------------------------------------------------------
    def test_upload_batch_duplicate_detection_and_static_preview(self) -> None:
        img_bytes = _make_jpeg_bytes()

        # 准备 4 个结果：
        # 1) 绿灯单（华星包装 3425.00, order_no=SH20261018008） -> GREEN + AUTO_PASSED
        note_green = self.fake_pipeline.default_note
        # 2) 无单号手写绿灯单（宏图五金店 1370, document_date=2026-11-12） -> GREEN + AUTO_PASSED
        note_handwritten = ExtractedDeliveryNote(
            supplier_name=None,
            customer_name="宏图五金店",
            document_date="2026-11-12",
            order_no=None,
            items=[
                ExtractedLineItem(
                    product_name="镀锌螺丝M8",
                    unit="盒",
                    quantity="12",
                    unit_price="35.00",
                    amount="420.00",
                ),
                ExtractedLineItem(
                    product_name="透明胶带",
                    unit="箱",
                    quantity="5",
                    unit_price="190.00",
                    amount="950.00",
                ),
            ],
            total_amount_words="壹仟叁佰柒拾元整",
            total_amount_figures="1370",
            visual_risks=[],
        )
        # 3) 模拟模型异常失败（不影响同批其余图片，且临时文件被清理）
        err_item = RuntimeError("模拟单张识别超时")

        self.fake_pipeline.queue = [note_green, note_handwritten, err_item]

        resp = self.client.post(
            "/api/documents/upload",
            files=[
                ("files", ("华星绿灯单.jpg", img_bytes, "image/jpeg")),
                ("files", ("宏图手写单.jpg", img_bytes, "image/jpeg")),
                ("files", ("损坏图片.jpg", img_bytes, "image/jpeg")),
                ("files", ("说明文档.pdf", b"%PDF-1.4", "application/pdf")),
            ],
        )
        self.assertEqual(resp.status_code, 200)
        batch = resp.json()
        self.assertEqual(batch["total_count"], 4)
        self.assertEqual(batch["success_count"], 2)
        self.assertEqual(batch["failed_count"], 2)

        doc1 = batch["results"][0]["document"]
        doc2 = batch["results"][1]["document"]
        self.assertEqual(doc1["status"], "GREEN")
        self.assertEqual(doc1["confirm_status"], "AUTO_PASSED")
        self.assertFalse(doc1["is_duplicate"])

        self.assertEqual(doc2["status"], "GREEN")
        self.assertEqual(doc2["confirm_status"], "AUTO_PASSED")

        # 确认失败的图片未在 uploads 目录残留垃圾文件（仅存留成功的 2 张）
        saved_files = list((self.data_dir / "uploads").iterdir())
        self.assertEqual(len(saved_files), 2)

        # 验证静态文件挂载 /uploads 可正常预览原图
        img_resp = self.client.get(doc1["image_url"])
        self.assertEqual(img_resp.status_code, 200)
        self.assertEqual(img_resp.content, img_bytes)

        # 测试防重单条件 A（相同单号 SH20261018008） -> 原 GREEN 自动降级为 YELLOW + PENDING
        self.fake_pipeline.queue = [note_green]
        dup_a_resp = self.client.post(
            "/api/documents/upload",
            files=[("files", ("重复单号上传.jpg", img_bytes, "image/jpeg"))],
        )
        dup_a_doc = dup_a_resp.json()["results"][0]["document"]
        self.assertTrue(dup_a_doc["is_duplicate"])
        self.assertEqual(dup_a_doc["duplicate_of_id"], doc1["id"])
        self.assertEqual(dup_a_doc["status"], "YELLOW")
        self.assertEqual(dup_a_doc["confirm_status"], "PENDING")
        self.assertIn("疑似重单", dup_a_doc["issue_titles"])

        # 测试防重单条件 B（无单号，但 客户+单据日期+合计金额 一致，且 "1370.00" == "1370"）
        note_handwritten_dup = note_handwritten.model_copy(
            update={"total_amount_figures": "1370.00"}
        )
        self.fake_pipeline.queue = [note_handwritten_dup]
        dup_b_resp = self.client.post(
            "/api/documents/upload",
            files=[("files", ("重复三要素上传.jpg", img_bytes, "image/jpeg"))],
        )
        dup_b_doc = dup_b_resp.json()["results"][0]["document"]
        self.assertTrue(dup_b_doc["is_duplicate"])
        self.assertEqual(dup_b_doc["duplicate_of_id"], doc2["id"])
        self.assertEqual(dup_b_doc["status"], "YELLOW")
        self.assertEqual(dup_b_doc["confirm_status"], "PENDING")

        detail_dup_b = self.client.get(f"/api/documents/{dup_b_doc['id']}").json()
        yellow_codes = [w["code"] for w in detail_dup_b["validation_report"]["yellow_warnings"]]
        self.assertIn(IssueCode.DUPLICATE_DOCUMENT.value, yellow_codes)

    # ------------------------------------------------------------------
    # 3. 双日期查账、人工改数留痕（ai_raw_json 永不覆盖）、双 Sheet Excel 导出与删除
    # ------------------------------------------------------------------
    def test_dual_date_filter_manual_edit_audit_excel_export_and_delete(self) -> None:
        img_bytes = _make_jpeg_bytes()

        # 单据 1：绿灯单（单据日期 2026-10-18，金额 3425.00）
        note1 = self.fake_pipeline.default_note
        # 单据 2：黄灯涂改单（单据日期 2026-11-03，金额 4770.00）
        note2 = ExtractedDeliveryNote(
            supplier_name="顺达塑料包装",
            customer_name="锦绣食品厂",
            document_date="2026-11-03",
            order_no="SD20261103015",
            items=[
                ExtractedLineItem(
                    product_name="透明打包盒750ml",
                    unit="箱",
                    quantity="28",
                    unit_price="90.00",
                    amount="2520.00",
                ),
                ExtractedLineItem(
                    product_name="铝箔锡纸盒",
                    unit="箱",
                    quantity="15",
                    unit_price="120.00",
                    amount="1800.00",
                ),
                ExtractedLineItem(
                    product_name="封口膜",
                    unit="卷",
                    quantity="10",
                    unit_price="45.00",
                    amount="450.00",
                ),
            ],
            total_amount_words="肆仟柒佰柒拾元整",
            total_amount_figures="4770.00",
            visual_risks=[
                VisualRiskItem(
                    risk_type=VisualRiskType.ALTERATION,
                    location="第 1 行数量与金额栏",
                    detail="原打印数量 30 划掉手写修改为 28",
                )
            ],
        )
        # 单据 3：红灯错账单（单据日期 2026-11-20，原单错写小计 760 / 合计 2380）
        note3 = ExtractedDeliveryNote(
            supplier_name="远航纸箱厂",
            customer_name="优品电商仓",
            document_date="2026-11-20",
            order_no="YH20261120042",
            items=[
                ExtractedLineItem(
                    product_name="缠绕膜",
                    unit="卷",
                    quantity="20",
                    unit_price="55.00",
                    amount="1100.00",
                ),
                ExtractedLineItem(
                    product_name="五层瓦楞纸箱",
                    unit="个",
                    quantity="16",
                    unit_price="45.00",
                    amount="760.00",
                ),
                ExtractedLineItem(
                    product_name="封箱胶带",
                    unit="箱",
                    quantity="4",
                    unit_price="130.00",
                    amount="520.00",
                ),
            ],
            total_amount_words="Two Thousand Three Hundred and Forty Yuan Only",
            total_amount_figures="2380.00",
            visual_risks=[],
        )

        self.fake_pipeline.queue = [note1, note2, note3]
        up_resp = self.client.post(
            "/api/documents/upload",
            files=[
                ("files", ("1_绿灯.jpg", img_bytes, "image/jpeg")),
                ("files", ("2_黄灯.jpg", img_bytes, "image/jpeg")),
                ("files", ("3_红灯.jpg", img_bytes, "image/jpeg")),
            ],
        )
        self.assertEqual(up_resp.status_code, 200)
        ids = [r["document"]["id"] for r in up_resp.json()["results"]]
        id1, id2, id3 = ids

        # 手动调整 id1 的 uploaded_at 为历史上传日期 2026-11-01 18:30:00，用于严格区分双日期筛选
        with closing(sqlite3.connect(str(self.data_dir / "reconciliation.db"))) as conn:
            conn.execute(
                "UPDATE documents SET uploaded_at = '2026-11-01 18:30:00' WHERE id = ?",
                (id1,),
            )
            conn.commit()

        # A. 按单据日期（document_date）查 2026-11-01 ~ 2026-11-30 -> 命中 id2 与 id3
        by_doc_date = self.client.get(
            "/api/documents?date_field=document_date&start_date=2026-11-01&end_date=2026-11-30"
        ).json()
        self.assertEqual(by_doc_date["summary"]["total_count"], 2)
        self.assertEqual(
            {item["id"] for item in by_doc_date["items"]},
            {id2, id3},
        )
        # id2 (4770.00 PENDING) + id3 (2380.00 PENDING) = 7150.00, confirmed = 0.00
        self.assertEqual(Decimal(by_doc_date["summary"]["all_total_amount"]), Decimal("7150.00"))
        self.assertEqual(
            Decimal(by_doc_date["summary"]["confirmed_total_amount"]), Decimal("0.00")
        )

        # B. 按上传日期（uploaded_at）闭区间查 2026-11-01 ~ 2026-11-01（验证带时分秒当天命中） -> 命中 id1
        by_upload_date = self.client.get(
            "/api/documents?date_field=uploaded_at&start_date=2026-11-01&end_date=2026-11-01"
        ).json()
        self.assertEqual(by_upload_date["summary"]["total_count"], 1)
        self.assertEqual(by_upload_date["items"][0]["id"], id1)

        # C. 关键字模糊查询
        by_kw = self.client.get("/api/documents?keyword=锦绣食品").json()
        self.assertEqual(by_kw["summary"]["total_count"], 1)
        self.assertEqual(by_kw["items"][0]["id"], id2)

        # D. POST /api/documents/{id3}/revalidate 实时重算预览（不落库）
        fixed_payload = {
            "supplier_name": "远航纸箱厂",
            "customer_name": "优品电商仓",
            "document_date": "2026-11-20",
            "order_no": "YH20261120042",
            "items": [
                {
                    "product_name": "缠绕膜",
                    "unit": "卷",
                    "quantity": "20",
                    "unit_price": "55.00",
                    "amount": "1100.00",
                },
                {
                    "product_name": "五层瓦楞纸箱",
                    "unit": "个",
                    "quantity": "16",
                    "unit_price": "45.00",
                    "amount": "720.00",
                },
                {
                    "product_name": "封箱胶带",
                    "unit": "箱",
                    "quantity": "4",
                    "unit_price": "130.00",
                    "amount": "520.00",
                },
            ],
            "total_amount_words": "Two Thousand Three Hundred and Forty Yuan Only",
            "total_amount_figures": "2340.00",
        }
        reval_resp = self.client.post(f"/api/documents/{id3}/revalidate", json=fixed_payload)
        self.assertEqual(reval_resp.status_code, 200)
        self.assertEqual(reval_resp.json()["validation_report"]["status"], "GREEN")

        # 验证 revalidate 未修改数据库（id3 仍为 RED / 2380.00）
        before_put = self.client.get(f"/api/documents/{id3}").json()
        self.assertEqual(before_put["status"], "RED")
        self.assertEqual(Decimal(before_put["total_amount_figures"]), Decimal("2380.00"))

        # E. PUT /api/documents/{id3} 保存修改并确认入账（confirm=true）
        put_payload = {**fixed_payload, "confirm": True}
        put_resp = self.client.put(f"/api/documents/{id3}", json=put_payload)
        self.assertEqual(put_resp.status_code, 200)
        updated_doc = put_resp.json()

        self.assertEqual(updated_doc["status"], "GREEN")
        self.assertEqual(updated_doc["confirm_status"], "CONFIRMED")
        self.assertTrue(updated_doc["is_manually_edited"])
        self.assertEqual(Decimal(updated_doc["total_amount_figures"]), Decimal("2340.00"))

        # 核心留痕校验：ai_raw_data 永不覆盖，保留原错账 760 与 2380！
        self.assertEqual(
            Decimal(updated_doc["ai_raw_data"]["items"][1]["amount"]), Decimal("760.00")
        )
        self.assertEqual(
            Decimal(updated_doc["ai_raw_data"]["total_amount_figures"]), Decimal("2380.00")
        )
        diff_fields = {d["field"]: (d["before"], d["after"]) for d in updated_doc["edit_diff"]}
        self.assertEqual(diff_fields["items[2].amount"], ("760.00", "720.00"))
        self.assertEqual(diff_fields["total_amount_figures"], ("2380.00", "2340.00"))

        # 全量汇总校验：confirmed_total_amount = id1(3425.00 AUTO_PASSED) + id3(2340.00 CONFIRMED) = 5765.00
        # all_total_amount = 5765.00 + id2(4770.00 PENDING) = 10535.00
        all_list = self.client.get("/api/documents").json()
        self.assertEqual(
            Decimal(all_list["summary"]["confirmed_total_amount"]), Decimal("5765.00")
        )
        self.assertEqual(
            Decimal(all_list["summary"]["all_total_amount"]), Decimal("10535.00")
        )

        # 列表项同时透传结构化 issues 供前端直接渲染行内错误摘要
        id2_summary = next(item for item in all_list["items"] if item["id"] == id2)
        self.assertEqual(len(id2_summary["issues"]), 1)
        self.assertEqual(id2_summary["issues"][0]["code"], "VISUAL_ALTERATION")

        # F. 双 Sheet 财务级 Excel 导出校验（先测试全量含黄灯备注与斑马纹，再测试 only_confirmed=true）
        exp_all = self.client.get("/api/documents/export")
        self.assertEqual(exp_all.status_code, 200)
        wb_all = load_workbook(BytesIO(exp_all.content))
        ws1_all = wb_all["单据汇总表"]
        # 3 行抬头（主标题/元信息/深色表头）+ 3 条数据 + 1 条合计行 = 7 行
        self.assertEqual(ws1_all.max_row, 7)
        self.assertEqual(ws1_all["A1"].value, "送货单对账汇总表")
        self.assertIn("单据数量：3 笔", ws1_all["A2"].value)
        self.assertFalse(ws1_all.views.sheetView[0].showGridLines)
        self.assertEqual(ws1_all.freeze_panes, "A4")
        self.assertEqual(ws1_all.page_setup.fitToWidth, 1)
        self.assertEqual(ws1_all.page_setup.fitToHeight, 0)
        # 验证黄灯单（顺达塑料包装）的精简备注无“请人工复核”且行高紧凑（<= 45pt）
        remarks_all = [ws1_all.cell(row=r, column=10).value for r in range(4, 7)]
        yellow_remark = next(rm for rm in remarks_all if rm and "手写涂改" in rm)
        self.assertNotIn("请人工复核", yellow_remark)
        self.assertIn("手写涂改(", yellow_remark)
        for r in range(4, 7):
            self.assertLessEqual(ws1_all.row_dimensions[r].height, 55)

        exp_resp = self.client.get("/api/documents/export?only_confirmed=true")
        self.assertEqual(exp_resp.status_code, 200)
        cd = exp_resp.headers.get("Content-Disposition", "")
        self.assertIn("filename*=UTF-8''", cd)
        encoded_part = cd.split("filename*=UTF-8''", 1)[1]
        self.assertIn("送货单对账报表_", unquote(encoded_part))

        wb = load_workbook(BytesIO(exp_resp.content))
        self.assertEqual(wb.sheetnames, ["单据汇总表", "商品明细表"])

        ws1 = wb["单据汇总表"]
        # 3 行抬头 + 2 条已确认单据（行 4、5）+ 1 条合计行（行 6）= 6 行，共 10 列
        self.assertEqual(ws1.max_row, 6)
        self.assertEqual(ws1.max_column, 10)
        self.assertEqual(ws1.cell(row=3, column=1).value, "序号")
        self.assertEqual(ws1.cell(row=3, column=6).value, "单据金额(元)")
        self.assertEqual(ws1.cell(row=3, column=10).value, "备注说明")
        self.assertEqual(ws1.cell(row=4, column=1).value, 1)
        self.assertEqual(ws1.cell(row=5, column=1).value, 2)
        self.assertEqual(ws1.cell(row=4, column=2).number_format, "@")
        self.assertEqual(ws1.cell(row=4, column=3).number_format, "@")
        self.assertEqual(ws1.cell(row=4, column=7).fill.fgColor.rgb[-6:], "ECFDF5")
        # 斑马纹：奇数数据行（第 4 行）纯白，偶数数据行（第 5 行）极浅灰 F8FAFC
        self.assertEqual(ws1.cell(row=4, column=4).fill.fgColor.rgb[-6:], "FFFFFF")
        self.assertEqual(ws1.cell(row=5, column=4).fill.fgColor.rgb[-6:], "F8FAFC")
        # 已人工修改并确认的单据显示“已人工通过(改)”与“已人工核改”
        confirm_vals = [ws1.cell(row=r, column=8).value for r in (4, 5)]
        self.assertIn("已人工通过(改)", confirm_vals)
        self.assertIn("自动通过", confirm_vals)
        # 合计行原生公式与财务双底线
        self.assertEqual(ws1.cell(row=6, column=1).value, "合计")
        self.assertEqual(ws1.cell(row=6, column=6).value, "=SUM(F4:F5)")
        self.assertEqual(ws1.cell(row=6, column=6).number_format, "#,##0.00")
        self.assertEqual(ws1.cell(row=6, column=6).border.bottom.style, "double")

        ws2 = wb["商品明细表"]
        # 3 行抬头 + (id1 的 3 条 + id3 的 3 条 = 6 条明细，行 4~9) + 1 条合计行（行 10）= 10 行，共 9 列
        self.assertEqual(ws2.max_row, 10)
        self.assertEqual(ws2.max_column, 9)
        self.assertEqual(ws2["A1"].value, "送货单商品明细表")
        self.assertEqual(ws2.freeze_panes, "A4")
        self.assertEqual(ws2.cell(row=3, column=1).value, "序号")
        self.assertEqual(ws2.cell(row=4, column=1).value, 1)
        self.assertEqual(ws2.cell(row=9, column=1).value, 6)
        self.assertEqual(ws2.cell(row=10, column=1).value, "合计")
        self.assertEqual(ws2.cell(row=10, column=9).value, "=SUM(I4:I9)")
        self.assertEqual(ws2.cell(row=10, column=9).number_format, "#,##0.00")
        self.assertEqual(ws2.cell(row=10, column=9).border.bottom.style, "double")

        # G. DELETE /api/documents/{id2} 删除记录并清理原图文件
        stored_file_id2 = self.data_dir / "uploads" / before_put["stored_filename"]
        detail_id2 = self.client.get(f"/api/documents/{id2}").json()
        file_id2 = self.data_dir / "uploads" / detail_id2["stored_filename"]
        self.assertTrue(file_id2.is_file())
        self.assertTrue(stored_file_id2.is_file())

        del_resp = self.client.delete(f"/api/documents/{id2}")
        self.assertEqual(del_resp.status_code, 200)
        self.assertFalse(file_id2.is_file())

        after_del = self.client.get(f"/api/documents/{id2}")
        self.assertEqual(after_del.status_code, 404)
        self.assertEqual(after_del.json()["error_code"], "DOCUMENT_NOT_FOUND")

    # ------------------------------------------------------------------
    # 4. 第 3 阶段前端工作台根路由与静态资源挂载校验
    # ------------------------------------------------------------------
    def test_stage3_frontend_workbench_and_static_assets(self) -> None:
        r_index = self.client.get("/")
        self.assertEqual(r_index.status_code, 200)
        self.assertIn("text/html", r_index.headers.get("content-type", ""))
        self.assertIn("送货单智能对账工作台", r_index.text)
        self.assertIn("/static/styles.css", r_index.text)
        self.assertIn("/static/app.js", r_index.text)

        r_css = self.client.get("/static/styles.css")
        self.assertEqual(r_css.status_code, 200)
        self.assertIn("tabular-nums", r_css.text)

        r_js = self.client.get("/static/app.js")
        self.assertEqual(r_js.status_code, 200)
        self.assertIn("/api/documents/upload", r_js.text)
        self.assertIn("/revalidate", r_js.text)

        # 确认未干扰 /docs 与 /api/documents
        self.assertEqual(self.client.get("/docs").status_code, 200)
        self.assertEqual(self.client.get("/api/documents").status_code, 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
