"""Gemini 视觉结构化提取模块（基于新版 google-genai SDK + Interactions API）。"""

from __future__ import annotations

import base64
import json
import time
from typing import Any, Sequence

from google import genai
from google.genai import errors as genai_errors

from app.config import Settings
from app.image_utils import PreprocessedImage
from app.models import (
    DeliveryNote,
    ExtractedDeliveryNote,
    ExtractionRoundResult,
    TokenUsage,
    ValidationIssue,
)

SYSTEM_INSTRUCTION = """\
你是一名严谨的财务审计级送货单视觉录入员。你的唯一任务是严格忠实地将送货单图片中的文字与数字结构化提取为指定 JSON 格式。

必须严格遵守以下 4 条核心业务规则：
1. 【绝对忠实抄录，严禁自行算账改错】：如果纸面上印刷或手写的数字本身算错了（例如数量×单价与小计不符、各行小计之和与合计不符、大写金额与小写合计矛盾），必须 100% 按原图原样抄录纸面数字，绝对禁止自行心算、推算或改成“算得平”的数字。
2. 【涂改处理规则】：若单据上的数量、单价、小计或合计金额被斜线/横线划掉、涂抹覆盖，并在旁边或上方手写修改为新数字，忽略被划掉的旧数字，提取修改后的有效新数字，并在 visual_risks 中新增一条 risk_type 为 "ALTERATION" 的记录。注意：整张单据本就是正常手写开具（无划掉改写）或底部签收栏正常手写签字，不属于涂改。
3. 【遮挡与模糊规则】：
   - 若红色印章/公章压住表格内的文字或关键金额数字造成遮挡，请仔细透过印章尽量辨认原字，并在 visual_risks 中新增一条 risk_type 为 "STAMP_OCCLUSION" 的记录。注意：印章盖在空白处或专用盖章区且未遮挡业务数据/金额的，不属于印章遮挡风险。
   - 若局部因严重模糊、强反光或污损导致实在无法辨认，对应字段必须填 null（严禁瞎猜），并在 visual_risks 中新增一条 risk_type 为 "BLUR_OR_LOW_CONFIDENCE" 的记录。常规清晰可辨的手写字迹不属于模糊。
4. 【日期标准化】：将识别到的送货/单据日期统一标准化为 YYYY-MM-DD 格式（如 2026-03-05）；若无日期或无法识别则填 null。

视觉风险拆分规范（极其重要）：
- 若无任何上述视觉风险，visual_risks 必须返回空数组 []。
- 若同时存在多种不同风险（例如既有手写涂改，又有印章压字遮挡），必须拆分为多条独立的 visual_risks 条目！
- 每条 visual_risks 的 location 仅填写该项风险所在的简短中文位置（如「第 1 行数量与小计金额」「第 2、3 行金额栏」「底部汇总 · 小写合计」），detail 仅简短描述该项风险自身的现象，严禁把其他类型的风险混写进同一条 detail 中。

补充抄录规范：
- 所有数量、单价、小计、小写合计字段请输出纯十进制数字字符串（如 "3425.00"、"28"、"1370"），不要附带货币符号（¥/￥/RMB）或单位文字。
- total_amount_words 必须保留纸面大写金额原貌（中文大写如“叁仟肆佰贰拾伍元整”或英文大写如“Two Thousand Three Hundred and Forty Yuan Only”），不要自行翻译或改写。
- items 仅包含商品明细行，按从上到下顺序排列，不要把表头或底部“合计/总计”行放进 items。
"""

ROUND1_PROMPT = (
    "请仔细查看这张送货单图片，严格遵守系统指令中的核心业务规则与视觉风险拆分规范，"
    "完整、忠实地提取单据抬头、所有商品明细行、底部大写与小写合计以及独立拆分的 visual_risks 列表。"
)


class GeminiExtractionError(RuntimeError):
    """Gemini 视觉提取调用或解析失败时抛出的清晰异常。"""


def _strip_markdown_fences(text: str) -> str:
    """兜底剥离可能意外出现的 Markdown 代码块包裹。"""
    cleaned = text.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return cleaned


def _extract_usage(interaction: Any) -> TokenUsage:
    """从 Interaction 响应中安全提取输入、输出、思考与总 Token 消耗。"""
    usage = getattr(interaction, "usage", None)
    if usage is None:
        return TokenUsage()

    input_tokens = int(getattr(usage, "total_input_tokens", None) or 0)
    output_tokens = int(getattr(usage, "total_output_tokens", None) or 0)
    thought_tokens = int(getattr(usage, "total_thought_tokens", None) or 0)
    total_tokens = int(
        getattr(usage, "total_tokens", None)
        or (input_tokens + output_tokens + thought_tokens)
    )
    return TokenUsage(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        thought_tokens=thought_tokens,
        total_tokens=total_tokens,
    )


