"""图片预处理：只读原图，生成上传用压缩副本，读取 EXIF。"""
from __future__ import annotations

import base64
import hashlib
import io
import math
from dataclasses import dataclass
from pathlib import Path

from PIL import Image, ImageOps

try:
    import pillow_heif
    pillow_heif.register_heif_opener()
except ImportError:  # HEIC 支持可选
    pillow_heif = None

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".webp", ".bmp"}

# EXIF 标签
_TAG_DATETIME_ORIGINAL = 0x9003
_TAG_DATETIME_DIGITIZED = 0x9004
_TAG_DATETIME = 0x0132
_TAG_MAKE = 0x010F
_TAG_MODEL = 0x0110
_EXIF_IFD = 0x8769


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class ExifInfo:
    shoot_time: str | None      # "YYYY-MM-DD HH:MM:SS"，仅取自 EXIF，缺失为 None
    device: str | None
    width: int
    height: int


def _fmt_exif_time(v) -> str | None:
    if not v:
        return None
    s = str(v).strip().replace("\x00", "")
    # EXIF 格式 "2026:12:03 10:20:30"
    if len(s) >= 19 and s[4] == ":" and s[7] == ":":
        s = s[:4] + "-" + s[5:7] + "-" + s[8:10] + s[10:19]
    if s.startswith("0000"):
        return None
    return s[:19]


def read_exif(img: Image.Image) -> ExifInfo:
    exif = img.getexif()
    sub = exif.get_ifd(_EXIF_IFD) if exif else {}
    t = (sub.get(_TAG_DATETIME_ORIGINAL) or sub.get(_TAG_DATETIME_DIGITIZED)
         or exif.get(_TAG_DATETIME))
    make = str(exif.get(_TAG_MAKE, "") or "").strip("\x00 ")
    model = str(exif.get(_TAG_MODEL, "") or "").strip("\x00 ")
    device = " ".join(x for x in (make, model) if x) or None
    w, h = img.size
    return ExifInfo(shoot_time=_fmt_exif_time(t), device=device, width=w, height=h)


@dataclass
class PreparedImage:
    sha256: str
    exif: ExifInfo
    jpeg_bytes: bytes          # 上传副本（已修正方向、缩放、去除 EXIF）
    upload_size: tuple[int, int]

    def data_url(self) -> str:
        return "data:image/jpeg;base64," + base64.b64encode(self.jpeg_bytes).decode()


def prepare_image(path: Path, max_side: int = 1280, quality: int = 85,
                  sha256: str | None = None) -> PreparedImage:
    """读取原图（只读）并生成上传副本。原图不做任何修改。"""
    path = Path(path)
    digest = sha256 or sha256_file(path)
    with open(path, "rb") as f:
        data = f.read()
    with Image.open(io.BytesIO(data)) as img:
        info = read_exif(img)
        img = ImageOps.exif_transpose(img)      # 修正方向（仅副本）
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        w, h = img.size
        scale = min(1.0, max_side / max(w, h))
        if scale < 1.0:
            img = img.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                             Image.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=quality)   # 不写入 EXIF/GPS
        size = img.size
    return PreparedImage(sha256=digest, exif=info, jpeg_bytes=buf.getvalue(), upload_size=size)


def estimate_image_tokens(width: int, height: int, max_side: int, patch_px: int) -> int:
    """估算上传副本的图像 token 数（仅用于事前预算，实际以 API 返回为准）。"""
    scale = min(1.0, max_side / max(width, height))
    w, h = width * scale, height * scale
    return math.ceil(w / patch_px) * math.ceil(h / patch_px) + 2


def iter_images(root: Path):
    root = Path(root)
    for p in sorted(root.rglob("*")):
        if p.is_file() and p.suffix.lower() in IMAGE_EXTS and not p.name.startswith("."):
            yield p
