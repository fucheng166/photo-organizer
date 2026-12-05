"""V0.1 评估：AI 结果与人工分类对比，输出 Excel 明细与 Markdown 摘要。"""
from __future__ import annotations

import json
import re
import unicodedata
from collections import Counter, defaultdict
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill

from .store import Store


# ---------- 字段规范化 ----------

def norm_text(s: str | None) -> str | None:
    if s is None:
        return None
    s = unicodedata.normalize("NFKC", str(s)).lower()
    s = re.sub(r"[\s_\-—:：·,，。.()（）\[\]【】]", "", s)
    s = s.replace("线路", "线")
    return s or None


def norm_tower(s: str | None) -> str | None:
    """塔号规范化：'C012'、'c12#'、'C12号塔' → 'c12'；'12#' → '12'。"""
    if s is None:
        return None
    s = unicodedata.normalize("NFKC", str(s)).lower()
    s = re.sub(r"(号塔|号|塔|#)", " ", s)
    m = re.search(r"([a-z]*)\s*0*(\d+)([a-z]?)", s)
    if not m:
        return norm_text(s)
    return f"{m.group(1)}{int(m.group(2))}{m.group(3)}"


def norm_date(s: str | None) -> str | None:
    if s is None:
        return None
    s = unicodedata.normalize("NFKC", str(s))
    m = re.search(r"(\d{4})\s*[-/.年:]\s*(\d{1,2})\s*[-/.月:]\s*(\d{1,2})", s)
    if not m:
        return None
    return f"{int(m.group(1)):04d}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"


def field_match(kind: str, truth, pred) -> bool:
    f = {"tower": norm_tower, "date": norm_date}.get(kind, norm_text)
    a, b = f(truth), f(pred)
    if a is None or b is None:
        return False
    if kind in ("line", "project"):
        return a == b or a in b or b in a
    return a == b


# ---------- 评估 ----------

def _rows(store: Store, dataset: str, model: str, max_side: int,
          review_model: str | None = None, *, pv: str):
    """取照片及识别结果。指定 review_model 时，有复核结果的照片以复核结果为准，
    费用为两轮之和（用于评估“低成本模型首轮 + 强模型复核”策略）。"""
    q = """SELECT p.*, r.status, r.result_json, r.error, r.input_tokens, r.output_tokens,
                  r.cost, r.latency_s
           FROM photos p LEFT JOIN results r
             ON r.sha256=p.sha256 AND r.model=? AND r.prompt_version=? AND r.max_side=?
           WHERE p.dataset=? ORDER BY p.rel_path"""
    base = [dict(r) for r in store.conn.execute(q, (model, pv, max_side, dataset))]
    if not review_model:
        return base
    rev = {r["rel_path"]: dict(r) for r in
           store.conn.execute(q, (review_model, pv, max_side, dataset))}
    out = []
    for b in base:
        v = rev.get(b["rel_path"])
        if v and v["status"] == "ok":
            for k in ("input_tokens", "output_tokens", "cost", "latency_s"):
                v[k] = (v[k] or 0) + (b[k] or 0)
            out.append(v)
        else:
            out.append(b)
    return out


def _acc(n_ok, n):
    return f"{n_ok}/{n} = {n_ok / n:.1%}" if n else "—"


