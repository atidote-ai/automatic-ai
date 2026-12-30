"""第 2 阶段 FastAPI 后端服务入口（SQLite 存储 + 双日期查账 + 防重单 + 双 Sheet Excel 导出）。"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote
import uuid

from fastapi import Depends, FastAPI, File, Query, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from app.config import PROJECT_ROOT
from app.database import (
    DEFAULT_DATA_DIR,
    TZ_CN,
    DocumentRepository,
    apply_duplicate_warning,
    validate_iso_date_param,
)
from app.errors import AppAPIError, register_exception_handlers
from app.exporter import build_reconciliation_workbook_bytes
from app.image_utils import SUPPORTED_IMAGE_EXTENSIONS
from app.models import LightStatus, PipelineResult
from app.pipeline import DeliveryNotePipeline
from app.reconciler import reconcile_delivery_note
from app.schemas_api import (
    ConfirmStatus,
    DateFilterField,
    DeleteDocumentResponse,
    DocumentDetailResponse,
    DocumentListResponse,
    DocumentUpdateRequest,
    EditableDeliveryNoteInput,
    RevalidateResponse,
    UploadBatchResponse,
    UploadItemResult,
)

MAX_UPLOAD_CONCURRENCY = 3
XLSX_MIME = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
DEFAULT_FRONTEND_DIR = PROJECT_ROOT / "frontend"


def _validate_date_range(
    start_date: Optional[str],
    end_date: Optional[str],
) -> tuple[Optional[str], Optional[str]]:
    """统一校验开始日期与结束日期格式及先后顺序。"""
    try:
        s_clean = validate_iso_date_param(start_date, "开始日期 start_date")
        e_clean = validate_iso_date_param(end_date, "结束日期 end_date")
    except ValueError as exc:
        raise AppAPIError(
            status_code=400,
            error_code="INVALID_DATE_FORMAT",
            message=str(exc),
        ) from exc

    if s_clean and e_clean and s_clean > e_clean:
        raise AppAPIError(
            status_code=400,
            error_code="INVALID_DATE_RANGE",
            message=f"开始日期（{s_clean}）不能晚于结束日期（{e_clean}）。",
        )
    return s_clean, e_clean


def create_app(
    data_dir: Path | str = DEFAULT_DATA_DIR,
    pipeline_factory: Optional[Callable[[], DeliveryNotePipeline]] = None,
    frontend_dir: Path | str = DEFAULT_FRONTEND_DIR,
) -> FastAPI:
    """创建并装配 FastAPI 应用实例（支持依赖注入，方便无 API 消耗的本地测试）。"""
    repo = DocumentRepository(data_dir=data_dir)
    factory = pipeline_factory or DeliveryNotePipeline.from_env
    web_dir = Path(frontend_dir)

    app = FastAPI(
        title="送货单智能识别与自动对账工具 API",
        description="全栈工作台：Gemini 视觉提取 + Decimal 确定性核账 + SQLite 双日期查账 + 左图右表复核",
        version="3.0.0",
    )
    app.state.repo = repo
    app.state.pipeline_factory = factory
    app.state.pipeline_instance = None

    # 1. 全局统一异常处理 -> ApiErrorResponse
    register_exception_handlers(app)

    # 2. CORS 配置（开放本地前端跨域访问并暴露下载文件名响应头）
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["Content-Disposition"],
    )

    # 2.5 禁用前端静态资源与入口页浏览器磁盘缓存，避免迭代更新后出现新 HTML 配旧 CSS/JS
    @app.middleware("http")
    async def _disable_frontend_cache(request: Request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    # 3. 挂载上传原图静态访问路径 /uploads 与前端静态资源 /static
    app.mount("/uploads", StaticFiles(directory=str(repo.uploads_dir)), name="uploads")
    if web_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

    @app.get("/", include_in_schema=False)
    async def serve_workbench_index() -> FileResponse:
        index_file = web_dir / "index.html"
        if not index_file.is_file():
            raise AppAPIError(
                status_code=404,
                error_code="FRONTEND_NOT_FOUND",
                message="未找到前端页面文件 frontend/index.html。",
            )
        return FileResponse(index_file, media_type="text/html; charset=utf-8")

    def get_repo() -> DocumentRepository:
        return app.state.repo

    def get_pipeline() -> DeliveryNotePipeline:
        if app.state.pipeline_instance is None:
            app.state.pipeline_instance = app.state.pipeline_factory()
        return app.state.pipeline_instance

    # ------------------------------------------------------------------
    # 1. POST /api/documents/upload（单张/多张并发上传识别与入库）
    # ------------------------------------------------------------------
    @app.post(
        "/api/documents/upload",
        response_model=UploadBatchResponse,
        summary="上传单张或多张送货单图片并发识别入库",
    )
    async def upload_documents(
        files: list[UploadFile] = File(..., description="一张或多张送货单图片文件"),
        repository: DocumentRepository = Depends(get_repo),
    ) -> UploadBatchResponse:
        if not files:
            raise AppAPIError(
                status_code=400,
                error_code="EMPTY_UPLOAD",
                message="请至少上传一张送货单图片。",
            )

        staged_items: list[dict[str, object]] = []
        valid_count = 0

        for idx, upload in enumerate(files):
            orig_name = (upload.filename or f"unnamed_{idx + 1}").strip()
            ext = Path(orig_name).suffix.lower()
            allowed_str = "、".join(sorted(SUPPORTED_IMAGE_EXTENSIONS))

            if ext not in SUPPORTED_IMAGE_EXTENSIONS:
                staged_items.append(
                    {
                        "index": idx,
                        "original_filename": orig_name,
                        "valid": False,
                        "error_code": "UNSUPPORTED_FILE_TYPE",
                        "message": f"文件「{orig_name}」格式不支持（仅允许 {allowed_str} 图片）。",
                    }
                )
                continue

            raw_bytes = await upload.read()
            if not raw_bytes:
                staged_items.append(
                    {
                        "index": idx,
                        "original_filename": orig_name,
                        "valid": False,
                        "error_code": "EMPTY_IMAGE_FILE",
                        "message": f"文件「{orig_name}」内容为空（0 字节）。",
                    }
                )
                continue

            stored_name = f"{uuid.uuid4().hex}{ext}"
            stored_path = repository.uploads_dir / stored_name
            stored_path.write_bytes(raw_bytes)
            valid_count += 1
            staged_items.append(
                {
                    "index": idx,
                    "original_filename": orig_name,
                    "valid": True,
                    "stored_filename": stored_name,
                    "stored_path": stored_path,
                    "image_url": f"/uploads/{stored_name}",
                }
            )

        # 若整批没有一张合法格式图片（例如单传了一个 .txt/.pdf），直接返回 400 ApiErrorResponse
        if valid_count == 0 and len(staged_items) == 1:
            only = staged_items[0]
            raise AppAPIError(
                status_code=400,
                error_code=str(only["error_code"]),
                message=str(only["message"]),
            )

        results_by_index: dict[int, UploadItemResult] = {}
        to_process: list[dict[str, object]] = []
        for item in staged_items:
            idx = int(item["index"])  # type: ignore[arg-type]
            if not item["valid"]:
                results_by_index[idx] = UploadItemResult(
                    original_filename=str(item["original_filename"]),
                    success=False,
                    document=None,
                    error_code=str(item["error_code"]),
                    message=str(item["message"]),
                )
            else:
                to_process.append(item)

        if to_process:
            try:
                pipeline = get_pipeline()
            except Exception:
                # 初始化流水线失败（例如未配置 GEMINI_API_KEY）时清理刚落盘的临时原图再抛出
                for item in to_process:
                    p = item["stored_path"]
                    if isinstance(p, Path) and p.is_file():
                        p.unlink(missing_ok=True)
                raise

            def _run_single(stored_path: Path) -> PipelineResult:
                return pipeline.run(stored_path)

            loop = asyncio.get_running_loop()
            worker_count = min(MAX_UPLOAD_CONCURRENCY, len(to_process))
            with ThreadPoolExecutor(max_workers=worker_count) as pool:
                tasks = [
                    loop.run_in_executor(pool, _run_single, item["stored_path"])
                    for item in to_process
                ]
                outcomes = await asyncio.gather(*tasks, return_exceptions=True)

            # 按原始上传顺序依次执行防重单核验与落库（确保同批次内的重复单据也能互相识别）
            for item, outcome in zip(to_process, outcomes):
                idx = int(item["index"])  # type: ignore[arg-type]
                orig_name = str(item["original_filename"])
                stored_name = str(item["stored_filename"])
                stored_path = item["stored_path"]
                assert isinstance(stored_path, Path)
                image_url = str(item["image_url"])

                if isinstance(outcome, BaseException):
                    stored_path.unlink(missing_ok=True)
                    results_by_index[idx] = UploadItemResult(
                        original_filename=orig_name,
                        success=False,
                        document=None,
                        error_code="PIPELINE_EXECUTION_ERROR",
                        message=f"识别处理失败：{outcome}",
                    )
                    continue

                try:
                    summary = repository.create_from_pipeline(
                        original_filename=orig_name,
                        stored_filename=stored_name,
                        image_url=image_url,
                        final_note=outcome.final_extraction,
                        base_report=outcome.final_report,
                        rounds_used=outcome.rounds_executed,
                        elapsed_seconds=outcome.total_elapsed_seconds,
                        total_tokens=outcome.total_usage.total_tokens,
                    )
                    results_by_index[idx] = UploadItemResult(
                        original_filename=orig_name,
                        success=True,
                        document=summary,
                        error_code=None,
                        message="识别与核账入库成功。",
                    )
                except Exception as exc:
                    stored_path.unlink(missing_ok=True)
                    results_by_index[idx] = UploadItemResult(
                        original_filename=orig_name,
                        success=False,
                        document=None,
                        error_code="DB_PERSIST_ERROR",
                        message=f"数据入库失败：{exc}",
                    )

        ordered_results = [results_by_index[i] for i in range(len(staged_items))]
        success_cnt = sum(1 for r in ordered_results if r.success)
        failed_cnt = len(ordered_results) - success_cnt
        return UploadBatchResponse(
            total_count=len(ordered_results),
            success_count=success_cnt,
            failed_count=failed_cnt,
            results=ordered_results,
        )

    # ------------------------------------------------------------------
    # 2. GET /api/documents（双日期组合筛选 + Decimal 看板统计）
    # ------------------------------------------------------------------
    @app.get(
        "/api/documents",
        response_model=DocumentListResponse,
        summary="组合筛选查询送货单列表与金额统计",
    )
    async def list_documents(
        date_field: DateFilterField = Query(
            default=DateFilterField.uploaded_at,
            description="筛选日期维度：uploaded_at（上传日期，默认）或 document_date（单据日期）",
        ),
        start_date: Optional[str] = Query(
            default=None, description="起始日期 YYYY-MM-DD（闭区间）"
        ),
        end_date: Optional[str] = Query(
            default=None, description="结束日期 YYYY-MM-DD（闭区间）"
        ),
        status: Optional[LightStatus] = Query(
            default=None, description="状态灯过滤：GREEN / YELLOW / RED"
        ),
        confirm_status: Optional[ConfirmStatus] = Query(
            default=None, description="确认状态过滤：AUTO_PASSED / PENDING / CONFIRMED"
        ),
        keyword: Optional[str] = Query(
            default=None, description="关键字模糊搜索（客户、供应商、单号、原文件名）"
        ),
        repository: DocumentRepository = Depends(get_repo),
    ) -> DocumentListResponse:
        s_clean, e_clean = _validate_date_range(start_date, end_date)
        return repository.list_documents(
            date_field=date_field,
            start_date=s_clean,
            end_date=e_clean,
            status=status,
            confirm_status=confirm_status,
            keyword=keyword,
        )

    # ------------------------------------------------------------------
    # 3. GET /api/documents/export（必须置于 /{doc_id} 之前避免路由冲突）
    # ------------------------------------------------------------------
    @app.get(
        "/api/documents/export",
        summary="导出双 Sheet 对账 Excel（单据汇总表 + 商品明细表）",
    )
    async def export_documents_excel(
        date_field: DateFilterField = Query(
            default=DateFilterField.uploaded_at,
            description="筛选日期维度：uploaded_at（默认）或 document_date",
        ),
        start_date: Optional[str] = Query(
            default=None, description="起始日期 YYYY-MM-DD（闭区间）"
        ),
        end_date: Optional[str] = Query(
            default=None, description="结束日期 YYYY-MM-DD（闭区间）"
        ),
        status: Optional[LightStatus] = Query(
            default=None, description="状态灯过滤：GREEN / YELLOW / RED"
        ),
        confirm_status: Optional[ConfirmStatus] = Query(
            default=None, description="确认状态过滤：AUTO_PASSED / PENDING / CONFIRMED"
        ),
        keyword: Optional[str] = Query(
            default=None, description="关键字模糊搜索（客户、供应商、单号、原文件名）"
        ),
        only_confirmed: bool = Query(
            default=False,
            description="仅导出已放行/已确认入账单据（AUTO_PASSED + CONFIRMED）",
        ),
        repository: DocumentRepository = Depends(get_repo),
    ) -> StreamingResponse:
        s_clean, e_clean = _validate_date_range(start_date, end_date)
        docs = repository.list_details_for_export(
            date_field=date_field,
            start_date=s_clean,
            end_date=e_clean,
            status=status,
            confirm_status=confirm_status,
            keyword=keyword,
            only_confirmed=only_confirmed,
        )

        scope_label = "仅已通过/已入账" if only_confirmed else "含全部筛选结果"
        xlsx_bytes = build_reconciliation_workbook_bytes(docs, scope_label=scope_label)
        ts = datetime.now(TZ_CN).strftime("%Y%m%d_%H%M%S")
        cn_filename = f"送货单对账报表_{ts}.xlsx"
        ascii_fallback = f"reconciliation_{ts}.xlsx"
        encoded_cn = quote(cn_filename, safe="")
        content_disposition = (
            f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_cn}'
        )

        return StreamingResponse(
            BytesIO(xlsx_bytes),
            media_type=XLSX_MIME,
            headers={"Content-Disposition": content_disposition},
        )

    # ------------------------------------------------------------------
    # 4. GET /api/documents/{doc_id}（获取单据完整详情）
    # ------------------------------------------------------------------
    @app.get(
        "/api/documents/{doc_id}",
        response_model=DocumentDetailResponse,
        summary="查询单张送货单完整详情（含原图 URL、AI 原始结果、当前数据与修改留痕）",
    )
    async def get_document_detail(
        doc_id: int,
        repository: DocumentRepository = Depends(get_repo),
    ) -> DocumentDetailResponse:
        detail = repository.get_detail(doc_id)
        if detail is None:
            raise AppAPIError(
                status_code=404,
                error_code="DOCUMENT_NOT_FOUND",
                message=f"未找到 ID 为 #{doc_id} 的送货单记录。",
            )
        return detail

    # ------------------------------------------------------------------
    # 5. POST /api/documents/{doc_id}/revalidate（实时确定性重算核账，不写库）
    # ------------------------------------------------------------------
    @app.post(
        "/api/documents/{doc_id}/revalidate",
        response_model=RevalidateResponse,
        summary="对编辑中的单据表单实时运行确定性核账与重单检测（不落库）",
    )
    async def revalidate_document(
        doc_id: int,
        payload: EditableDeliveryNoteInput,
        repository: DocumentRepository = Depends(get_repo),
    ) -> RevalidateResponse:
        existing = repository.get_detail(doc_id)
        if existing is None:
            raise AppAPIError(
                status_code=404,
                error_code="DOCUMENT_NOT_FOUND",
                message=f"未找到 ID 为 #{doc_id} 的送货单记录。",
            )

        edited_note = payload.to_delivery_note(
            fallback_visual_risks=existing.final_data.visual_risks
        )
        base_report = reconcile_delivery_note(edited_note)
        dup_match = repository.find_duplicate(edited_note, exclude_doc_id=doc_id)
        final_report = apply_duplicate_warning(base_report, dup_match)

        return RevalidateResponse(
            doc_id=doc_id,
            is_duplicate=dup_match is not None,
            duplicate_of_id=dup_match.duplicate_of_id if dup_match else None,
            normalized_data=edited_note,
            validation_report=final_report,
        )

    # ------------------------------------------------------------------
    # 6. PUT /api/documents/{doc_id}（保存人工修改留痕 + 可选确认入账）
    # ------------------------------------------------------------------
    @app.put(
        "/api/documents/{doc_id}",
        response_model=DocumentDetailResponse,
        summary="保存人工修改、记录与 AI 原始结果的差异并可选确认入账",
    )
    async def update_document(
        doc_id: int,
        payload: DocumentUpdateRequest,
        confirm: Optional[bool] = Query(
            default=None,
            description="可选查询参数；若传入 true 等同于请求体中 confirm=true",
        ),
        repository: DocumentRepository = Depends(get_repo),
    ) -> DocumentDetailResponse:
        existing = repository.get_detail(doc_id)
        if existing is None:
            raise AppAPIError(
                status_code=404,
                error_code="DOCUMENT_NOT_FOUND",
                message=f"未找到 ID 为 #{doc_id} 的送货单记录。",
            )

        edited_note = payload.to_delivery_note(
            fallback_visual_risks=existing.final_data.visual_risks
        )
        effective_confirm = bool(payload.confirm or confirm)
        updated = repository.update_document(
            doc_id=doc_id,
            edited_note=edited_note,
            confirm=effective_confirm,
        )
        if updated is None:
            raise AppAPIError(
                status_code=404,
                error_code="DOCUMENT_NOT_FOUND",
                message=f"未找到 ID 为 #{doc_id} 的送货单记录。",
            )
        return updated

    # ------------------------------------------------------------------
    # 7. DELETE /api/documents/{doc_id}（删除数据库记录及对应磁盘原图）
    # ------------------------------------------------------------------
    @app.delete(
        "/api/documents/{doc_id}",
        response_model=DeleteDocumentResponse,
        summary="删除指定送货单记录并同步清理本地原图文件",
    )
    async def delete_document(
        doc_id: int,
        repository: DocumentRepository = Depends(get_repo),
    ) -> DeleteDocumentResponse:
        deleted_file = repository.delete_document(doc_id)
        if deleted_file is None:
            raise AppAPIError(
                status_code=404,
                error_code="DOCUMENT_NOT_FOUND",
                message=f"未找到 ID 为 #{doc_id} 的送货单记录，无法删除。",
            )
        return DeleteDocumentResponse(
            deleted_id=doc_id,
            message=f"单据 #{doc_id} 及其关联原图已成功删除。",
        )

    return app


app = create_app()
