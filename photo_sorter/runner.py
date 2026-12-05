"""批量识别：预估费用、预算控制、并发、缓存、可中断恢复。"""
from __future__ import annotations

import json
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable

from .budget import BudgetExceeded, BudgetGuard
from .config import CategoryRules, ModelProfile, Settings
from .imageprep import PreparedImage, estimate_image_tokens, prepare_image
from .prompt import build_messages, build_user_prompt, estimate_text_tokens, prompt_key
from .store import Store
from .vlm import ApiError, MockClient, OpenAICompatClient, extract_json, normalize_result


@dataclass
class PromptSpec:
    """一种识别任务的提示词规格：缓存标识、构造消息、解析结果、估算文字 token。"""
    key: str
    build: Callable[[PreparedImage, dict], list]
    parse: Callable[[str], dict]
    text_tokens: int


def classify_spec(rules: CategoryRules) -> PromptSpec:
    """V0.1 分类测试用的提示词规格。"""
    return PromptSpec(
        key=prompt_key(rules),
        build=lambda img, p: build_messages(rules, img.data_url(), p["exif_time"], p["device"]),
        parse=lambda content: normalize_result(extract_json(content), rules),
        text_tokens=estimate_text_tokens(build_user_prompt(rules, "2026-01-01 00:00:00", "X"))
        + 200,
    )


@dataclass
class Estimate:
    total: int
    cached: int
    to_call: int
    input_tokens: int
    output_tokens: int
    cost: float


def estimate(photos, model: ModelProfile, settings: Settings, rules: CategoryRules | None,
             store: Store, spec: PromptSpec | None = None) -> Estimate:
    spec = spec or classify_spec(rules)
    max_side = settings.image["max_side"]
    pv = spec.key
    out_est = settings.budget["est_output_tokens"]
    # 用该模型最近的实际输出量校准（带“深度思考”的模型输出 Token 远多于预设值）
    hist = store.avg_output_tokens(model.cache_id)
    if hist:
        out_est = max(out_est, int(hist))
    text_tok = spec.text_tokens
    cached = 0
    in_tok = 0
    uniq = {}
    for p in photos:                     # 完全重复的文件只识别一次
        uniq.setdefault(p["sha256"], p)
    photos = list(uniq.values())
    for p in photos:
        r = store.get_result(p["sha256"], model.cache_id, pv, max_side)
        if r is not None and r["status"] == "ok":
            cached += 1
            continue
        w, h = p["width"] or 4000, p["height"] or 3000
        in_tok += estimate_image_tokens(w, h, max_side, model.image_patch_px) + text_tok
    n = len(photos) - cached
    return Estimate(total=len(photos), cached=cached, to_call=n, input_tokens=in_tok,
                    output_tokens=n * out_est, cost=model.cost(in_tok, n * out_est))


@dataclass
class RunReport:
    task_id: str
    done: int = 0
    skipped_cached: int = 0
    failed: int = 0
    stopped_reason: str | None = None
    errors: list[str] = field(default_factory=list)


def make_client(settings: Settings, rules: CategoryRules, mock: bool):
    if mock:
        return MockClient(rules)
    api = settings.api
    return OpenAICompatClient(api["base_url"], settings.api_key() or "",
                              timeout_s=api.get("timeout_s", 90),
                              max_retries=api.get("max_retries", 3),
                              use_json_mode=api.get("use_json_mode", True),
                              max_tokens=int(api.get("max_tokens", 4096)))


def select_for_review(photos, model: ModelProfile, settings: Settings, rules: CategoryRules,
                      store: Store) -> list:
    """首轮结果中需复核、有冲突或失败的照片（用于交给更强模型）。"""
    max_side = settings.image["max_side"]
    pv = prompt_key(rules)
    picked = []
    for p in photos:
        r = store.get_result(p["sha256"], model.cache_id, pv, max_side)
        if r is None:
            continue
        if r["status"] != "ok":
            picked.append(p)
            continue
        res = json.loads(r["result_json"])
        if res["need_review"] or res["conflict"]:
            picked.append(p)
    return picked


