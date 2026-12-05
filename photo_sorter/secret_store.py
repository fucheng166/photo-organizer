"""API 密钥保存：优先使用系统凭据管理器（Windows 凭据管理器），其次环境变量。

密钥不写入任何文件、日志或报告。
"""
from __future__ import annotations

import logging
import os

log = logging.getLogger("photo_sorter")

SERVICE = "photo-organizer"
ACCOUNT = "dashscope-api-key"

try:
    import keyring
    from keyring.errors import KeyringError
except ImportError:  # pragma: no cover
    keyring = None
    KeyringError = Exception


def account_for(base_url: str | None) -> str:
    """每个接口地址单独保存一把密钥。阿里云百炼沿用旧的保存名，升级后不用重新输入。"""
    from urllib.parse import urlparse
    host = (urlparse(base_url or "").hostname or "").lower()
    if not host or host == "dashscope.aliyuncs.com":
        return ACCOUNT
    return f"api-key:{host}"


def _backend_ok() -> bool:
    if keyring is None:
        return False
    try:
        kr = keyring.get_keyring()
        return getattr(kr, "priority", 0) > 0
    except Exception:
        return False


def keyring_available() -> bool:
    return _backend_ok()


def get_api_key(env_name: str = "DASHSCOPE_API_KEY", account: str = ACCOUNT) -> str | None:
    """读取密钥。凭据管理器任何异常（如受限会话中的 CredRead: WinError 5 拒绝访问）
    都不能让程序退出：记录日志后改用环境变量。"""
    if _backend_ok():
        try:
            v = keyring.get_password(SERVICE, account)
            if v:
                return v
        except Exception as e:  # noqa: BLE001  pywintypes.error / OSError / KeyringError
            log.warning("读取凭据管理器失败，改用环境变量：%s", type(e).__name__)
    return os.environ.get(env_name) or None


def save_api_key(key: str, account: str = ACCOUNT) -> bool:
    """保存到系统凭据管理器；不可用时返回 False。"""
    key = (key or "").strip()
    if not key or not _backend_ok():
        return False
    try:
        keyring.set_password(SERVICE, account, key)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("写入凭据管理器失败：%s", type(e).__name__)
        return False


def delete_api_key(account: str = ACCOUNT) -> None:
    if _backend_ok():
        try:
            keyring.delete_password(SERVICE, account)
        except Exception:
            pass


def mask(key: str | None) -> str:
    if not key:
        return "未设置"
    return key[:3] + "****" + key[-4:] if len(key) > 10 else "****"
