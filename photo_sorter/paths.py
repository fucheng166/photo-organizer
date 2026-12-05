"""程序路径。源码运行与打包成 exe 后运行使用不同位置。"""
from __future__ import annotations

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def bundle_dir() -> Path:
    """只读资源（配置样例等）所在目录。"""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return PROJECT_ROOT


def _writable(d: Path) -> bool:
    try:
        d.mkdir(parents=True, exist_ok=True)
        t = d / ".write_test"
        t.write_text("ok", encoding="utf-8")
        t.unlink()
        return True
    except OSError:
        return False


def app_dir() -> Path:
    """用户可写目录：exe 所在文件夹（便于整体拷贝），或源码项目根目录。

    若 exe 放在不可写的位置（如 C:\\Program Files），改用 文档\\施工影像整理。"""
    if not is_frozen():
        return PROJECT_ROOT
    d = Path(sys.executable).resolve().parent
    if _writable(d):
        return d
    fallback = Path.home() / "Documents" / "施工影像整理"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback
