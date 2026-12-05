"""视觉模型 API 客户端（OpenAI 兼容接口）及结果解析校验。"""
from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass

import httpx

from .config import CategoryRules, ModelProfile


class ApiError(Exception):
    def __init__(self, msg: str, retryable: bool = False):
        super().__init__(msg)
        self.retryable = retryable


@dataclass
class ApiResponse:
    content: str
    input_tokens: int
    output_tokens: int
    latency_s: float
    request_id: str | None = None
    finish_reason: str | None = None
    reasoning_chars: int = 0          # 深度思考内容的字数（不参与解析）


def empty_reply_reason(resp: "ApiResponse") -> str:
    """模型回复内容为空时给出原因说明。"""
    if resp.finish_reason == "length":
        why = ("输出额度用完了" + ("，基本都耗在“深度思考”上" if resp.reasoning_chars else "") +
               "。可在“工具 → 接口与模型设置”里把该档的深度思考设为“关闭”，或换模型")
    elif resp.finish_reason in ("content_filter", "sensitive"):
        why = "被服务商的内容审核拦截"
    else:
        why = (f"结束原因 {resp.finish_reason or '未知'}；"
               "该模型可能不支持图片输入，请在“接口与模型设置”里点“测试”确认")
    return f"模型回复为空（{why}）"


class OpenAICompatClient:
    """百炼 / 其他 OpenAI 兼容视觉模型。密钥只保存在内存，不写日志。"""

    def __init__(self, base_url: str, api_key: str, timeout_s: float = 90,
                 max_retries: int = 3, use_json_mode: bool = True, max_tokens: int = 4096):
        if not api_key:
            raise ApiError("未设置 API 密钥环境变量")
        self.url = base_url.rstrip("/") + "/chat/completions"
        self.max_retries = max_retries
        self.use_json_mode = use_json_mode
        self.max_tokens = max_tokens
        self._http = httpx.Client(timeout=timeout_s,
                                  headers={"Authorization": f"Bearer {api_key}"})

    def close(self):
        self._http.close()

    def chat(self, model: ModelProfile, messages: list[dict],
             max_tokens: int | None = None) -> ApiResponse:
        """调用一次；思考型模型把输出额度用完、回复为空时，自动加大额度再试一次（费用累计）。"""
        mt = max_tokens or self.max_tokens
        r = self._chat_once(model, messages, mt)
        if not r.content.strip() and r.finish_reason == "length" and mt < 16384:
            r2 = self._chat_once(model, messages, min(mt * 4, 16384))
            r2.input_tokens += r.input_tokens
            r2.output_tokens += r.output_tokens
            r2.latency_s += r.latency_s
            r = r2
        return r

    def _chat_once(self, model: ModelProfile, messages: list[dict], max_tokens: int) -> ApiResponse:
        body = {"model": model.name, "messages": messages, "max_tokens": max_tokens,
                "temperature": 0.1}
        if self.use_json_mode:
            body["response_format"] = {"type": "json_object"}
        if getattr(model, "thinking", None) is not None:
            body["enable_thinking"] = bool(model.thinking)   # 百炼等支持的“深度思考”开关
        last: Exception | None = None
        extra = 0  # 去掉 JSON 模式的那次重试不占用常规重试次数
        for attempt in range(self.max_retries + 2):
            t0 = time.monotonic()
            try:
                r = self._http.post(self.url, json=body)
            except (httpx.TimeoutException, httpx.TransportError) as e:
                last = ApiError(f"网络错误：{type(e).__name__}", retryable=True)
            else:
                if r.status_code == 200:
                    d = r.json()
                    u = d.get("usage") or {}
                    ch = (d.get("choices") or [{}])[0]
                    msg_ = ch.get("message") or {}
                    content = msg_.get("content") or ""
                    if isinstance(content, list):     # 少数服务商按分段返回
                        content = "".join(x.get("text", "") if isinstance(x, dict) else str(x)
                                          for x in content)
                    return ApiResponse(
                        content=content,
                        finish_reason=ch.get("finish_reason"),
                        reasoning_chars=len(msg_.get("reasoning_content") or ""),
                        input_tokens=int(u.get("prompt_tokens", 0)),
                        output_tokens=int(u.get("completion_tokens", 0)),
                        latency_s=time.monotonic() - t0,
                        request_id=d.get("id"),
                    )
                msg = _safe_error_text(r)
                if (r.status_code == 400 and "response_format" in body
                        and "response_format" in msg):
                    # 服务端在 JSON 模式下生成中止：去掉 JSON 模式重试一次（输出仍按 JSON 解析）
                    body = {k: v for k, v in body.items() if k != "response_format"}
                    last = ApiError(f"HTTP {r.status_code}: {msg}", retryable=True)
                    extra = 1
                    continue
                if r.status_code == 404:
                    msg = (f"模型名称“{model.name}”在服务商处不存在（{msg}）。"
                           "请在“工具 → 接口与模型设置”里核对模型名称并点“测试”")
                retryable = r.status_code in (408, 429) or r.status_code >= 500
                last = ApiError(f"HTTP {r.status_code}: {msg}", retryable=retryable)
            if not last.retryable or attempt >= self.max_retries + extra:
                raise last
            time.sleep(min(30, 2 ** attempt + random.random()))
        raise last  # pragma: no cover


