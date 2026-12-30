"""图片轻量预处理模块：EXIF 自动转正、长边等比缩放与字节流编码。"""

from __future__ import annotations

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps

DEFAULT_MAX_LONG_EDGE = 1800
SUPPORTED_IMAGE_EXTENSIONS = {
    ".jpg",
    ".jpeg",
    ".png",
    ".webp",
    ".bmp",
    ".tif",
    ".tiff",
}


@dataclass(frozen=True)
class PreprocessedImage:
    """预处理后的图片字节流及尺寸元数据。"""

    data: bytes
    mime_type: str
    original_width: int
    original_height: int
    width: int
    height: int

    @property
    def size_bytes(self) -> int:
        return len(self.data)

    def to_metadata_dict(self) -> dict[str, int | str]:
        return {
            "mime_type": self.mime_type,
            "original_size": f"{self.original_width}x{self.original_height}",
            "processed_size": f"{self.width}x{self.height}",
            "size_bytes": self.size_bytes,
        }


def _flatten_to_rgb(image: Image.Image) -> Image.Image:
    """将含透明通道或非 RGB 模式的图片平稳转为白底 RGB，确保数字与红章清晰。"""
    if image.mode == "RGB":
        return image
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def preprocess_image(
    image_path: Path | str,
    max_long_edge: int = DEFAULT_MAX_LONG_EDGE,
    output_format: Literal["JPEG", "PNG"] = "JPEG",
    jpeg_quality: int = 92,
) -> PreprocessedImage:
    """读取图片 -> EXIF 自动转正 -> 长边等比缩放至 <= max_long_edge -> 编码为字节流。

    完整支持 Windows 路径与中文文件名。
    """
    path = Path(image_path)
    if not path.is_file():
        raise FileNotFoundError(f"图片文件不存在: {path}")

    with Image.open(path) as raw_img:
        # 1. 根据 EXIF 方向信息自动转正（防止手机竖拍倒置）
        oriented = ImageOps.exif_transpose(raw_img)
        original_width, original_height = oriented.size

        # 2. 长边超过阈值时等比缩放（小图不放大，保持锐度）
        long_edge = max(original_width, original_height)
        if long_edge > max_long_edge:
            scale = max_long_edge / long_edge
            new_width = max(1, round(original_width * scale))
            new_height = max(1, round(original_height * scale))
            resized = oriented.resize((new_width, new_height), Image.Resampling.LANCZOS)
        else:
            resized = oriented

        width, height = resized.size
        buffer = BytesIO()

        fmt = output_format.upper()
        if fmt == "PNG":
            out_img = _flatten_to_rgb(resized) if resized.mode == "CMYK" else resized
            out_img.save(buffer, format="PNG", optimize=True)
            mime_type = "image/png"
        elif fmt == "JPEG":
            rgb_img = _flatten_to_rgb(resized)
            # subsampling=0 保留色度清晰度，减少细小数字与红章边缘锯齿
            rgb_img.save(
                buffer,
                format="JPEG",
                quality=jpeg_quality,
                subsampling=0,
                optimize=True,
            )
            mime_type = "image/jpeg"
        else:
            raise ValueError(f"不支持的输出图片格式: {output_format}")

    return PreprocessedImage(
        data=buffer.getvalue(),
        mime_type=mime_type,
        original_width=original_width,
        original_height=original_height,
        width=width,
        height=height,
    )
