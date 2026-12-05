"""根据用户已分类的文件夹自动生成分类规则，用户无需手写配置文件。"""
from __future__ import annotations

import re

from collections import Counter
from pathlib import Path

import yaml

from .config import Category, CategoryRules
from .domain_hints import keyword_hint
from .imageprep import iter_images

_PREFIX_CHARS = "0123456789.-_、 （）()"


def clean_name(folder: str) -> str:
    """去掉序号前缀：'03-混凝土浇筑' → '混凝土浇筑'。"""
    s = folder.strip().lstrip(_PREFIX_CHARS).strip()
    return s or folder.strip()


# 水印相机/相册导出时的“未分类”文件夹，不能当作人工分类
_UNLABELED = re.compile(r"默认|未分类|不归类|未归类|待分类|未整理|unsorted|uncategori[sz]ed", re.I)


def is_unlabeled_folder(name: str | None) -> bool:
    return bool(name) and bool(_UNLABELED.search(name))


def count_label_folders(root: Path) -> Counter:
    """统计每个分类文件夹（照片的直接上级文件夹）中的照片数。"""
    root = Path(root)
    c = Counter()
    for p in iter_images(root):
        rel = p.relative_to(root)
        folder = rel.parts[-2] if len(rel.parts) > 1 else ""
        c["" if is_unlabeled_folder(folder) else folder] += 1
    return c


def rules_from_folders(counts: Counter, library: CategoryRules,
                       project_name: str = "") -> CategoryRules:
    """每个文件夹作为一个分类；判断要点从内置分类库中按名称/别名匹配补全。

    同时确保存在“非施工照片”和“其他施工影像”两个兜底分类（若用户已有对应文件夹则沿用用户的名称）。
    """
    cats: dict[str, Category] = {}
    for folder, _n in sorted(counts.items(), key=lambda x: x[0]):
        if not folder:
            continue
        name = clean_name(folder)
        lib = library.canonical(name)
        hint = next((c.hint for c in library.categories if c.name == lib), "") if lib else ""
        hint = hint or keyword_hint(name)
        if name not in cats:
            cats[name] = Category(name=name, hint=hint, aliases=[])
        if folder != name and folder not in cats[name].aliases:
            cats[name].aliases.append(folder)

    def ensure(lib_name: str) -> str:
        for c in cats.values():
            if library.canonical(c.name) == lib_name:
                return c.name
        hint = next((c.hint for c in library.categories if c.name == lib_name), "")
        cats[lib_name] = Category(name=lib_name, hint=hint, aliases=[])
        return lib_name

    non_con = ensure(library.non_construction_category or "非施工照片")
    fallback = ensure(library.fallback_category or "其他施工影像")
    return CategoryRules(project_name=project_name, categories=list(cats.values()),
                         fallback_category=fallback, non_construction_category=non_con)


def save_rules(rules: CategoryRules, path: Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = {
        "project_name": rules.project_name,
        "categories": [{"name": c.name, "hint": c.hint, "aliases": c.aliases}
                       for c in rules.categories],
        "fallback_category": rules.fallback_category,
        "non_construction_category": rules.non_construction_category,
    }
    path.write_text("# 由软件根据照片文件夹自动生成，可在软件界面中修改判断要点\n"
                    + yaml.safe_dump(data, allow_unicode=True, sort_keys=False),
                    encoding="utf-8")
    return path


def merge_new_folders(rules: CategoryRules, counts: Counter, library: CategoryRules) -> list[str]:
    """样本文件夹新增了分类时，补充到已有规则中（保留用户改过的要点）。返回新增的分类名。"""
    added = []
    for folder in counts:
        if not folder or rules.canonical(folder) or rules.canonical(clean_name(folder)):
            continue
        name = clean_name(folder)
        lib = library.canonical(name)
        hint = next((c.hint for c in library.categories if c.name == lib), "") if lib else ""
        hint = hint or keyword_hint(name)
        rules.categories.append(Category(name=name, hint=hint,
                                         aliases=[folder] if folder != name else []))
        added.append(name)
    return added
