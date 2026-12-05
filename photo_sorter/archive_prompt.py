"""整理归档用的提示词：让模型读水印、看画面，给出 大类/位置/子部位/工序/日期。

位置与工序词表全部来自用户的归档目录树 + 业主工序要求，不写死。
修改提示词模板时升级 ARCHIVE_PROMPT_VERSION。
"""
from __future__ import annotations

import hashlib
import json
import re

from .evaluate import norm_date
from .domain_hints import GUIDE
from .runner import PromptSpec
from .prompt import estimate_text_tokens
from .tree import ArchiveTree, process_key
from .vlm import _none_if_empty, extract_json

# a2：用户实测后调整——水印写明工序时作为主要依据（仍核对画面、记录冲突）；只输出名称；
#     加入易混工序区分要点；提供原文件名作为线索（水印相机导出的文件名常含施工内容）
ARCHIVE_PROMPT_VERSION = "a2"

SYSTEM = """你是新能源（风电）工程资料员，负责把现场施工照片归入工序见证照片档案。
要求：
1. 先逐字读出照片上的水印文字（今日水印相机等）。
2. 水印“施工内容/工序”明确写出了工序时，以它为主要依据，从工序列表中选最贴切的一项；同时必须核对画面，画面明显是另一道工序时 conflict=true 并在 reason 中说明。没有水印或水印没写工序时，依据画面判断，参考“易混工序区分要点”。
3. 原文件名常由水印相机按施工内容自动生成（如“2026_10_01 07_12_00 WN12风机 t2塔筒拼装.jpg”），可作为线索；与水印或画面矛盾时以水印和画面为准。
4. 位置编号（风机机位号如 WN05、线塔号如 NA12、道路如 6号线）来自水印、原文件名或画面中清楚的标识牌；都没有时填 null，严禁猜测。
5. category、process 只填名称本身，与列表中的名称一字不差，不要附带其他文字；列表中确实没有合适工序时，写一个简短规范的工序名并令 process_is_new=true。
6. 拍摄日期只取水印时间或提供的 EXIF 时间，没有就填 null，不得推测（不要用文件名里的日期）。
7. 只输出一个 JSON 对象（不要输出数组），不要输出其他文字。"""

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
    L = [GUIDE, "", "大类列表及各自的位置、工序："]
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


def build_user_text(context: str, exif_time: str | None, device: str | None,
                    file_name: str | None = None) -> str:
    return "\n".join([
        context, "",
        f"原文件名：{file_name or '无'}",
        f"EXIF 拍摄时间：{exif_time or '无'}",
        f"拍摄设备：{device or '未知'}", "",
        "按以下 JSON 结构输出（字段说明即取值要求）：",
        json.dumps(SCHEMA, ensure_ascii=False, indent=1),
    ])


def _name_only(v):
    """去掉模型在名称后附带的说明，如“基础浇筑：……”“基础浇筑（含养护）”。"""
    v = _none_if_empty(v)
    if not isinstance(v, str):
        return v
    v = v.strip().strip("'\"“”‘’「」《》[]【】 ")
    return re.split(r"[：:]", v, maxsplit=1)[0].strip() or None


def normalize_archive(parsed: dict, tree: ArchiveTree) -> dict:
    cats = tree.categories
    raw_cat = _name_only(parsed.get("category"))
    cat = None
    if raw_cat:
        k = process_key(raw_cat)
        cat = next((c for c in cats if process_key(c) == k), None) or \
            next((c for c in cats if k and (k in process_key(c) or process_key(c) in k)), None)
    proc = _name_only(parsed.get("process"))
    sub = _name_only(parsed.get("sub_part"))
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
                                                         p.get("device"), p.get("rel_path"))},
            ]},
        ]

    return PromptSpec(
        key=key, build=build,
        parse=lambda content: normalize_archive(extract_json(content), tree),
        text_tokens=estimate_text_tokens(SYSTEM + build_user_text(context, None, None)) + 50,
    )