def analyze(store: Store, dataset: str, model: str, max_side: int,
            review_model: str | None = None, only_paths: set[str] | None = None, *,
            pv: str) -> dict:
    """计算评估指标（不写文件）。only_paths 用于多方案对比时限定在同一批照片上。"""
    rows = _rows(store, dataset, model, max_side, review_model, pv=pv)
    if only_paths is not None:
        rows = [r for r in rows if r["rel_path"] in only_paths]
    details = []
    for r in rows:
        res = json.loads(r["result_json"]) if r["result_json"] else None
        wm = (res or {}).get("watermark") or {}
        pred_date = norm_date(wm.get("shoot_time")) or norm_date(r["exif_time"])
        d = {
            "rel_path": r["rel_path"], "split": r["split"], "status": r["status"] or "未识别",
            "truth": r["label_category"], "pred": res["primary"] if res else None,
            "secondary": "、".join(res["secondary"]) if res else "",
            "need_review": res["need_review"] if res else None,
            "review_reasons": "；".join(res["review_reasons"]) if res else (r["error"] or ""),
            "conflict": res["conflict"] if res else None,
            "missing": "、".join(res.get("missing_fields", [])) if res else "",
            "has_wm": wm.get("present"), "wm_text": wm.get("text"),
            "t_line": r["label_line"], "p_line": wm.get("line"),
            "t_tower": r["label_tower"], "p_tower": wm.get("tower_no"),
            "t_date": r["label_date"], "p_date": pred_date,
            "date_src": ("水印" if norm_date(wm.get("shoot_time")) else
                         "EXIF" if norm_date(r["exif_time"]) else None),
            "t_project": r["label_project"], "p_project": wm.get("project_name"),
            "scene": (res or {}).get("scene"), "reason": (res or {}).get("reason"),
            "cost": r["cost"] or 0.0, "latency": r["latency_s"],
            "in_tok": r["input_tokens"] or 0, "out_tok": r["output_tokens"] or 0,
        }
        d["cat_ok"] = (d["pred"] == d["truth"]) if (res and d["truth"]) else None
        details.append(d)

    def summarize(sub):
        evald = [d for d in sub if d["cat_ok"] is not None]
        ok = sum(d["cat_ok"] for d in evald)
        auto = [d for d in evald if not d["need_review"]]
        auto_ok = sum(d["cat_ok"] for d in auto)
        s = {
            "照片数": len(sub),
            "已识别": sum(1 for d in sub if d["status"] == "ok"),
            "失败": sum(1 for d in sub if d["status"] in ("api_error", "parse_error")),
            "未识别": sum(1 for d in sub if d["status"] == "未识别"),
            "参与评估(有人工分类)": len(evald),
            "主分类准确率": _acc(ok, len(evald)),
            "主或辅助标签命中率": _acc(sum(1 for d in evald if d["cat_ok"] or
                                    (d["truth"] and d["truth"] in d["secondary"])), len(evald)),
            "需复核比例": _acc(sum(1 for d in evald if d["need_review"]), len(evald)),
            "免复核照片的准确率": _acc(auto_ok, len(auto)),
        }
        for k, name in (("line", "线路"), ("tower", "塔号"), ("date", "拍摄日期"),
                        ("project", "工程名称")):
            lab = [d for d in sub if d[f"t_{k}"] and d["status"] == "ok"]
            s[f"{name}识别准确率"] = _acc(
                sum(field_match(k, d[f"t_{k}"], d[f"p_{k}"]) for d in lab), len(lab))
        return s

    summary = {"全部": summarize(details),
               "调试集dev": summarize([d for d in details if d["split"] == "dev"]),
               "独立验证集holdout": summarize([d for d in details if d["split"] == "holdout"])}

    per_class = defaultdict(lambda: Counter())
    confusion = Counter()
    for d in details:
        if d["cat_ok"] is None:
            continue
        per_class[d["truth"]]["n"] += 1
        per_class[d["truth"]]["tp"] += d["cat_ok"]
        per_class[d["pred"]]["pred"] += 1
        if not d["cat_ok"]:
            confusion[(d["truth"], d["pred"])] += 1

    called = [d for d in details if d["status"] in ("ok", "parse_error")]
    cost_total = sum(d["cost"] for d in called)
    lat = [d["latency"] for d in called if d["latency"]]
    cost_info = {
        "识别调用张数": len(called),
        "输入Token合计": sum(d["in_tok"] for d in called),
        "输出Token合计": sum(d["out_tok"] for d in called),
        "费用合计(元)": round(cost_total, 4),
        "平均每张费用(元)": round(cost_total / len(called), 5) if called else 0,
        "每千张预计费用(元)": round(cost_total / len(called) * 1000, 2) if called else 0,
        "平均单张耗时(秒)": round(sum(lat) / len(lat), 2) if lat else None,
    }

    return {"summary": summary, "cost": cost_info, "per_class": per_class,
            "confusion": confusion, "details": details}


def evaluate(store: Store, dataset: str, model: str, max_side: int, out_dir: Path,
             review_model: str | None = None, *, pv: str) -> dict:
    a = analyze(store, dataset, model, max_side, review_model, pv=pv)
    summary, cost_info = a["summary"], a["cost"]
    per_class, confusion, details = a["per_class"], a["confusion"], a["details"]
    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{dataset}_{model}{'+' + review_model if review_model else ''}_{max_side}px_{pv}"
    xlsx = out_dir / f"评估报告_{tag}.xlsx"
    _write_xlsx(xlsx, summary, cost_info, per_class, confusion, details)
    md = out_dir / f"评估摘要_{tag}.md"
    _write_md(md, tag, summary, cost_info, per_class, confusion)
    return {"summary": summary, "cost": cost_info, "xlsx": xlsx, "md": md}


