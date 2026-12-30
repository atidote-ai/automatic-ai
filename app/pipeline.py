"""流水线编排模块：图片预处理 -> 第 1 轮提取 -> 核账 -> 红灯带线索自查（最多 1 次）。"""

from __future__ import annotations

import time
from pathlib import Path
from typing import Protocol, Sequence

from app.config import Settings, load_settings
from app.gemini_extractor import GeminiDeliveryNoteExtractor
from app.image_utils import PreprocessedImage, preprocess_image
from app.models import (
    DeliveryNote,
    ExtractionRoundResult,
    LightStatus,
    PipelineResult,
    ValidationIssue,
)
from app.reconciler import reconcile_delivery_note


class DeliveryNoteExtractorProtocol(Protocol):
    """提取器协议接口（解耦模型调用与流水线编排，便于测试与扩展）。"""

    model: str
    thinking_level: str

    def extract_round1(self, image: PreprocessedImage) -> ExtractionRoundResult: ...

    def extract_round2_review(
        self,
        image: PreprocessedImage,
        first_round_note: DeliveryNote,
        red_errors: Sequence[ValidationIssue],
    ) -> ExtractionRoundResult: ...


class DeliveryNotePipeline:
    """送货单智能识别与自动对账核心流水线。"""

    def __init__(self, extractor: DeliveryNoteExtractorProtocol) -> None:
        self.extractor = extractor

    @classmethod
    def from_settings(cls, settings: Settings) -> DeliveryNotePipeline:
        return cls(extractor=GeminiDeliveryNoteExtractor(settings))

    @classmethod
    def from_env(cls, env_path: Path | str | None = None) -> DeliveryNotePipeline:
        settings = load_settings(env_path=env_path)
        return cls.from_settings(settings)

    def run(self, image_path: Path | str) -> PipelineResult:
        """执行单张送货单的完整识别与核账流程。"""
        path = Path(image_path)
        start_ts = time.perf_counter()

        # 1. 图片轻量预处理（EXIF 转正 + 长边 <= 1800px）
        preprocessed = preprocess_image(path)

        # 2. 第 1 轮常规提取 + 确定性核账
        first_round = self.extractor.extract_round1(preprocessed)
        first_report = reconcile_delivery_note(first_round.note)

        # 3. 仅当第 1 轮核账为 RED 时，触发最多 1 次第 2 轮带线索自查
        second_round: ExtractionRoundResult | None = None
        final_extraction = first_round.note
        final_report = first_report
        rounds_executed = 1
        total_usage = first_round.usage

        if first_report.status == LightStatus.RED:
            second_round = self.extractor.extract_round2_review(
                image=preprocessed,
                first_round_note=first_round.note,
                red_errors=first_report.red_errors,
            )
            final_extraction = second_round.note
            final_report = reconcile_delivery_note(second_round.note)
            rounds_executed = 2
            total_usage = first_round.usage + second_round.usage

        total_elapsed = round(time.perf_counter() - start_ts, 3)

        return PipelineResult(
            file_path=str(path.resolve()),
            file_name=path.name,
            image_info=preprocessed.to_metadata_dict(),
            first_round=first_round,
            second_round=second_round,
            final_extraction=final_extraction,
            first_report=first_report,
            final_report=final_report,
            rounds_executed=rounds_executed,
            total_elapsed_seconds=total_elapsed,
            total_usage=total_usage,
            model_name=self.extractor.model,
            thinking_level=self.extractor.thinking_level,
        )