def _safe_error_text(r: httpx.Response) -> str:
    try:
        d = r.json()
        e = d.get("error") or d
        return str(e.get("message") or e.get("code") or d)[:300]
    except Exception:
        return r.text[:300]


# ---------------- 解析与校验 ----------------

def extract_json(text: str) -> dict:
    """从模型输出中取出 JSON 对象（兼容 ```json 包裹、前后多余文字、以及包在数组里的对象）。"""
    s = (text or "").strip()
    if not s:
        raise ValueError("模型回复为空")
    # 部分思考型模型把思考过程放在 <think>…</think> 里一起返回
    s = re.sub(r"<think>.*?</think>", "", s, flags=re.S).strip() or s
    m = re.search(r"```(?:json)?\s*([\[{].*[\]}])\s*```", s, re.S)
    if m:
        s = m.group(1)
    try:
        v = json.loads(s)
    except json.JSONDecodeError:
        i, j = s.find("{"), s.rfind("}")
        if i >= 0 and j > i:
            v = json.loads(s[i:j + 1])
        else:
            raise
    # 部分模型偶尔输出 [ {...} ]、["{...}"] 或把 JSON 拆成字符串数组：尽量还原出对象
    if isinstance(v, list):
        v = _object_from_list(v, s)
    if not isinstance(v, dict):
        raise ValueError(f"模型输出不是 JSON 对象：{type(v).__name__}")
    return v


def _try_object(text: str):
    """把一段文字解析成 dict；失败返回 None。"""
    t = text.strip()
    for cand in (t, t[t.find("{"):t.rfind("}") + 1] if "{" in t else ""):
        if not cand:
            continue
        try:
            v = json.loads(cand)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(v, str):          # 被二次转义的 JSON 字符串
            return _try_object(v) if v.strip() != t else None
        if isinstance(v, dict):
            return v
        if isinstance(v, list):
            d = next((x for x in v if isinstance(x, dict)), None)
            if d is not None:
                return d
    return None


def _object_from_list(items: list, raw: str) -> dict:
    """数组输出的兜底：取第一个对象；或解析字符串元素；或把字符串片段拼起来再解析。"""
    d = next((x for x in items if isinstance(x, dict)), None)
    if d is not None:
        return d
    strs = [x for x in items if isinstance(x, str)]
    for x in strs:
        d = _try_object(x)
        if d is not None:
            return d
    if strs:
        for sep in ("", "\n", ","):
            d = _try_object(sep.join(strs))
            if d is not None:
                return d
    # 数组外面还有对象（如 ["说明"] {...}）
    i, j = raw.find("{"), raw.rfind("}")
    if i >= 0 and j > i:
        d = _try_object(raw[i:j + 1])
        if d is not None:
            return d
    raise ValueError("模型输出的数组中没有 JSON 对象")


def _none_if_empty(v):
    if v is None:
        return None
    if isinstance(v, str):
        v = v.strip()
        if v.lower() in ("", "null", "none", "无", "未知", "不详", "n/a"):
            return None
    return v