def _class_rows(per_class):
    rows = []
    for c, v in sorted(per_class.items(), key=lambda x: -x[1]["n"]):
        if not v["n"] and not v["pred"]:
            continue
        recall = v["tp"] / v["n"] if v["n"] else None
        prec = v["tp"] / v["pred"] if v["pred"] else None
        rows.append((c, v["n"], v["tp"], v["pred"],
                     f"{recall:.1%}" if recall is not None else "—",
                     f"{prec:.1%}" if prec is not None else "—"))
    return rows


def _write_xlsx(path, summary, cost_info, per_class, confusion, details):
    bold = Font(bold=True)
    wb = Workbook()
    ws = wb.active
    ws.title = "汇总"
    ws.append(["指标", *summary.keys()])
    for k in next(iter(summary.values())):
        ws.append([k, *(summary[s][k] for s in summary)])
    ws.append([])
    ws.append(["费用与速度"])
    for k, v in cost_info.items():
        ws.append([k, v])
    ws.column_dimensions["A"].width = 26
    for col in "BCD":
        ws.column_dimensions[col].width = 22

    ws = wb.create_sheet("各工序准确率")
    ws.append(["人工分类", "照片数", "识别正确", "AI判为该类数", "召回率", "精确率"])
    for row in _class_rows(per_class):
        ws.append(list(row))
    ws.column_dimensions["A"].width = 18

    ws = wb.create_sheet("易混淆")
    ws.append(["人工分类", "AI分类", "次数"])
    for (t, p), n in confusion.most_common():
        ws.append([t, p, n])

    ws = wb.create_sheet("明细")
    head = ["相对路径", "划分", "状态", "人工分类", "AI主分类", "正确", "辅助标签", "需复核",
            "复核原因", "冲突", "缺失字段", "有水印", "水印文字", "人工线路", "AI线路", "人工塔号", "AI塔号",
            "人工日期", "AI日期", "日期来源", "画面描述", "分类依据", "费用(元)", "耗时(秒)",
            "错误原因(人工填写)"]
    ws.append(head)
    red = PatternFill("solid", fgColor="FFC7CE")
    for d in details:
        ws.append([d["rel_path"], d["split"], d["status"], d["truth"], d["pred"],
                   {True: "√", False: "×", None: ""}[d["cat_ok"]], d["secondary"],
                   {True: "是", False: "否", None: ""}[d["need_review"]], d["review_reasons"],
                   {True: "是", False: "", None: ""}[d["conflict"]], d["missing"],
                   {True: "是", False: "否", None: ""}[d["has_wm"]], d["wm_text"],
                   d["t_line"], d["p_line"], d["t_tower"], d["p_tower"], d["t_date"],
                   d["p_date"], d["date_src"], d["scene"], d["reason"],
                   round(d["cost"], 5), round(d["latency"], 2) if d["latency"] else None])
        if d["cat_ok"] is False:
            for c in ws[ws.max_row][:6]:
                c.fill = red
    ws.freeze_panes = "B2"
    ws.auto_filter.ref = ws.dimensions
    ws.column_dimensions["A"].width = 45
    for c in ws[1]:
        c.font = bold
    wb.save(path)


def _write_md(path, tag, summary, cost_info, per_class, confusion):
    n_truth = sum(1 for c in per_class.values() if c["n"])
    warn = ([f"> ⚠ 只有 {n_truth} 个人工分类（照片没有按工序分文件夹），下面的准确率没有参考意义。", ""]
            if n_truth < 2 else [])
    L = [f"# V0.1 识别评估摘要：{tag}", ""] + warn + ["## 准确率", "",
         "| 指标 | " + " | ".join(summary) + " |", "|---|" + "---|" * len(summary)]
    for k in next(iter(summary.values())):
        L.append(f"| {k} | " + " | ".join(str(summary[s][k]) for s in summary) + " |")
    L += ["", "## 费用与速度", ""] + [f"- {k}：{v}" for k, v in cost_info.items()]
    L += ["", "## 各工序", "", "| 人工分类 | 照片数 | 正确 | AI判为该类 | 召回率 | 精确率 |",
          "|---|---|---|---|---|---|"]
    L += ["| " + " | ".join(str(x) for x in r) + " |" for r in _class_rows(per_class)]
    L += ["", "## 主要混淆（人工 → AI）", ""]
    L += [f"- {t} → {p}：{n} 次" for (t, p), n in confusion.most_common(15)] or ["- 无"]
    path.write_text("\n".join(L) + "\n", encoding="utf-8")


