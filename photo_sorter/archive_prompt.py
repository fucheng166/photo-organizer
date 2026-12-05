"""整理归档用的提示词：让模型读水印、看画面，给出 大类/位置/子部位/工序/日期。

位置与工序词表全部来自用户的归档目录树 + 业主工序要求，不写死。
修改提示词模板时升级 ARCHIVE_PROMPT_VERSION。
"""
from __future__ import annotations

import hashlib
import json

from .evaluate import norm_date
from .runner import PromptSpec
from .prompt import estimate_text_tokens
from .tree import ArchiveTree, process_key
from .vlm import _none_if_empty, extract_json

ARCHIVE_PROMPT_VERSION = "a1"

SYSTEM = """你是新能源（风电）工程资料员，负责把现场施工照片归入工序见证照片档案。
要求：
1. 先逐字读出照片上的水印文字（今日水印相机等），再结合画面内容判断。
2. 工序以画面实际施工内容为主要依据，水印中的“施工内容/工序”作为重要参考；两者明显矛盾时 conflict=true。
3. 位置编号（风机机位号如 WN05、线塔号如 NA12、道路如 6号线）主要来自水印；水印没有时，只有画面中有清楚的标识牌才可填写，否则填 null，严禁猜测。
4. 工序尽量从对应大类的工序列表中原样选择；列表中确实没有时，写一个简短规范的工序名并令 process_is_new=true。
5. 拍摄日期只取水印时间或提供的 EXIF 时间，没有就填 null，不得推测。
6. 只输出一个 JSON 对象，不要输出其他文字。"""

SCHEMA = {
    "watermark_text": "水印全部文字原文，逐行用 | 分隔；没有水印填 null",
    "category": "工程大类，必须是大类列表中的一项",
    "location": "位置编号或名称（如 WN05、NA12、6号线、主变），看不出填 null",
    "sub_part": "子部位（如 箱变）；不是子部位的照片填 null",
    "process": "工序名称",
    "process_is_new": "布尔，工序是否不在列表中",
    "shoot_date": "拍摄日期 YYYY-MM-DD，取自水印或 EXIF，没有填 null",
    "photographer": "水印中的拍摄人，没有填 null",
    "shot": "这张照片拍的要点（如 全景、坍落度测量、取样、局部钢筋间距），简短",
    "scene": "一句话描述画面实际内容",
    "reason": "判断依据：水印写了什么、画面看到什么",
    "is_construction": "布尔，是否为施工现场照片（截图、文件翻拍、无关照片为 false）",
    "conflict": "布尔，水印与画面是否矛盾",
    "need_review": "布尔，是否拿不准需要人工确认",
    "review_reason": "需人工确认的原因，没有填 null",
}


def build_context(tree: ArchiveTree) -> str:
    L = ["大类列表及各自的位置、工序："]
    for cat in tree.categories:
        L.append(f"\n【{cat}】")
        units = tree.fixed_locations(cat)
        if units:
            L.append("已有位置：" + "、".join(units))
        procs = tree.processes(cat)
        if procs:
            L.append("工序：" + "、".join(procs))
        req_locs = sorted({r.location for r in tree.requirements
                           if r.category == cat and r.location},
                          key=lambda x: units.index(x) if x in units else 999)
        for loc in req_locs:
            lp = tree.processes(cat, None, loc)
            if lp:
                L.append(f"位置“{loc}”的工序：" + "、".join(lp))
        for sp in tree.sub_parts(cat):
            sp_procs = tree.processes(cat, sp)
            if sp_procs:
                L.append(f"子部位“{sp}”的工序：" + "、".join(sp_procs))
    return "\n".join(L)


def build_user_text(context: str, exif_time: str | None, device: str | None) -> str:
    return "\n".join([
        context, "",
        f"EXIF 拍摄时间：{exif_time or '无'}",
        f"拍摄设备：{device or '未知'}", "",
        "按以下 JSON 结构输出（字段说明即取值要求）：",
        json.dumps(SCHEMA, ensure_ascii=False, indent=1),
    ])


def normalize_archive(parsed: dict, tree: ArchiveTree) -> dict:
    cats = tree.categories
    raw_cat = _none_if_empty(parsed.get("category"))
    cat = None
    if raw_cat:
        k = process_key(raw_cat)
        cat = next((c for c in cats if process_key(c) == k), None) or \
            next((c for c in cats if k and (k in process_key(c) or process_key(c) in k)), None)
    proc = _none_if_empty(parsed.get("process"))
    sub = _none_if_empty(parsed.get("sub_part"))
    # 工序对齐到词表中的标准写法
    if cat and proc:
        k = process_key(proc)
        loc = _none_if_empty(parsed.get("location"))
        cands = tree.processes(cat, sub) + (tree.processes(cat, sub, loc) if loc else [])
        std = next((p for p in cands if process_key(p) == k), None)
        if std:
            proc = std
    return {
        "watermark_text": _none_if_empty(parsed.get("watermark_text")),
        "category": cat,
        "category_raw": raw_cat,
        "location": _none_if_empty(parsed.get("location")),
        "sub_part": sub,
        "process": proc,
        "process_is_new": bool(parsed.get("process_is_new")),
        "shoot_date": norm_date(_none_if_empty(parsed.get("shoot_date"))),
        "photographer": _none_if_empty(parsed.get("photographer")),
        "shot": _none_if_empty(parsed.get("shot")),
        "scene": _none_if_empty(parsed.get("scene")),
        "reason": _none_if_empty(parsed.get("reason")),
        "is_construction": parsed.get("is_construction") is not False,
        "conflict": bool(parsed.get("conflict")),
        "need_review": bool(parsed.get("need_review")),
        "review_reason": _none_if_empty(parsed.get("review_reason")),
    }


def archive_spec(tree: ArchiveTree) -> PromptSpec:
    context = build_context(tree)
    key = ARCHIVE_PROMPT_VERSION + "-" + hashlib.sha1(
        (SYSTEM + context).encode("utf-8")).hexdigest()[:8]

    def build(img, p):
        return [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": [
                {"type": "image_url", "image_url": {"url": img.data_url()}},
                {"type": "text", "text": build_user_text(context, p.get("exif_time"),
                                                         p.get("device"))},
            ]},
        ]

    return PromptSpec(
        key=key, build=build,
        parse=lambda content: normalize_archive(extract_json(content), tree),
        text_tokens=estimate_text_tokens(SYSTEM + build_user_text(context, None, None)) + 50,
    )
