"""命令行本地验收脚本：支持单张图片或文件夹（默认 samples/）批量识别对账。"""

from __future__ import annotations

import argparse
import sys
import unicodedata
from decimal import Decimal
from pathlib import Path
from typing import Optional

from app.config import ConfigError
from app.gemini_extractor import GeminiExtractionError
from app.image_utils import SUPPORTED_IMAGE_EXTENSIONS
from app.models import LightStatus, PipelineResult, TokenUsage, VisualRiskType
from app.pipeline import DeliveryNotePipeline

DEFAULT_SAMPLES_DIR = Path(__file__).resolve().parent / "samples"

_STATUS_BADGE = {
    LightStatus.GREEN: "🟢 绿灯",
    LightStatus.YELLOW: "🟡 黄灯",
    LightStatus.RED: "🔴 红灯",
}

_THINKING_LABEL = {
    "low": "低",
    "medium": "中等",
    "high": "高",
}

_RISK_TYPE_CN = {
    VisualRiskType.ALTERATION: "手写涂改",
    VisualRiskType.STAMP_OCCLUSION: "印章遮挡",
    VisualRiskType.BLUR_OR_LOW_CONFIDENCE: "字迹模糊",
}


def _configure_utf8_stdio() -> None:
    """确保 Windows 终端正常输出中文与状态灯 Emoji，避免 GBK 编码报错。"""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _display_width(text: str) -> int:
    """计算终端显示宽度（中文全角字符占 2 列，ASCII 占 1 列）。"""
    width = 0
    for ch in text:
        width += 2 if unicodedata.east_asian_width(ch) in ("F", "W") else 1
    return width


def _pad(text: str, target_width: int, align: str = "left") -> str:
    """按终端视觉宽度对齐填充字符串。"""
    pad_len = max(0, target_width - _display_width(text))
    if align == "right":
        return (" " * pad_len) + text
    return text + (" " * pad_len)


def _fmt_dec(value: Optional[Decimal], raw: Optional[str] = None, money: bool = False) -> str:
    """格式化 Decimal（缺失时展示原始异常值或 '-'）。"""
    if value is None:
        return f"异常[{raw}]" if raw else "-"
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


def _collect_images(target: Path) -> list[Path]:
    """收集目标单张图片或目录下的所有支持图片（按文件名排序）。"""
    if target.is_file():
        if target.suffix.lower() not in SUPPORTED_IMAGE_EXTENSIONS:
            raise ValueError(
                f"不支持的图片格式 '{target.suffix}'，支持：{', '.join(sorted(SUPPORTED_IMAGE_EXTENSIONS))}"
            )
        return [target]

    if target.is_dir():
        images = [
            p
            for p in target.iterdir()
            if p.is_file() and p.suffix.lower() in SUPPORTED_IMAGE_EXTENSIONS
        ]
        return sorted(images, key=lambda p: p.name)

    raise FileNotFoundError(f"路径不存在：{target}")


def _render_items_table(result: PipelineResult) -> list[str]:
    """排版渲染明细表格（自动适配中文列宽）。"""
    headers = ["序号", "品名", "单位", "数量", "单价", "小计金额"]
    aligns = ["right", "left", "left", "right", "right", "right"]

    rows: list[list[str]] = []
    for item in result.final_extraction.items:
        rows.append(
            [
                str(item.line_no),
                item.product_name or "-",
                item.unit or "-",
                _fmt_dec(item.quantity, item.raw_quantity, money=False),
                _fmt_dec(item.unit_price, item.raw_unit_price, money=True),
                _fmt_dec(item.amount, item.raw_amount, money=True),
            ]
        )

    if not rows:
        return ["  (无商品明细)"]

    col_widths = [
        max(_display_width(headers[i]), *(_display_width(r[i]) for r in rows))
        for i in range(len(headers))
    ]

    def fmt_row(cols: list[str]) -> str:
        return (
            "  | "
            + " | ".join(_pad(cols[i], col_widths[i], aligns[i]) for i in range(len(cols)))
            + " |"
        )

    sep = "  +-" + "-+-".join("-" * w for w in col_widths) + "-+"
    lines = [sep, fmt_row(headers), sep]
    for row in rows:
        lines.append(fmt_row(row))
    lines.append(sep)
    return lines


