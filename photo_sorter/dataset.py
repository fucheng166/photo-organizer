"""V0.1 测试数据集：扫描用户已人工分类的照片目录，生成标注模板。"""
from __future__ import annotations

from collections import Counter
from pathlib import Path

from openpyxl import Workbook, load_workbook

from .config import CategoryRules
from .imageprep import iter_images, read_exif, sha256_file
from .store import Store

from PIL import Image

LAYOUT_FIELDS = {"category", "line", "tower", "date", "project", "*"}


def split_of(sha256: str, holdout_ratio: float) -> str:
    """按文件哈希确定性划分，保证多次运行划分一致。"""
    return "holdout" if int(sha256[:8], 16) % 1000 < holdout_ratio * 1000 else "dev"


def parse_layout(layout: str | None) -> list[str]:
    if not layout:
        return []
    parts = [p.strip() for p in layout.strip("/").split("/")]
    bad = [p for p in parts if p not in LAYOUT_FIELDS]
    if bad:
        raise ValueError(f"layout 中有未知字段 {bad}，可用：{sorted(LAYOUT_FIELDS)}")
    return parts


def scan_dataset(root: Path, dataset: str, rules: CategoryRules, store: Store,
                 holdout_ratio: float, layout: str | None = None) -> dict:
    """扫描目录。默认照片所在的直接上级文件夹名即人工分类；
    layout 可指定目录层级含义，例如 "line/tower/category"（相对 root）。"""
    root = Path(root).resolve()
    fields = parse_layout(layout)
    stats = Counter()
    unknown = Counter()
    seen_sha: dict[str, str] = {}
    for p in iter_images(root):
        rel = p.relative_to(root)
        dirs = list(rel.parts[:-1])
        labels = {"category": None, "line": None, "tower": None, "date": None, "project": None}
        if fields:
            for f, d in zip(fields, dirs):
                if f != "*":
                    labels[f] = d
        elif dirs:
            labels["category"] = dirs[-1]
        folder = labels["category"]
        from .catgen import is_unlabeled_folder
        if is_unlabeled_folder(folder):          # 如水印相机导出的“默认(不归类)”
            folder = None
        canonical = rules.canonical(folder)
        if folder and not canonical:
            unknown[folder] += 1
        sha = sha256_file(p)
        note = None
        if sha in seen_sha:
            note = f"与 {seen_sha[sha]} 完全相同"
            stats["duplicate"] += 1
        else:
            seen_sha[sha] = str(rel)
        try:
            with Image.open(p) as img:
                ex = read_exif(img)
        except Exception as e:  # 损坏或不支持的图片
            stats["unreadable"] += 1
            note = f"无法读取：{type(e).__name__}"
            ex = None
        store.upsert_photo({
            "dataset": dataset, "rel_path": rel.as_posix(), "abs_path": str(p), "sha256": sha,
            "size": p.stat().st_size,
            "width": ex.width if ex else None, "height": ex.height if ex else None,
            "exif_time": ex.shoot_time if ex else None, "device": ex.device if ex else None,
            "split": split_of(sha, holdout_ratio), "label_folder": folder,
            "label_category": canonical, "label_line": labels["line"],
            "label_tower": labels["tower"], "label_date": labels["date"],
            "label_project": labels["project"], "note": note,
        })
        stats["total"] += 1
        stats["exif_time" if ex and ex.shoot_time else "no_exif_time"] += 1
    return {"stats": dict(stats), "unknown_folders": dict(unknown)}


TEMPLATE_HEADERS = ["相对路径", "划分", "人工文件夹", "标准分类", "线路", "塔号",
                    "拍摄日期(YYYY-MM-DD)", "工程名称", "备注"]


def export_label_template(store: Store, dataset: str, out: Path) -> Path:
    wb = Workbook()
    ws = wb.active
    ws.title = "标注"
    ws.append(TEMPLATE_HEADERS)
    for r in store.photos(dataset):
        ws.append([r["rel_path"], r["split"], r["label_folder"], r["label_category"],
                   r["label_line"], r["label_tower"], r["label_date"], r["label_project"],
                   r["note"]])
    for col, w in zip("ABCDEFGHI", (50, 8, 16, 16, 12, 10, 18, 20, 30)):
        ws.column_dimensions[col].width = w
    ws.freeze_panes = "A2"
    out.parent.mkdir(parents=True, exist_ok=True)
    wb.save(out)
    return out


def import_labels(store: Store, dataset: str, xlsx: Path, rules: CategoryRules) -> dict:
    wb = load_workbook(xlsx, read_only=True)
    ws = wb.active
    rows = ws.iter_rows(values_only=True)
    header = [str(h or "").strip() for h in next(rows)]
    idx = {h: i for i, h in enumerate(header)}
    need = ["相对路径", "标准分类"]
    for n in need:
        if n not in idx:
            raise ValueError(f"标注表缺少列：{n}")

    def g(row, name):
        i = idx.get(name)
        v = row[i] if i is not None and i < len(row) else None
        if v is None:
            return None
        if hasattr(v, "strftime"):
            return v.strftime("%Y-%m-%d")
        v = str(v).strip()
        return v or None

    n_ok, bad = 0, Counter()
    for row in rows:
        rel = g(row, "相对路径")
        if not rel:
            continue
        cat_in = g(row, "标准分类")
        cat = rules.canonical(cat_in) if cat_in else None
        if cat_in and not cat:
            bad[cat_in] += 1
        store.update_labels(dataset, rel, label_category=cat, label_line=g(row, "线路"),
                            label_tower=g(row, "塔号"),
                            label_date=g(row, "拍摄日期(YYYY-MM-DD)"),
                            label_project=g(row, "工程名称"))
        n_ok += 1
    return {"updated": n_ok, "unknown_categories": dict(bad)}