def normalize_result(parsed: dict, rules: CategoryRules) -> dict:
    """把模型输出整理为标准结构，并附加程序规则判定的复核原因。

    复核判定不依赖模型自报置信度，而是看：分类是否合法、是否冲突、关键字段是否缺失等。
    """
    review: list[str] = []
    wm = parsed.get("watermark") or {}
    if not isinstance(wm, dict):
        wm = {}
    wm_out = {k: _none_if_empty(wm.get(k)) for k in
              ("text", "project_name", "shoot_time", "line", "tower_no", "part", "process",
               "photographer")}
    wm_out["present"] = bool(wm.get("present")) or bool(wm_out["text"])

    raw_primary = _none_if_empty(parsed.get("primary"))
    primary = rules.canonical_loose(raw_primary) if raw_primary else None
    if primary is None:
        review.append(f"主分类不在规则中：{raw_primary!r}")
        primary = rules.fallback_category

    secondary = []
    for s in parsed.get("secondary") or []:
        c = rules.canonical_loose(str(s))
        if c and c != primary and c not in secondary:
            secondary.append(c)

    is_construction = parsed.get("is_construction")
    if is_construction is False and primary != rules.non_construction_category:
        review.append("判定为非施工照片但主分类不是非施工类")
    conflict = bool(parsed.get("conflict"))
    if conflict:
        review.append("水印与画面冲突：" + str(parsed.get("conflict_detail") or ""))
    if parsed.get("need_review"):
        review.append("模型建议复核：" + str(parsed.get("review_reason") or ""))
    # 字段缺失只作提示，不等同于分类需复核（避免把所有无水印照片都升级给强模型）
    missing = []
    if primary != rules.non_construction_category:
        for k, name in (("line", "线路"), ("tower_no", "塔号"), ("shoot_time", "拍摄时间")):
            if not wm_out[k]:
                missing.append(name)

    return {
        "is_construction": is_construction if isinstance(is_construction, bool) else None,
        "watermark": wm_out,
        "scene": _none_if_empty(parsed.get("scene")),
        "primary": primary,
        "primary_raw": raw_primary,
        "secondary": secondary,
        "reason": _none_if_empty(parsed.get("reason")),
        "conflict": conflict,
        "conflict_detail": _none_if_empty(parsed.get("conflict_detail")),
        "need_review": bool(review),
        "review_reasons": review,
        "missing_fields": missing,
    }


# ---------------- 离线模拟（仅用于测试流程，不产生费用） ----------------

class MockClient:
    """模拟 API：根据 oracle(path) 给出的真值按固定比例产生正确/错误结果，用于离线跑通流程。"""

    def __init__(self, rules: CategoryRules, accuracy: float = 0.8):
        self.rules = rules
        self.accuracy = accuracy
        self.oracle = None  # callable(sha256) -> dict(category=..., line=..., tower_no=..., date=...)
        self.responder = None  # callable(sha256) -> dict：直接给出模拟输出（整理归档模式用）

    def close(self):
        pass

    def chat_for(self, sha256: str, model: ModelProfile, messages: list[dict]) -> ApiResponse:
        if self.responder is not None:
            text = json.dumps(self.responder(sha256), ensure_ascii=False)
            return ApiResponse(content=text, input_tokens=2500, output_tokens=len(text) // 2,
                               latency_s=0.01, request_id="mock")
        truth = self.oracle(sha256) if self.oracle else {}
        rnd = random.Random(sha256 + model.name)
        cat = truth.get("category") or self.rules.fallback_category
        if rnd.random() > self.accuracy:
            cat = rnd.choice(self.rules.names)
        has_wm = bool(truth.get("line"))
        out = {
            "is_construction": cat != self.rules.non_construction_category,
            "watermark": {
                "present": has_wm,
                "text": f"{truth.get('line')}|{truth.get('tower_no')}" if has_wm else None,
                "project_name": None,
                "shoot_time": (truth.get("date") + " 09:00") if truth.get("date") else None,
                "line": truth.get("line"), "tower_no": truth.get("tower_no"),
                "part": None, "process": None, "photographer": None,
            },
            "scene": "模拟结果", "primary": cat, "secondary": [], "reason": "模拟",
            "conflict": False, "conflict_detail": None,
            "need_review": rnd.random() < 0.1, "review_reason": "模拟复核",
        }
        text = json.dumps(out, ensure_ascii=False)
        return ApiResponse(content=text, input_tokens=1500, output_tokens=len(text) // 2,
                           latency_s=0.01, request_id="mock")