def print_single_result(result: PipelineResult, index: int, total: int) -> None:
    """在终端清晰打印单张送货单的完整识别与核账报告（零英文变量名裸露）。"""
    note = result.final_extraction
    report = result.final_report
    usage = result.total_usage
    thinking_cn = _THINKING_LABEL.get(result.thinking_level, result.thinking_level)

    print("=" * 78)
    print(f"[{index}/{total}] 文件：{result.file_name}")
    print(
        f"状态灯：{_STATUS_BADGE[report.status]}  |  "
        f"执行轮数：{result.rounds_executed} 轮  |  "
        f"总耗时：{result.total_elapsed_seconds:.2f} 秒"
    )
    print(
        f"模  型：{result.model_name}（思考等级：{thinking_cn}）  |  "
        f"Token 消耗：输入 {usage.input_tokens} / 输出 {usage.output_tokens} / "
        f"思考 {usage.thought_tokens} / 总计 {usage.total_tokens}"
    )

    if result.rounds_executed == 2 and result.second_round is not None:
        r1 = result.first_round
        r2 = result.second_round
        print(
            f"轮次明细：第 1 轮 {_STATUS_BADGE[result.first_report.status]} "
            f"（{r1.elapsed_seconds:.2f} 秒，{r1.usage.total_tokens} Token） -> "
            f"第 2 轮带线索复审 {_STATUS_BADGE[report.status]} "
            f"（{r2.elapsed_seconds:.2f} 秒，{r2.usage.total_tokens} Token）"
        )

    print("-" * 78)
    print("【单据抬头】")
    print(f"  供应商：{note.supplier_name or '-'}")
    print(f"  客  户：{note.customer_name or '-'}")
    print(f"  日  期：{note.document_date or '-'}")
    print(f"  单  号：{note.order_no or '-'}")

    print("【商品明细】")
    for line in _render_items_table(result):
        print(line)

    print("【底部汇总】")
    words_parsed_str = (
        f" -> 折算为 {_fmt_dec(report.parsed_words_amount, money=True)}"
        if report.parsed_words_amount is not None
        else ""
    )
    print(f"  大写金额：{note.total_amount_words or '-'}{words_parsed_str}")
    print(
        f"  小写合计：{_fmt_dec(note.total_amount_figures, note.raw_total_amount_figures, money=True)}  |  "
        f"明细小计加总：{_fmt_dec(report.computed_items_total, money=True)}"
    )

    if note.visual_risks:
        seen_types: list[str] = []
        for r in note.visual_risks:
            cn = _RISK_TYPE_CN[r.risk_type]
            if cn not in seen_types:
                seen_types.append(cn)
        print(f"  视觉风险：检出 {len(note.visual_risks)} 项（{'、'.join(seen_types)}）")
    else:
        print("  视觉风险：无")

    if report.red_errors:
        print("【🔴 红灯阻断项】")
        for issue in report.red_errors:
            print(f"  - [{issue.title} | {issue.location_label}] {issue.message}")

    if report.yellow_warnings:
        print("【🟡 黄灯复核项】")
        for issue in report.yellow_warnings:
            print(f"  - [{issue.title} | {issue.location_label}] {issue.message}")

    if not report.red_errors and not report.yellow_warnings:
        print("【✅ 核账结论】全部 4 项红线规则与 2 项黄线风控均通过。")


def print_batch_summary(results: list[PipelineResult], failed_count: int) -> None:
    """批量运行结束后打印汇总一览。"""
    green = sum(1 for r in results if r.final_report.status == LightStatus.GREEN)
    yellow = sum(1 for r in results if r.final_report.status == LightStatus.YELLOW)
    red = sum(1 for r in results if r.final_report.status == LightStatus.RED)
    total_time = sum(r.total_elapsed_seconds for r in results)
    total_usage = TokenUsage()
    for r in results:
        total_usage = total_usage + r.total_usage

    print("=" * 78)
    print("【批量验收汇总】")
    print(
        f"  成功处理：{len(results)} 张（🟢 绿灯 {green} / 🟡 黄灯 {yellow} / 🔴 红灯 {red}）"
        + (f"  |  运行失败：{failed_count} 张" if failed_count else "")
    )
    print(
        f"  累计耗时：{total_time:.2f} 秒  |  "
        f"累计 Token：输入 {total_usage.input_tokens} / 输出 {total_usage.output_tokens} / "
        f"思考 {total_usage.thought_tokens} / 总计 {total_usage.total_tokens}"
    )
    print("-" * 78)
    for r in results:
        total_str = _fmt_dec(
            r.final_extraction.total_amount_figures,
            r.final_extraction.raw_total_amount_figures,
            money=True,
        )
        print(
            f"  {_STATUS_BADGE[r.final_report.status]}  "
            f"{r.rounds_executed} 轮  "
            f"小写合计：{total_str:>10}  "
            f"{r.file_name}"
        )
    print("=" * 78)


def main(argv: Optional[list[str]] = None) -> int:
    _configure_utf8_stdio()

    parser = argparse.ArgumentParser(
        description="送货单智能识别与自动对账工具 - 第 1 阶段命令行验收脚本"
    )
    parser.add_argument(
        "target",
        nargs="?",
        default=str(DEFAULT_SAMPLES_DIR),
        help="单张送货单图片路径或图片文件夹路径（默认：samples/）",
    )
    args = parser.parse_args(argv)

    target_path = Path(args.target)
    try:
        image_paths = _collect_images(target_path)
    except (FileNotFoundError, ValueError) as exc:
        print(f"输入错误：{exc}", file=sys.stderr)
        return 1

    if not image_paths:
        print(f"提示：目录 '{target_path}' 中尚未找到测试图片。")
        print("请将送货单图片（.jpg / .jpeg / .png / .webp 等）放入 samples/ 后重新运行：")
        print("  python cli_test.py")
        return 0

    try:
        pipeline = DeliveryNotePipeline.from_env()
    except (ConfigError, GeminiExtractionError) as exc:
        print(f"初始化失败：{exc}", file=sys.stderr)
        return 1

    results: list[PipelineResult] = []
    failed_count = 0
    total = len(image_paths)

    for idx, img_path in enumerate(image_paths, start=1):
        try:
            res = pipeline.run(img_path)
            results.append(res)
            print_single_result(res, idx, total)
        except Exception as exc:
            failed_count += 1
            print("=" * 78, file=sys.stderr)
            print(f"[{idx}/{total}] 处理失败：{img_path.name}", file=sys.stderr)
            print(f"  原因：{exc}", file=sys.stderr)

    if total > 1 or failed_count > 0:
        print_batch_summary(results, failed_count)

    return 1 if failed_count > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