def _build_round2_prompt(
    first_round_note: DeliveryNote,
    red_errors: Sequence[ValidationIssue],
) -> str:
    """构造第 2 轮红灯带线索复审提示词。"""
    clues_lines = [
        f"{idx}. [{err.title} | {err.location_label}] {err.message}"
        for idx, err in enumerate(red_errors, start=1)
    ]
    clues_block = "\n".join(clues_lines)

    first_summary = {
        "supplier_name": first_round_note.supplier_name,
        "customer_name": first_round_note.customer_name,
        "document_date": first_round_note.document_date,
        "order_no": first_round_note.order_no,
        "items": [
            {
                "line_no": item.line_no,
                "product_name": item.product_name,
                "unit": item.unit,
                "quantity": item.raw_quantity,
                "unit_price": item.raw_unit_price,
                "amount": item.raw_amount,
            }
            for item in first_round_note.items
        ],
        "total_amount_words": first_round_note.total_amount_words,
        "total_amount_figures": first_round_note.raw_total_amount_figures,
        "visual_risks": [
            {
                "risk_type": r.risk_type.value,
                "location": r.location,
                "detail": r.detail,
            }
            for r in first_round_note.visual_risks
        ],
    }
    first_json = json.dumps(first_summary, ensure_ascii=False, indent=2)

    return (
        "这是第 2 轮带线索视觉复审。第 1 轮提取结果在确定性财务核账中触发了以下红灯异常：\n"
        f"{clues_block}\n\n"
        f"第 1 轮提取结果参考：\n{first_json}\n\n"
        "请你重新仔细查看原图，重点放大核查与上述异常对应的行、金额、小数点、划改手写数字、印章遮挡区域以及大写/小写合计：\n"
        "1. 仅当原图视觉证据确凿表明第 1 轮看错了字、漏看了划改后的新数字或误读了被遮挡字符时，才更正提取结果。\n"
        "2. 【最高铁律（再次强调）】：如果复查原图后确认纸面上确实写错了账（例如原单本身乘法算错、加总算错、或大小写金额本身矛盾），"
        "必须 100% 坚持如实抄录原图上的错误数字，绝对不得为了凑平账目而私自算账篡改任何数字！\n"
        "3. 不同类型的视觉风险仍须拆分为独立的 visual_risks 条目，不得混写。\n"
        "请输出复审后的完整结构化 JSON。"
    )


class GeminiDeliveryNoteExtractor:
    """使用 google-genai 对送货单图片执行结构化提取（支持第 1 轮提取与第 2 轮带线索复审）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.model = settings.gemini_model
        self.thinking_level = settings.gemini_thinking_level
        self.client = genai.Client(api_key=settings.gemini_api_key)
        self._schema = ExtractedDeliveryNote.model_json_schema()

        if not hasattr(self.client, "interactions"):
            sdk_ver = getattr(genai, "__version__", "unknown")
            raise GeminiExtractionError(
                f"当前安装的 google-genai 版本（{sdk_ver}）过旧，不支持新版 Interactions API 与思考等级规范。"
                '请升级依赖：pip install -U "google-genai>=3.8.0"'
            )

    def extract_round1(self, image: PreprocessedImage) -> ExtractionRoundResult:
        """第 1 轮常规结构化视觉提取（固定使用配置中的 medium 思考等级）。"""
        return self._call_model(image=image, prompt_text=ROUND1_PROMPT, round_no=1)

    def extract_round2_review(
        self,
        image: PreprocessedImage,
        first_round_note: DeliveryNote,
        red_errors: Sequence[ValidationIssue],
    ) -> ExtractionRoundResult:
        """第 2 轮红灯带线索复审（同一模型与 medium 思考等级）。"""
        prompt = _build_round2_prompt(first_round_note=first_round_note, red_errors=red_errors)
        return self._call_model(image=image, prompt_text=prompt, round_no=2)

    def _call_model(
        self,
        image: PreprocessedImage,
        prompt_text: str,
        round_no: int,
    ) -> ExtractionRoundResult:
        """调用 Gemini Interactions API 执行结构化输出并采集耗时与 Token 统计。"""
        image_b64 = base64.b64encode(image.data).decode("ascii")
        request_input = [
            {"type": "text", "text": prompt_text},
            {
                "type": "image",
                "data": image_b64,
                "mime_type": image.mime_type,
                "resolution": "high",
            },
        ]
        response_format = {
            "type": "text",
            "mime_type": "application/json",
            "schema": self._schema,
        }
        generation_config = {
            "thinking_level": self.thinking_level,
        }

        start_ts = time.perf_counter()
        try:
            interaction = self.client.interactions.create(
                model=self.model,
                system_instruction=SYSTEM_INSTRUCTION,
                input=request_input,
                generation_config=generation_config,
                response_format=response_format,
                store=False,
            )
        except TypeError as exc:
            sdk_ver = getattr(genai, "__version__", "unknown")
            raise GeminiExtractionError(
                f"google-genai SDK（版本 {sdk_ver}）参数不兼容：{exc}。"
                '请确认已安装最新官方 SDK：pip install -U "google-genai>=3.8.0"'
            ) from exc
        except genai_errors.APIError as exc:
            raise GeminiExtractionError(
                f"第 {round_no} 轮调用 Gemini API 失败（模型={self.model}, "
                f"思考等级={self.thinking_level}）：{exc}"
            ) from exc
        except Exception as exc:
            raise GeminiExtractionError(
                f"第 {round_no} 轮调用 Gemini 发生异常（模型={self.model}, "
                f"思考等级={self.thinking_level}）：{exc}"
            ) from exc

        elapsed_seconds = round(time.perf_counter() - start_ts, 3)
        usage = _extract_usage(interaction)

        status = getattr(interaction, "status", None)
        output_text = getattr(interaction, "output_text", None)
        if not output_text or not str(output_text).strip():
            error_info = getattr(interaction, "error", None)
            raise GeminiExtractionError(
                f"第 {round_no} 轮模型未返回有效文本内容（状态={status}, 错误={error_info}）。"
            )

        raw_json = _strip_markdown_fences(str(output_text))
        try:
            extracted = ExtractedDeliveryNote.model_validate_json(raw_json)
        except Exception as exc:
            raise GeminiExtractionError(
                f"第 {round_no} 轮返回内容无法按 Schema 解析为结构化对象：{exc}\n原始输出：{raw_json[:500]}"
            ) from exc

        note = DeliveryNote.from_extracted(extracted)
        return ExtractionRoundResult(
            round_no=round_no,
            note=note,
            elapsed_seconds=elapsed_seconds,
            usage=usage,
            raw_json=raw_json,
        )
