"""提示词构建。修改提示词内容必须升级 PROMPT_VERSION（缓存键的一部分）。"""
from __future__ import annotations

import hashlib
import json

from .config import CategoryRules

PROMPT_VERSION = "v1"


def prompt_key(rules: CategoryRules) -> str:
    """缓存用的提示词标识 = 提示词版本 + 分类规则内容哈希。
    用户修改分类或判断要点后自动视为新提示词，不会误用旧缓存。"""
    blob = json.dumps([rules.project_name, [(c.name, c.hint) for c in rules.categories]],
                      ensure_ascii=False)
    return f"{PROMPT_VERSION}-{hashlib.sha1(blob.encode('utf-8')).hexdigest()[:8]}"

SYSTEM_PROMPT = """你是输变电/新能源工程施工影像资料员，负责识别现场施工照片并按给定分类规则归类。
严格要求：
1. 分类必须以照片画面中实际可见的施工内容为主要依据；水印文字只是辅助线索，不能只凭水印分类。
2. 水印中写的工序/部位与画面明显不符时，conflict 置为 true 并说明。
3. 看不清、没有依据的信息一律填 null，严禁猜测或编造。拍摄时间只能来自水印或提供的 EXIF，不得推测。
4. primary 必须从给定分类列表中原样选择一个；照片同时体现其他工序时放入 secondary。
5. 只输出一个 JSON 对象，不要输出任何其他文字。"""

OUTPUT_SCHEMA = {
    "is_construction": "布尔，是否为有效施工影像",
    "watermark": {
        "present": "布尔，是否有水印",
        "text": "水印全部文字原文（逐行用 | 分隔），无则 null",
        "project_name": "水印中的工程名称或 null",
        "shoot_time": "水印中的拍摄时间，格式 YYYY-MM-DD HH:MM，或 null",
        "line": "水印中的线路名称或 null",
        "tower_no": "水印中的塔号/桩号原文或 null",
        "part": "水印中的施工部位或 null",
        "process": "水印中的施工工序或 null",
        "photographer": "水印中的拍摄人或 null",
    },
    "scene": "一句话描述画面中实际可见的施工内容（设备、人员动作、构件状态）",
    "primary": "主分类，必须是分类列表中的一项",
    "secondary": ["辅助标签，可为空列表，元素也必须来自分类列表"],
    "reason": "分类依据：画面中哪些要素支持该分类，是否参考了水印",
    "conflict": "布尔，水印内容与画面是否矛盾",
    "conflict_detail": "矛盾说明或 null",
    "need_review": "布尔，是否需要人工复核（画面不清、难以区分、矛盾、信息不足等）",
    "review_reason": "需复核原因或 null",
}


def build_user_prompt(rules: CategoryRules, exif_time: str | None, device: str | None,
                      extra_context: str | None = None) -> str:
    lines = [f"工程：{rules.project_name}" if rules.project_name else "", "分类列表（名称：判断要点）："]
    for c in rules.categories:
        lines.append(f"- {c.name}：{c.hint}" if c.hint else f"- {c.name}")
    lines.append("")
    lines.append(f"EXIF 拍摄时间：{exif_time or '无（不得自行推测）'}")
    if device:
        lines.append(f"拍摄设备：{device}")
    if extra_context:
        lines.append(f"其他辅助信息：{extra_context}")
    lines.append("")
    lines.append("请按以下 JSON 结构输出（字段说明即取值要求）：")
    lines.append(json.dumps(OUTPUT_SCHEMA, ensure_ascii=False, indent=1))
    return "\n".join(x for x in lines if x is not None)


def build_messages(rules: CategoryRules, data_url: str, exif_time: str | None,
                   device: str | None, extra_context: str | None = None) -> list[dict]:
    return [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": data_url}},
            {"type": "text", "text": build_user_prompt(rules, exif_time, device, extra_context)},
        ]},
    ]


def estimate_text_tokens(text: str) -> int:
    """粗略估算：中文约 1 字 ≈ 1 token，其他字符约 4 个 ≈ 1 token。"""
    cjk = sum(1 for ch in text if "一" <= ch <= "鿿")
    return cjk + (len(text) - cjk) // 4 + 10
