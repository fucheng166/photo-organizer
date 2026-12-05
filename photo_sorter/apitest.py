"""接口与模型设置：常用服务商预设、获取模型列表、测试模型能否看图。

测试用的是程序现画的一张小图（白底、红色圆形、一串英文数字），不上传任何真实照片，
每次测试只花极少的费用（几百个 Token），计入本月花费。
"""
from __future__ import annotations

import base64
import io
import random
import time
from dataclasses import dataclass

import httpx
from PIL import Image, ImageDraw, ImageFont

from .vlm import ApiError, OpenAICompatClient, extract_json

# (显示名, 接口地址, 是否默认开启 JSON 模式)。都是 OpenAI 兼容接口，模型名称需在服务商控制台查看。
PRESETS: list[tuple[str, str, bool]] = [
    ("阿里云百炼（中国内地）", "https://dashscope.aliyuncs.com/compatible-mode/v1", True),
    ("阿里云百炼（国际站）", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", True),
    ("火山引擎方舟（豆包）", "https://ark.cn-beijing.volces.com/api/v3", False),
    ("智谱 BigModel（GLM）", "https://open.bigmodel.cn/api/paas/v4", False),
    ("硅基流动 SiliconFlow", "https://api.siliconflow.cn/v1", False),
]
CUSTOM = "自定义（OpenAI 兼容接口）"


def preset_for(base_url: str) -> str:
    u = (base_url or "").rstrip("/")
    for name, url, _ in PRESETS:
        if u == url:
            return name
    return CUSTOM


@dataclass
class TestResult:
    ok: bool                  # 接口通、模型能正确读出图片内容
    title: str                # 一句话结论
    detail: str = ""
    latency_s: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    reply: str = ""


def make_test_image() -> tuple[str, str]:
    """画一张测试图，返回 (data_url, 图中文字)。"""
    code = f"PS-{random.randint(1000, 9999)}"
    im = Image.new("RGB", (480, 240), "white")
    d = ImageDraw.Draw(im)
    d.ellipse((24, 50, 164, 190), fill=(220, 30, 30))
    try:
        font = ImageFont.load_default(size=56)
    except TypeError:                       # 旧版 Pillow 没有 size 参数
        font = ImageFont.load_default()
    d.text((190, 90), code, fill="black", font=font)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=90)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode(), code


PROMPT = ("这是一张接口测试图。请看图回答，只输出一个 JSON 对象，不要其他文字："
          '{"shape": "图中彩色图形的形状", "color": "图形颜色", "text": "图中的英文数字"}')


def _explain(e: Exception, model: str) -> tuple[str, str]:
    msg = str(e)
    if isinstance(e, ApiError):
        if msg.startswith("HTTP 401") or msg.startswith("HTTP 403"):
            return "密钥不对或没有权限", "请检查 API 密钥是否属于这个接口地址、是否已开通该模型。\n" + msg
        if msg.startswith("HTTP 404"):
            return "模型名称或接口地址不对", f"服务商找不到模型“{model}”。请从服务商控制台复制模型代码。\n" + msg
        if msg.startswith("HTTP 400"):
            return "请求被拒绝", "常见原因：该模型不支持图片输入，或不支持 JSON 模式（可取消勾选“JSON 模式”再试）。\n" + msg
        if msg.startswith("HTTP 429"):
            return "调用太频繁或余额不足", msg
        if msg.startswith("网络错误"):
            return "连不上接口地址", "请检查接口地址和网络（公司网络可能需要代理）。\n" + msg
    return "测试失败", msg


def test_model(base_url: str, api_key: str, model: str, use_json_mode: bool = True,
               timeout_s: float = 90, client: OpenAICompatClient | None = None,
               thinking: bool | None = None) -> TestResult:
    """用测试图调用一次模型，判断：能否连通、密钥是否有效、模型是否存在、能否看懂图片。"""
    if not base_url.strip():
        return TestResult(False, "没有填写接口地址")
    if not model.strip():
        return TestResult(False, "没有填写模型名称")
    if not api_key:
        return TestResult(False, "没有 API 密钥", "请在上方填写这个接口的 API 密钥。")
    data_url, code = make_test_image()
    c = client or OpenAICompatClient(base_url, api_key, timeout_s=timeout_s, max_retries=0,
                                     use_json_mode=use_json_mode)
    from .config import ModelProfile
    prof = ModelProfile(key="test", name=model.strip(), price_input=0, price_output=0,
                        thinking=thinking)
    msgs = [{"role": "user", "content": [
        {"type": "image_url", "image_url": {"url": data_url}},
        {"type": "text", "text": PROMPT}]}]
    t0 = time.monotonic()
    try:
        r = c.chat(prof, msgs)            # 与正式识别相同的输出额度，思考型模型才测得准
    except Exception as e:  # noqa: BLE001
        title, detail = _explain(e, model)
        return TestResult(False, title, detail, time.monotonic() - t0)
    finally:
        if client is None:
            c.close()
    base = dict(latency_s=r.latency_s, input_tokens=r.input_tokens,
                output_tokens=r.output_tokens, reply=r.content[:300])
    if not r.content.strip():
        from .vlm import empty_reply_reason
        return TestResult(False, "模型回复为空，正式识别会失败", empty_reply_reason(r), **base)
    think = (f"（含深度思考约 {r.reasoning_chars} 字，会增加耗时和费用；"
             "可把深度思考设为“关闭”再测一次对比）" if r.reasoning_chars > 200 else "")
    digits = code.split("-")[1]
    try:
        j = extract_json(r.content)
        text = str(j.get("text", ""))
        json_ok = True
    except Exception:  # noqa: BLE001
        text, json_ok = r.content, False
    if digits in text.replace(" ", ""):
        note = "" if json_ok else "（回复不是标准 JSON，软件能兼容，但建议换用支持 JSON 输出的模型）"
        return TestResult(True, "测试通过：接口连通，模型能看懂图片" + note,
                          f"测试图文字 {code}，模型读出：{text}{think}", **base)
    return TestResult(False, "接口连通，但模型没认出图片内容",
                      f"测试图文字是 {code}，模型回复：{r.content[:200]}\n"
                      "这个模型可能不支持图片输入（不是视觉模型），请换一个视觉模型。", **base)


def list_models(base_url: str, api_key: str, timeout_s: float = 20) -> list[str]:
    """调用 OpenAI 兼容的 GET /models 获取模型列表；服务商不支持时抛出异常。"""
    r = httpx.get(base_url.rstrip("/") + "/models", timeout=timeout_s,
                  headers={"Authorization": f"Bearer {api_key}"})
    if r.status_code != 200:
        raise ApiError(f"HTTP {r.status_code}: {r.text[:200]}")
    data = r.json().get("data") or []
    return sorted({str(m.get("id")) for m in data if isinstance(m, dict) and m.get("id")})
