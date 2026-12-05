"""V0.1 识别测试流程（供图形界面调用，也可脚本调用）。

用户只需：选择已分类照片文件夹 → 保存密钥 → 选择测试方案 → 开始。
其余（分类规则生成、数据集划分、缓存、预算、报告）全部自动完成。
"""
from __future__ import annotations

import hashlib
import json
import logging
import logging.handlers
import platform
import re
import threading
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path

from . import __version__
from .catgen import count_label_folders, merge_new_folders, rules_from_folders, save_rules
from .config import CategoryRules, Settings, load_categories, load_settings
from .dataset import scan_dataset
from .evaluate import compare, evaluate
from .paths import app_dir
from .domain_hints import fill_empty_hints
from .prompt import prompt_key
from .runner import estimate, make_client, run_recognition, select_for_review
from .store import Store

log = logging.getLogger("photo_sorter")


def setup_logging(work_dir: Path) -> Path:
    d = Path(work_dir) / "logs"
    d.mkdir(parents=True, exist_ok=True)
    f = d / "app.log"
    if not any(isinstance(h, logging.handlers.RotatingFileHandler) for h in log.handlers):
        h = logging.handlers.RotatingFileHandler(f, maxBytes=2_000_000, backupCount=3,
                                                 encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(h)
        log.setLevel(logging.INFO)
    return f


# 方案：首轮模型档案[+复核模型档案]
SCHEMES = {
    "flash": "低价模型",
    "plus": "标准模型",
    "max": "高级模型",
    "flash+max": "低价模型 + 疑难照片交高级模型",
    "plus+max": "标准模型 + 疑难照片交高级模型",
}

PLANS = {
    "trial": {"title": "试跑：抽 20 张，用标准模型",
              "desc": "花费很少，先确认能正常识别、结果大致靠谱。",
              "split": "dev", "limit": 20, "schemes": ["plus"]},
    "compare": {"title": "模型对比：调试集全部照片，比较三种方案",
                "desc": "找出性价比最高的方案。调试集约占样本的 70%。",
                "split": "dev", "limit": None, "schemes": ["flash", "plus", "flash+max"]},
    "final": {"title": "最终验证：独立验证集，用选定的方案",
              "desc": "用从未参与调整的照片检验真实准确率，作为最终结论。",
              "split": "holdout", "limit": None, "schemes": None},
}

ESCALATE_RATIO_GUESS = 0.3   # 尚无首轮结果时，估计需复核比例


def project_id(root: Path) -> str:
    root = Path(root).resolve()
    base = re.sub(r"[^\w一-鿿-]+", "_", root.name)[:30] or "样本"
    return f"{base}_{hashlib.sha1(str(root).encode('utf-8')).hexdigest()[:6]}"


@dataclass
class ScanSummary:
    total: int
    labeled: int
    categories: list[tuple[str, int, str]]    # (分类, 照片数, 判断要点)
    dev: int
    holdout: int
    duplicates: int
    unreadable: int
    no_exif_time: int
    unlabeled_root_photos: int
    new_categories: list[str]


class V01Project:
    def __init__(self, root: Path, settings: Settings | None = None, mock: bool = False):
        self.root = Path(root).resolve()
        self.settings = settings or load_settings()
        self.mock = mock
        self.name = project_id(self.root)
        self.dir = self.settings.work_dir / "projects" / self.name
        self.dir.mkdir(parents=True, exist_ok=True)
        self.rules_path = self.dir / "categories.yaml"
        self.state_path = self.dir / "state.json"
        self.store = Store(self.settings.work_dir / "v01.db")
        self.rules: CategoryRules | None = (load_categories(self.rules_path)
                                            if self.rules_path.exists() else None)
        setup_logging(self.settings.work_dir)
        if self.rules is not None:
            if fill_empty_hints(self.rules):  # 旧版自动生成的空判断要点按名称补上
                save_rules(self.rules, self.rules_path)
            self._reparse_cached()          # 已付费结果按新解析程序重新解析（不花钱）

    def _reparse_cached(self):
        from .runner import classify_spec
        n = self.store.reparse(prompt_key(self.rules), classify_spec(self.rules).parse)
        if n:
            log.info("已用新解析程序重新解析 %s 条缓存结果（不花钱）", n)

    def close(self):
        self.store.close()

    # ---------- 状态 ----------
    def _state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"runs": {}}

    def _mark_run(self, split: str, scheme: str):
        st = self._state()
        lst = st["runs"].setdefault(split, [])
        if scheme not in lst:
            lst.append(scheme)
        st["max_side"] = self.settings.image["max_side"]
        self.state_path.write_text(json.dumps(st, ensure_ascii=False, indent=1),
                                   encoding="utf-8")

    # ---------- ① 扫描 ----------
    def scan(self) -> ScanSummary:
        library = load_categories()
        counts = count_label_folders(self.root)
        new = []
        if self.rules is None:
            self.rules = rules_from_folders(counts, library, project_name="")
            new = [c.name for c in self.rules.categories]
        else:
            new = merge_new_folders(self.rules, counts, library)
        fill_empty_hints(self.rules)
        save_rules(self.rules, self.rules_path)
        r = scan_dataset(self.root, self.name, self.rules, self.store,
                         self.settings.raw["dataset"]["holdout_ratio"])
        photos = self.store.photos(self.name)
        per = {c.name: 0 for c in self.rules.categories}
        for p in photos:
            if p["label_category"]:
                per[p["label_category"]] = per.get(p["label_category"], 0) + 1
        st = r["stats"]
        summ = ScanSummary(
            total=len(photos), labeled=sum(1 for p in photos if p["label_category"]),
            categories=[(c.name, per.get(c.name, 0), c.hint) for c in self.rules.categories],
            dev=sum(1 for p in photos if p["split"] == "dev"),
            holdout=sum(1 for p in photos if p["split"] == "holdout"),
            duplicates=st.get("duplicate", 0), unreadable=st.get("unreadable", 0),
            no_exif_time=st.get("no_exif_time", 0),
            unlabeled_root_photos=counts.get("", 0), new_categories=new)
        log.info("扫描 %s：%s 张，%s 个分类", self.root, summ.total, len(self.rules.categories))
        return summ

    def labeled_category_count(self) -> int:
        """有人工分类照片的分类数（不含两个兜底分类）。少于 2 个时无法评估准确率。"""
        if self.rules is None:
            return 0
        skip = {self.rules.fallback_category, self.rules.non_construction_category}
        cats = {p["label_category"] for p in self.store.photos(self.name)
                if p["label_category"] and p["label_category"] not in skip}
        return len(cats)

    def update_hints(self, hints: dict[str, str], project_name: str | None = None):
        for c in self.rules.categories:
            if c.name in hints:
                c.hint = (hints[c.name] or "").strip()
        if project_name is not None:
            self.rules.project_name = project_name.strip()
        save_rules(self.rules, self.rules_path)

    # ---------- 照片选择 ----------
    def photos_for(self, split: str | None, limit: int | None = None):
        photos = [p for p in self.store.photos(self.name, split)
                  if not (p["note"] or "").startswith("无法读取") and p["label_category"]]
        return stratified_sample(photos, limit)

    # ---------- ③ 预估 ----------
    def plan_steps(self, plan: str, scheme: str | None = None) -> list[tuple[str, str]]:
        cfg = PLANS[plan]
        schemes = cfg["schemes"] or [scheme or "plus"]
        return [(cfg["split"], s) for s in schemes]

    def estimate_plan(self, plan: str, scheme: str | None = None) -> dict:
        cfg = PLANS[plan]
        photos = self.photos_for(cfg["split"], cfg["limit"])
        total, calls = 0.0, 0
        done_first: set[str] = set()
        for split, sch in self.plan_steps(plan, scheme):
            first, _, review = sch.partition("+")
            if first not in done_first:
                e = estimate(photos, self.settings.model(first), self.settings, self.rules,
                             self.store)
                total += e.cost
                calls += e.to_call
                done_first.add(first)
            if review:
                picked = select_for_review(photos, self.settings.model(first), self.settings,
                                           self.rules, self.store)
                n_guess = picked if picked else photos[:int(len(photos) * ESCALATE_RATIO_GUESS)]
                e = estimate(n_guess, self.settings.model(review), self.settings, self.rules,
                             self.store)
                total += e.cost
                calls += e.to_call
        return {"photos": len(photos), "calls": calls, "cost": total,
                "month_spent": self.store.month_spent(),
                "month_limit": self.settings.budget["monthly_limit_yuan"],
                "task_limit": self.settings.budget["task_limit_yuan"]}

    # ---------- ③ 运行 ----------
    def run_plan(self, plan: str, scheme: str | None = None, progress=print,
                 stop_event: threading.Event | None = None) -> dict:
        cfg = PLANS[plan]
        stop = stop_event or threading.Event()
        photos = self.photos_for(cfg["split"], cfg["limit"])
        client = make_client(self.settings, self.rules, self.mock)
        if self.mock:
            truth = {p["sha256"]: {"category": p["label_category"], "line": p["label_line"],
                                   "tower_no": p["label_tower"], "date": p["label_date"]}
                     for p in self.store.photos(self.name)}
            client.oracle = truth.get
        messages = []

        def say(m):
            messages.append(m)
            log.info(m)
            progress(m)

        done_first: set[str] = set()
        try:
            for split, sch in self.plan_steps(plan, scheme):
                if stop.is_set():
                    break
                first, _, review = sch.partition("+")
                if first not in done_first:
                    m = self.settings.model(first)
                    say(f"▶ {SCHEMES[first]}（{m.name}）识别 {len(photos)} 张…")
                    rep = run_recognition(photos, m, self.settings, self.rules, self.store,
                                          client, self.mock, say, stop)
                    self._report_rep(rep, say)
                    done_first.add(first)
                    self._mark_run(split, first)
                    if rep.stopped_reason:
                        break
                if review:
                    m1, m2 = self.settings.model(first), self.settings.model(review)
                    picked = select_for_review(photos, m1, self.settings, self.rules,
                                               self.store)
                    say(f"▶ 疑难照片 {len(picked)} 张交给{SCHEMES[review]}（{m2.name}）复核…")
                    if picked:
                        rep = run_recognition(picked, m2, self.settings, self.rules,
                                              self.store, client, self.mock, say, stop)
                        self._report_rep(rep, say)
                        if rep.stopped_reason:
                            break
                    self._mark_run(split, sch)
        finally:
            client.close()
        say("✔ 完成" if not stop.is_set() else "■ 已停止")
        return {"messages": messages, "stopped": stop.is_set()}

    def _report_rep(self, rep, say):
        st = self.store.task_stats(rep.task_id)
        say(f"  成功 {rep.done} 张，失败 {rep.failed} 张，沿用之前结果 {rep.skipped_cached} 张，"
            f"本步花费 {st['cost']:.4f} 元" + ("（模拟）" if self.mock else ""))
        for e in rep.errors[:5]:
            say(f"  ⚠ {e}")
        if rep.stopped_reason:
            say(f"  ■ {rep.stopped_reason}")

    # ---------- ④ 结果 ----------
    def results(self, split: str) -> dict | None:
        runs = self._state()["runs"].get(split, [])
        if not runs:
            return None
        combos = []
        for sch in runs:
            first, _, review = sch.partition("+")
            combos.append((self.settings.model(first).cache_id, self.settings.image["max_side"],
                           self.settings.model(review).cache_id if review else None))
        try:
            r = compare(self.store, self.name, self.dir / "reports", combos, split,
                        pv=prompt_key(self.rules))
        except ValueError:
            return None
        r["schemes"] = runs
        return r

    def recommend(self, split: str) -> str | None:
        """推荐方案：主分类准确率最高；与最高相差不到 2 个百分点时选每千张费用更低的。"""
        r = self.results(split)
        if not r:
            return None
        i_acc = r["head"].index("主分类准确率")
        i_cost = r["head"].index("每千张费用(元)")
        cands = []
        for sch, row in zip(r["schemes"], r["rows"]):
            acc = _ratio(row[i_acc])
            if acc is not None:
                cands.append((sch, acc, row[i_cost] or 0))
        if not cands:
            return None
        top = max(c[1] for c in cands)
        near = [c for c in cands if c[1] >= top - 0.02]
        return min(near, key=lambda c: (c[2], -c[1]))[0]

    def write_reports(self, split: str | None = None) -> list[Path]:
        """为已运行的每个方案生成详细报告（Excel + 摘要）。"""
        out = []
        pv = prompt_key(self.rules)
        seen = set()
        for sp, runs in self._state()["runs"].items():
            if split and sp != split:
                continue
            for sch in runs:
                if sch in seen:
                    continue
                seen.add(sch)
                first, _, review = sch.partition("+")
                r = evaluate(self.store, self.name, self.settings.model(first).cache_id,
                             self.settings.image["max_side"], self.dir / "reports",
                             self.settings.model(review).cache_id if review else None, pv=pv)
                out += [r["xlsx"], r["md"]]
        for sp in self._state()["runs"]:
            r = self.results(sp)
            if r:
                out += [r["xlsx"], r["md"]]
        return out

    def export_bundle(self) -> Path:
        """打包结果（不含照片）供发给开发者分析。"""
        files = self.write_reports()
        dest_dir = app_dir() / "结果包"
        dest_dir.mkdir(parents=True, exist_ok=True)
        z = dest_dir / f"结果包_{self.name}_{time.strftime('%Y%m%d-%H%M')}.zip"
        info = {
            "软件版本": __version__, "提示词": prompt_key(self.rules),
            "系统": platform.platform(), "模拟模式": self.mock,
            "照片数": len(self.store.photos(self.name)),
            "上传最长边": self.settings.image["max_side"],
            "模型": {k: {"name": m.name, "price_input": m.price_input,
                       "price_output": m.price_output}
                   for k, m in self.settings.models.items()},
            "已运行": self._state()["runs"],
            "本月API花费": round(self.store.month_spent(), 4),
        }
        with zipfile.ZipFile(z, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("说明.json", json.dumps(info, ensure_ascii=False, indent=1))
            zf.write(self.rules_path, "categories.yaml")
            for f in files:
                zf.write(f, f"reports/{f.name}")
            lf = self.settings.work_dir / "logs" / "app.log"
            if lf.exists():
                zf.write(lf, "app.log")
        log.info("导出结果包 %s", z)
        return z


def _ratio(text) -> float | None:
    m = re.match(r"\s*(\d+)/(\d+)", str(text))
    if not m or int(m.group(2)) == 0:
        return None
    return int(m.group(1)) / int(m.group(2))


def stratified_sample(photos, limit: int | None):
    """按分类轮流抽取，保证每类都有。"""
    if not limit or limit >= len(photos):
        return list(photos)
    groups: dict[str, list] = {}
    for p in photos:
        groups.setdefault(p["label_category"] or "", []).append(p)
    out, i = [], 0
    keys = sorted(groups)
    while len(out) < limit:
        added = False
        for k in keys:
            if i < len(groups[k]) and len(out) < limit:
                out.append(groups[k][i])
                added = True
        if not added:
            break
        i += 1
    return out