def run_recognition(photos, model: ModelProfile, settings: Settings,
                    rules: CategoryRules | None, store: Store, client, mock: bool = False,
                    progress=print, stop_event: threading.Event | None = None,
                    spec: PromptSpec | None = None) -> RunReport:
    spec = spec or classify_spec(rules)
    max_side = settings.image["max_side"]
    pv = spec.key
    quality = settings.image.get("jpeg_quality", 85)
    task_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
    rep = RunReport(task_id=task_id)

    # 去掉已缓存的和同一文件（同哈希）的重复项
    todo, seen = [], set()
    for p in photos:
        if p["sha256"] in seen:
            continue
        seen.add(p["sha256"])
        r = store.get_result(p["sha256"], model.cache_id, pv, max_side)
        if r is not None and r["status"] == "ok":
            rep.skipped_cached += 1
        else:
            todo.append(p)
    if not todo:
        progress("这些照片之前已识别过，直接使用已有结果，不再花费。")
        return rep

    est = estimate(todo, model, settings, rules, store, spec)
    per_call = est.cost / max(1, est.to_call) * 1.5    # 留 50% 余量
    guard = BudgetGuard(store, settings.budget["task_limit_yuan"],
                        settings.budget["monthly_limit_yuan"], per_call, mock=mock)
    stop = stop_event if stop_event is not None else threading.Event()
    lock = threading.Lock()

    def work(p):
        if stop.is_set():
            return None
        try:
            guard.reserve()
        except BudgetExceeded as e:
            stop.set()
            with lock:
                rep.stopped_reason = str(e)
            return None
        sha = p["sha256"]
        in_tok = out_tok = 0
        cost = 0.0
        try:
            img = prepare_image(p["abs_path"], max_side, quality, sha256=sha)
            msgs = spec.build(img, p)
            if mock:
                resp = client.chat_for(sha, model, msgs)
            else:
                resp = client.chat(model, msgs)
            in_tok, out_tok = resp.input_tokens, resp.output_tokens
            cost = model.cost(in_tok, out_tok)
            store.log_call(task_id, model.cache_id, sha, in_tok, out_tok, cost, True, mock)
            try:
                if not (resp.content or "").strip():
                    from .vlm import empty_reply_reason
                    raise ValueError(empty_reply_reason(resp))
                result = spec.parse(resp.content)
                status, err = "ok", None
            except (json.JSONDecodeError, ValueError, AttributeError, TypeError, KeyError) as e:
                head = re.sub(r"\s+", " ", resp.content or "")[:200]
                result, status, err = (None, "parse_error",
                                       f"{type(e).__name__}: {e}；模型原始输出开头：{head}")
            store.save_result(sha, model.cache_id, pv, max_side, status, resp.content,
                              result, err, in_tok, out_tok, cost, resp.latency_s)
            return status, p["rel_path"], err
        except ApiError as e:
            store.log_call(task_id, model.cache_id, sha, 0, 0, 0.0, False, mock)
            store.save_result(sha, model.cache_id, pv, max_side, "api_error", None,
                              None, str(e), 0, 0, 0.0, None)
            if "HTTP 401" in str(e) or "HTTP 403" in str(e):
                stop.set()
                with lock:
                    rep.stopped_reason = f"鉴权失败，已停止：{e}"
            return "api_error", p["rel_path"], str(e)
        except Exception as e:  # 图片读取等本地错误
            return "local_error", p["rel_path"], f"{type(e).__name__}: {e}"
        finally:
            guard.settle(cost)

    progress(f"任务 {task_id}：待识别 {len(todo)} 张，已缓存 {rep.skipped_cached} 张，"
             f"预估费用 {est.cost:.4f} 元，模型 {model.name}，上传最长边 {max_side}px")
    workers = max(1, int(settings.api.get("concurrency", 3)))
    try:
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(work, p) for p in todo]
            for i, f in enumerate(as_completed(futs), 1):
                r = f.result()
                if r is None:
                    continue
                status, rel, err = r
                if status == "ok":
                    rep.done += 1
                else:
                    rep.failed += 1
                    rep.errors.append(f"{rel}: {status} {err}")
                if i % 10 == 0 or i == len(futs):
                    progress(f"  进度 {i}/{len(futs)}  成功 {rep.done}  失败 {rep.failed}  "
                             f"本次费用 {guard.task_spent:.4f} 元")
    except KeyboardInterrupt:
        stop.set()
        rep.stopped_reason = "用户中断（已完成的结果已保存，重新运行会自动跳过）"
    if stop.is_set() and not rep.stopped_reason:
        rep.stopped_reason = "已按要求停止（已完成的结果已保存，再次开始会自动跳过）"
    return rep