# ---------- 多方案对比 ----------

def list_runs(store: Store, dataset: str, *, pv: str) -> list[tuple[str, int]]:
    """数据集中已有识别结果的（模型, 上传分辨率）组合（仅当前提示词版本）。"""
    q = """SELECT r.model, r.max_side, COUNT(DISTINCT p.rel_path) n
           FROM photos p JOIN results r ON r.sha256=p.sha256
           WHERE p.dataset=? AND r.prompt_version=? AND r.status='ok'
           GROUP BY r.model, r.max_side ORDER BY r.model, r.max_side"""
    return [(r[0], r[1]) for r in store.conn.execute(q, (dataset, pv))]


def _ok_paths(store, dataset, model, max_side, pv):
    return {r["rel_path"] for r in _rows(store, dataset, model, max_side, pv=pv)
            if r["status"] == "ok" and r["label_category"]}


COMPARE_KEYS = ["主分类准确率", "主或辅助标签命中率", "需复核比例", "免复核照片的准确率",
                "线路识别准确率", "塔号识别准确率", "拍摄日期识别准确率"]


def compare(store: Store, dataset: str, out_dir: Path,
            combos: list[tuple[str, int, str | None]] | None = None,
            split: str | None = None, *, pv: str) -> dict:
    """在所有方案都识别过的同一批照片上对比各（模型, 分辨率[, 复核模型]）方案。"""
    if combos is None:
        combos = [(m, s, None) for m, s in list_runs(store, dataset, pv=pv)]
    if not combos:
        raise ValueError("该数据集还没有识别结果")
    common = None
    for m, s, rv in combos:
        ps = _ok_paths(store, dataset, m, s, pv)
        common = ps if common is None else common & ps
    if split:
        sp = {r["rel_path"] for r in store.photos(dataset, split)}
        common &= sp
    col = {"dev": "调试集dev", "holdout": "独立验证集holdout"}.get(split, "全部")
    rows = []
    for m, s, rv in combos:
        a = analyze(store, dataset, m, s, rv, only_paths=common, pv=pv)
        sm, c = a["summary"][col], a["cost"]
        name = f"{m}{'+' + rv if rv else ''} @{s}px"
        rows.append([name] + [sm[k] for k in COMPARE_KEYS]
                    + [c["平均每张费用(元)"], c["每千张预计费用(元)"], c["平均单张耗时(秒)"]])
    head = ["方案"] + COMPARE_KEYS + ["平均每张费用(元)", "每千张费用(元)", "平均耗时(秒)"]

    out_dir.mkdir(parents=True, exist_ok=True)
    tag = f"{dataset}_{split or 'all'}_{pv}"
    md = out_dir / f"方案对比_{tag}.md"
    L = [f"# 方案对比：{dataset}（{col}，提示词 {pv}）", "",
         f"对比照片数（所有方案都识别成功且有人工分类）：{len(common)}", "",
         "| " + " | ".join(head) + " |", "|" + "---|" * len(head)]
    L += ["| " + " | ".join(str(x) for x in r) + " |" for r in rows]
    L += ["", "注：费用为该批照片实际调用费用均值；带“+”的方案为首轮模型 + 复核模型的合并结果，费用为两轮之和。"]
    md.write_text("\n".join(L) + "\n", encoding="utf-8")
    wb = Workbook()
    ws = wb.active
    ws.title = "方案对比"
    ws.append(head)
    for r in rows:
        ws.append(r)
    ws.column_dimensions["A"].width = 34
    for c in ws[1]:
        c.font = Font(bold=True)
    xlsx = out_dir / f"方案对比_{tag}.xlsx"
    wb.save(xlsx)
    return {"n_common": len(common), "rows": rows, "head": head, "md": md, "xlsx": xlsx}
