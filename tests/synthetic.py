"""生成合成测试照片（仅用于离线跑通流程，不代表真实识别效果）。"""
from __future__ import annotations

import random
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONT = "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc"
CATS = ["基坑开挖", "钢筋安装", "03-混凝土浇筑", "养护", "神秘文件夹"]


def _font(size):
    try:
        return ImageFont.truetype(FONT, size)
    except OSError:
        return ImageFont.load_default()


def make_dataset(root: Path, per_cat: int = 4, seed: int = 0) -> Path:
    rnd = random.Random(seed)
    root = Path(root)
    for ci, cat in enumerate(CATS):
        d = root / cat
        d.mkdir(parents=True, exist_ok=True)
        for i in range(per_cat):
            w, h = rnd.choice([(4000, 3000), (1080, 1440), (1600, 1200)])
            img = Image.new("RGB", (w, h), (rnd.randrange(256), rnd.randrange(256), 120))
            dr = ImageDraw.Draw(img)
            dr.rectangle([w // 4, h // 4, w // 2, h // 2], fill=(ci * 40, 80, 200))
            exif = Image.Exif()
            if i % 2 == 0:  # 有水印
                txt = f"C线 C{ci:03d}\n2026-11-{10 + i:02d} 09:00\n{cat}"
                dr.multiline_text((20, h - 200), txt, fill="white", font=_font(max(20, w // 40)))
            if i % 3 == 0:  # 有 EXIF 时间
                exif[0x8769] = {0x9003: f"2026:11:{10 + i:02d} 09:00:00"}
                exif[0x010F] = "TestCam"
            if i == 1:
                exif[0x0112] = 6   # 需要旋转
            ext = ".png" if i == 3 else ".jpg"
            p = d / f"IMG_{ci}_{i}{ext}"
            if ext == ".png":
                img.save(p)
            else:
                img.save(p, quality=80, exif=exif)
    # 完全重复
    src = next((root / CATS[0]).glob("*.jpg"))
    (root / CATS[1] / "dup.jpg").write_bytes(src.read_bytes())
    # 损坏文件
    (root / CATS[1] / "broken.jpg").write_bytes(b"not an image")
    # HEIC
    try:
        import pillow_heif  # noqa: F401
        Image.new("RGB", (800, 600), (10, 200, 10)).save(root / CATS[0] / "phone.heic")
    except Exception:
        pass
    return root
