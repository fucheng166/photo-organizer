"""整理归档：把杂乱照片识别后改名复制到归档目录树中。

流程：添加待整理照片 → 与归档目录去重 → AI 识别 → 生成目标文件夹与新文件名（可人工修改）
     → 确认后复制归档（不覆盖、不动原图）→ 台账；可撤销上一批。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
import uuid
import zipfile
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

from openpyxl import Workbook
from openpyxl.styles import Font
from PIL import Image

from .archive_prompt import archive_spec
from .config import Settings, load_settings
from .evaluate import norm_date
from .imageprep import IMAGE_EXTS, read_exif, sha256_file
from .runner import estimate, make_client, run_recognition
from .store import Store
from .tree import REVIEW_DIR, ArchiveTree, _clean_dirname
from .tree import process_key as _pk

log = logging.getLogger("photo_sorter")

DEFAULT_TEMPLATE = "{部位}_{工序}_{日期}_{序号}"
TEMPLATE_HELP = ("可用：{大类} {位置} {子部位} {部位}(=位置+子部位) {工序} {日期} {序号} {原文件名}")
LEDGER_DIR = "_整理记录"

# 决策状态
READY, CONFIRM, REVIEW, SKIP, DONE = "ready", "confirm", "review", "skip", "done"
DECISION_TEXT = {READY: "可归档", CONFIRM: "需确认", REVIEW: "放复核区", SKIP: "跳过",
                 DONE: "已归档"}

ORG_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_index (
    root TEXT NOT NULL, rel_path TEXT NOT NULL, size INTEGER, mtime REAL, qhash TEXT,
    PRIMARY KEY (root, rel_path));
CREATE INDEX IF NOT EXISTS idx_ai_q ON archive_index(root, size, qhash);
CREATE TABLE IF NOT EXISTS archive_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, ts TEXT, root TEXT,
    src_path TEXT, src_name TEXT, sha256 TEXT, dest_rel TEXT, size INTEGER,
    category TEXT, location TEXT, sub_part TEXT, process TEXT, shoot_date TEXT,
    photographer TEXT, decision TEXT, note TEXT, undone INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS archive_batches (
    batch_id TEXT PRIMARY KEY, ts TEXT, root TEXT, created_dirs TEXT, undone INTEGER DEFAULT 0);
"""


def quick_hash(path: Path, size: int | None = None) -> str:
    """快速指纹：文件大小 + 头尾各 64KB 的 SHA-1。用于在上万张已归档照片中快速查重。"""
    size = size if size is not None else path.stat().st_size
    h = hashlib.sha1(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(65536))
        if size > 131072:
            f.seek(-65536, os.SEEK_END)
            h.update(f.read(65536))
    return h.hexdigest()


@dataclass
class Item:
    src: str
    name: str
    sha256: str
    size: int
    qhash: str
    source_root: str
    exif_time: str | None = None
    device: str | None = None
    width: int | None = None
    height: int | None = None
    status: str = "new"            # new / dup_archive / dup_batch / recognized / failed / unreadable
    dup_of: str | None = None
    ai: dict | None = None
    category: str | None = None
    location: str | None = None
    sub_part: str | None = None
    process: str | None = None
    date: str | None = None
    target_dir: str | None = None
    new_name: str | None = None
    decision: str = REVIEW
    notes: list[str] = field(default_factory=list)
    new_dirs: list[str] = field(default_factory=list)
    user_edited: bool = False
    archived_to: str | None = None
    spec_key: str | None = None    # 识别时使用的提示词标识（含目录树词表），变了就要重新识别

    # 供识别模块使用的字段名
    def as_photo(self) -> dict:
        return {"sha256": self.sha256, "abs_path": self.src, "exif_time": self.exif_time,
                "device": self.device, "width": self.width, "height": self.height,
                "rel_path": self.name, "label_category": None}

    @property
    def date_text(self) -> str:
        return (self.date or "").replace("-", "") or "日期不详"


class Organizer:
    def __init__(self, archive_root: Path, settings: Settings | None = None, mock: bool = False,
                 model_key: str = "plus"):
        self.root = Path(archive_root).resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(f"归档目录不存在：{self.root}")
        self.settings = settings or load_settings()
        self.mock = mock
        self.model_key = model_key
        self.store = Store(self.settings.work_dir / "v01.db")
        self.store.conn.executescript(ORG_SCHEMA)
        self.store.conn.commit()
        self.tree = ArchiveTree.scan(self.root)
        self.spec = archive_spec(self.tree)
        self.items: list[Item] = []
        self.template = DEFAULT_TEMPLATE
        self.review_unresolved = True
        self.batch_file = self.settings.work_dir / "batches" / "current.json"

    def close(self):
        self.store.close()

    def reload_tree(self):
        self.tree = ArchiveTree.scan(self.root)
        self.spec = archive_spec(self.tree)
        self.refresh_stale()

    def adopt(self, items: list[Item]) -> int:
        """换了归档目录后，把还没归档的照片接过来（识别结果按新目录树判断是否需重新识别）。"""
        have = {it.sha256 for it in self.items}
        n = 0
        for it in items:
            if it.status == "dup_archive" or it.archived_to or it.sha256 in have:
                continue
            it.target_dir = it.new_name = None
            it.new_dirs = []
            self.items.append(it)
            have.add(it.sha256)
            n += 1
        self.refresh_stale()
        return n

    def refresh_stale(self) -> int:
        """目录树/词表变化后，之前的识别结果是按旧词表做的：未人工修改的照片改为待识别。
        若新词表下已有缓存结果则直接沿用（不花钱）。"""
        n = 0
        for it in self.items:
            if it.status == "recognized" and it.spec_key != self.spec.key and not it.user_edited:
                it.status, it.ai = "new", None
                it.category = it.location = it.sub_part = it.process = None
                n += 1
        self._apply_cached_results()
        self.plan()
        return n

    def recognized_count(self) -> int:
        return sum(1 for it in self.items if it.status == "recognized")

    # ------------------------------------------------------------------ 已归档照片索引
    def index_archive(self, progress=print) -> int:
        """建立/更新归档目录照片指纹索引（只读，按 大小+修改时间 增量更新）。"""
        root = str(self.root)
        known = {r["rel_path"]: (r["size"], r["mtime"]) for r in self.store.conn.execute(
            "SELECT rel_path, size, mtime FROM archive_index WHERE root=?", (root,))}
        seen, n_new = set(), 0
        files = [p for p in self.root.rglob("*")
                 if p.is_file() and p.suffix.lower() in IMAGE_EXTS
                 and REVIEW_DIR not in p.relative_to(self.root).parts]
        rows = []
        for i, p in enumerate(files, 1):
            rel = p.relative_to(self.root).as_posix()
            seen.add(rel)
            st = p.stat()
            if known.get(rel) == (st.st_size, st.st_mtime):
                continue
            try:
                rows.append((root, rel, st.st_size, st.st_mtime, quick_hash(p, st.st_size)))
                n_new += 1
            except OSError:
                continue
            if i % 500 == 0:
                progress(f"正在读取归档目录中的照片指纹 {i}/{len(files)}…")
        with self.store._lock:
            self.store.conn.executemany(
                "INSERT OR REPLACE INTO archive_index VALUES (?,?,?,?,?)", rows)
            gone = [(root, r) for r in known if r not in seen]
            self.store.conn.executemany(
                "DELETE FROM archive_index WHERE root=? AND rel_path=?", gone)
            self.store.conn.commit()
        progress(f"归档目录共 {len(files)} 张照片（新增或变化 {n_new} 张已建立指纹）。")
        return len(files)

    def _archived_match(self, size: int, qh: str) -> str | None:
        r = self.store.conn.execute(
            "SELECT rel_path FROM archive_index WHERE root=? AND size=? AND qhash=? LIMIT 1",
            (str(self.root), size, qh)).fetchone()
        return r[0] if r else None

    # ------------------------------------------------------------------ 添加待整理照片
    def add_sources(self, paths: list[Path], progress=print) -> dict:
        """添加文件、文件夹（含子文件夹）或 ZIP 压缩包。原文件只读。"""
        files: list[tuple[Path, str]] = []
        for p in map(Path, paths):
            if p.is_dir():
                files += [(f, str(p)) for f in sorted(p.rglob("*"))
                          if f.is_file() and f.suffix.lower() in IMAGE_EXTS]
            elif p.suffix.lower() == ".zip":
                d = self._extract_zip(p)
                files += [(f, str(p)) for f in sorted(d.rglob("*"))
                          if f.is_file() and f.suffix.lower() in IMAGE_EXTS]
            elif p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                files.append((p, str(p.parent)))
        known_src = {it.src for it in self.items}
        by_sha = {it.sha256: it for it in self.items}
        stats = {"added": 0, "dup_batch": 0, "dup_archive": 0, "unreadable": 0, "already": 0}
        for i, (f, root) in enumerate(files, 1):
            if str(f) in known_src:
                stats["already"] += 1
                continue
            try:
                size = f.stat().st_size
                sha = sha256_file(f)
                qh = quick_hash(f, size)
                it = Item(src=str(f), name=f.name, sha256=sha, size=size, qhash=qh,
                          source_root=root)
                with Image.open(f) as im:
                    ex = read_exif(im)
                it.exif_time, it.device, it.width, it.height = (ex.shoot_time, ex.device,
                                                                ex.width, ex.height)
            except Exception as e:  # 损坏或不支持的文件
                it = Item(src=str(f), name=f.name, sha256="", size=0, qhash="",
                          source_root=root, status="unreadable", decision=SKIP,
                          notes=[f"无法读取：{type(e).__name__}"])
                stats["unreadable"] += 1
                self.items.append(it)
                continue
            if sha in by_sha:
                it.status, it.dup_of, it.decision = "dup_batch", by_sha[sha].src, SKIP
                it.notes = [f"与本批 {Path(by_sha[sha].src).name} 完全相同"]
                stats["dup_batch"] += 1
            else:
                hit = self._archived_match(size, qh) or self._logged_match(sha)
                if hit:
                    it.status, it.dup_of, it.decision = "dup_archive", hit, SKIP
                    it.notes = [f"归档目录中已有：{hit}"]
                    stats["dup_archive"] += 1
                else:
                    by_sha[sha] = it
            self.items.append(it)
            stats["added"] += 1
            if i % 50 == 0:
                progress(f"正在读取照片 {i}/{len(files)}…")
        self._apply_cached_results()
        self.plan()
        self.save_batch()
        return stats

    def _logged_match(self, sha: str) -> str | None:
        r = self.store.conn.execute(
            "SELECT dest_rel FROM archive_log WHERE root=? AND sha256=? AND undone=0 LIMIT 1",
            (str(self.root), sha)).fetchone()
        return r[0] if r else None

    def _extract_zip(self, z: Path) -> Path:
        dest = self.settings.work_dir / "unzipped" / hashlib.sha1(
            str(z.resolve()).encode("utf-8")).hexdigest()[:12]
        if not dest.exists():
            dest.mkdir(parents=True)
            with zipfile.ZipFile(z) as zf:
                for info in zf.infolist():
                    name = info.filename
                    if not (info.flag_bits & 0x800):      # 非 UTF-8 文件名（Windows 压缩包常见）
                        try:
                            name = name.encode("cp437").decode("gbk")
                        except (UnicodeEncodeError, UnicodeDecodeError):
                            pass
                    target = (dest / name).resolve()
                    if not str(target).startswith(str(dest.resolve())) or info.is_dir():
                        continue                         # 防止路径穿越
                    target.parent.mkdir(parents=True, exist_ok=True)
                    with zf.open(info) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
        return dest

    def clear(self):
        self.items = []
        self.save_batch()

    # ------------------------------------------------------------------ 识别
    def pending_items(self) -> list[Item]:
        return [it for it in self.items if it.status in ("new", "failed")]

    def estimate(self) -> dict:
        todo = [it.as_photo() for it in self.pending_items()]
        model = self.settings.model(self.model_key)
        e = estimate(todo, model, self.settings, None, self.store, self.spec)
        return {"photos": len(todo), "calls": e.to_call, "cost": e.cost,
                "month_spent": self.store.month_spent(),
                "month_limit": self.settings.budget["monthly_limit_yuan"],
                "task_limit": self.settings.budget["task_limit_yuan"], "model": model.name}

    def recognize(self, progress=print, stop_event: threading.Event | None = None) -> dict:
        todo = self.pending_items()
        if not todo:
            progress("没有需要识别的照片。")
            return {"done": 0}
        model = self.settings.model(self.model_key)
        client = make_client(self.settings, None, self.mock)
        if self.mock:
            client.responder = self._mock_response
        try:
            rep = run_recognition([it.as_photo() for it in todo], model, self.settings, None,
                                  self.store, client, self.mock, progress, stop_event, self.spec)
        finally:
            client.close()
        self._apply_cached_results()
        self.save_batch()
        st = self.store.task_stats(rep.task_id)
        msg = (f"识别完成：成功 {rep.done} 张，失败 {rep.failed} 张，沿用之前结果 "
               f"{rep.skipped_cached} 张，花费 {st['cost']:.4f} 元" + ("（模拟）" if self.mock else ""))
        progress(msg)
        if rep.stopped_reason:
            progress("■ " + rep.stopped_reason)
        for e in rep.errors[:5]:
            progress("⚠ " + e)
        return {"done": rep.done, "failed": rep.failed, "stopped": rep.stopped_reason,
                "cost": st["cost"]}

    def _apply_cached_results(self):
        model = self.settings.model(self.model_key)
        changed = False
        for it in self.items:
            if it.status not in ("new", "failed"):
                continue
            r = self.store.get_result(it.sha256, model.name, self.spec.key,
                                      self.settings.image["max_side"])
            if r is None:
                continue
            if r["status"] == "ok":
                it.ai = json.loads(r["result_json"])
                it.status = "recognized"
                it.spec_key = self.spec.key
                if not it.user_edited:
                    it.category = it.ai.get("category")
                    it.location = it.ai.get("location")
                    it.sub_part = it.ai.get("sub_part")
                    it.process = it.ai.get("process")
                    it.date = it.ai.get("shoot_date") or norm_date(it.exif_time)
            else:
                it.status = "failed"
                it.notes = [f"识别失败：{r['error'] or r['status']}"]
            changed = True
        if changed:
            self.plan()

    def _mock_response(self, sha: str) -> dict:
        """模拟模式：从目录树中随机挑一个位置和工序（结果无意义，仅供熟悉操作）。"""
        import random
        rnd = random.Random(sha)
        cats = [c for c in self.tree.categories if self.tree.unit_nodes(c)] or ["风力发电机组"]
        cat = rnd.choice(cats)
        units = [n.name for n in self.tree.unit_nodes(cat)] or ["WN01"]
        procs = self.tree.processes(cat) or ["基础浇筑"]
        loc = rnd.choice(units) if rnd.random() > 0.1 else None
        return {"watermark_text": f"模拟水印|{loc}", "category": cat, "location": loc,
                "sub_part": None, "process": rnd.choice(procs), "process_is_new": False,
                "shoot_date": "2026-12-0" + str(rnd.randint(1, 5)), "photographer": None,
                "shot": "全景", "scene": "模拟结果", "reason": "模拟", "is_construction": True,
                "conflict": False, "need_review": rnd.random() < 0.15, "review_reason": "模拟"}

    # ------------------------------------------------------------------ 决策与命名
    def plan(self):
        """根据识别结果/人工修改，计算每张照片的目标文件夹、决策与新文件名。"""
        for it in self.items:
            if it.status in ("dup_archive", "dup_batch", "unreadable") or it.decision == DONE:
                continue
            if it.status == "new":
                it.decision, it.target_dir, it.notes = REVIEW, None, ["尚未识别"]
                continue
            if it.status == "failed" and not it.user_edited:
                it.decision, it.target_dir = REVIEW, None
                continue
            notes: list[str] = []
            ai = it.ai or {}
            res = self.tree.resolve(it.category, it.location, it.sub_part, it.process)
            it.target_dir, it.new_dirs = res.rel_dir, res.new_dirs
            if res.location:
                it.location = res.location        # 统一成归档目录里的标准写法
            notes += res.notes
            if res.rel_dir is None:
                decision = REVIEW
            elif res.status == "new_folder":
                # 只是在已有位置下新建一个“词表里已有的工序”文件夹 → 常规情况，直接可归档；
                # 新位置、新大类或词表外的工序 → 需人工确认
                vocab = {_pk(x) for x in self.tree.processes(it.category, it.sub_part)
                         + self.tree.processes(it.category, it.sub_part, it.location)}
                only_proc = (res.new_dirs == [res.rel_dir] and _pk(it.process) in vocab)
                decision = READY if only_proc else CONFIRM
            elif res.status == "ok":
                decision = READY
            else:
                decision = CONFIRM
            if not it.user_edited:
                if ai and not ai.get("is_construction", True):
                    decision, notes = REVIEW, notes + ["AI 判断不是施工照片"]
                ai = ai or {}
                if ai.get("conflict"):
                    notes.append("水印与画面不一致")
                    decision = CONFIRM if decision == READY else decision
                if ai.get("need_review"):
                    notes.append("AI 拿不准：" + (ai.get("review_reason") or ""))
                    decision = CONFIRM if decision == READY else decision
            elif res.rel_dir is not None:
                decision = READY      # 人工确认/修改过的，直接可归档
            if not it.date:
                notes.append("拍摄日期不详")
            it.decision, it.notes = decision, notes
        self._assign_names()

    def _render(self, it: Item, seq: str) -> str:
        part = it.location or ""
        if it.sub_part:
            part = f"{part}_{it.sub_part}" if part else it.sub_part
        vals = {"大类": it.category or "", "位置": it.location or "", "子部位": it.sub_part or "",
                "部位": part, "工序": it.process or "", "日期": it.date_text, "序号": seq,
                "原文件名": Path(it.name).stem}
        s = self.template
        for k, v in vals.items():
            if k == "序号":
                continue
            s = s.replace("{" + k + "}", _clean_dirname(v) if v else "")
        s = s.replace("{序号}", seq)          # 序号占位符不能被清理
        s = re.sub(r"_+", "_", s).strip("_ ")
        return s or Path(it.name).stem

    def _assign_names(self):
        """分配序号：同一文件夹、同一名称前缀下接着已有文件的最大序号往后编。"""
        used: dict[tuple[str, str], int] = {}
        groups: dict[str, list[Item]] = {}
        for it in self.items:
            if it.decision in (READY, CONFIRM) and it.target_dir:
                groups.setdefault(it.target_dir, []).append(it)
            elif it.decision != DONE:
                it.new_name = None
        for tdir, its in groups.items():
            its.sort(key=lambda x: (x.date or "9999", x.exif_time or "", x.name))
            existing = self._existing_names(tdir)
            for it in its:
                ext = Path(it.name).suffix.lower()
                prefix = self._render(it, "\0")
                key = (tdir, prefix)
                if key not in used:
                    used[key] = _max_seq(existing, prefix)
                used[key] += 1
                it.new_name = prefix.replace("\0", f"{used[key]:03d}") + ext

    def _existing_names(self, tdir: str) -> list[str]:
        d = self.root / tdir
        try:
            return [p.name for p in d.iterdir() if p.is_file()]
        except OSError:
            return []

    def set_fields(self, indices: list[int], **fields):
        """人工修改（批量）。fields 可含 category/location/sub_part/process/date。"""
        for i in indices:
            it = self.items[i]
            if it.decision == DONE or it.status in ("dup_archive", "unreadable"):
                continue
            for k, v in fields.items():
                setattr(it, k, (v or None) if isinstance(v, str) else v)
            it.user_edited = True
            if it.status == "dup_batch":
                continue
            if it.status in ("new", "failed"):
                it.status = "failed"     # 未识别但人工指定了，按人工结果归档
        self.plan()
        self.save_batch()

    def confirm(self, indices: list[int]):
        """确认选中的“需确认”照片按当前结果归档。"""
        for i in indices:
            it = self.items[i]
            if it.decision == CONFIRM and it.target_dir:
                it.user_edited = True
        self.plan()
        self.save_batch()

    def set_skip(self, indices: list[int], skip: bool = True):
        for i in indices:
            it = self.items[i]
            if it.decision == DONE:
                continue
            if skip:
                it.decision = SKIP
                it.notes = ["人工设为不归档"]
            else:
                it.decision = REVIEW
        if not skip:
            self.plan()
        self._assign_names()
        self.save_batch()

    def set_template(self, template: str):
        self.template = template.strip() or DEFAULT_TEMPLATE
        self._assign_names()
        self.save_batch()

    def counts(self) -> dict:
        c = {k: 0 for k in DECISION_TEXT}
        for it in self.items:
            if it.status != "new":           # 未识别的单独计数，不算进“放复核区”
                c[it.decision] = c.get(it.decision, 0) + 1
        c["total"] = len(self.items)
        c["unrecognized"] = sum(1 for it in self.items if it.status == "new")
        return c

    # ------------------------------------------------------------------ 归档
    def archive(self, progress=print) -> dict:
        """复制归档。只复制“可归档”的；“需确认/放复核区”的按设置复制到 人工复核区。"""
        self.plan()
        batch_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        created_dirs: list[str] = []
        res = {"archived": 0, "review": 0, "errors": [], "batch_id": batch_id}
        review_sub = f"{REVIEW_DIR}/{time.strftime('%Y%m%d-%H%M')}"
        todo = [it for it in self.items if it.decision == READY or
                (self.review_unresolved and it.decision in (CONFIRM, REVIEW)
                 and it.status not in ("unreadable", "new"))]     # 未识别的留在列表里，等识别
        for i, it in enumerate(todo, 1):
            to_review = it.decision != READY
            tdir = review_sub if to_review else it.target_dir
            name = it.name if to_review else it.new_name
            try:
                dest_rel = self._copy(Path(it.src), tdir, name, it.sha256, created_dirs)
            except Exception as e:
                res["errors"].append(f"{it.name}: {type(e).__name__}: {e}")
                log.exception("归档失败 %s", it.src)
                continue
            it.archived_to = dest_rel
            self._log(batch_id, it, dest_rel, "复核区" if to_review else "已归档")
            it.decision = DONE
            res["review" if to_review else "archived"] += 1
            if i % 20 == 0:
                progress(f"正在复制 {i}/{len(todo)}…")
        with self.store._lock:
            self.store.conn.execute(
                "INSERT INTO archive_batches VALUES (?,?,?,?,0)",
                (batch_id, datetime.now().isoformat(timespec="seconds"), str(self.root),
                 json.dumps(created_dirs, ensure_ascii=False)))
            self.store.conn.commit()
        try:
            res["ledger"] = str(self.export_ledger())
        except Exception as e:
            res["errors"].append(f"台账写入失败：{e}")
        self.reload_tree()
        self.index_archive(progress=lambda m: None)
        self.save_batch()
        log.info("归档批次 %s：归档 %s，复核区 %s，错误 %s", batch_id, res["archived"],
                 res["review"], len(res["errors"]))
        return res

    def _copy(self, src: Path, tdir: str, name: str, sha: str, created_dirs: list) -> str:
        d = self.root / tdir
        # 记录本次新建的文件夹（撤销时如为空则删除）
        p, missing = d, []
        while not p.exists() and p != self.root:
            missing.append(p)
            p = p.parent
        d.mkdir(parents=True, exist_ok=True)
        created_dirs += [m.relative_to(self.root).as_posix() for m in missing]
        stem, ext = Path(name).stem, Path(name).suffix
        dest = d / name
        n = 1
        while dest.exists():                    # 绝不覆盖已有文件
            n += 1
            dest = d / f"{stem}({n}){ext}"
        tmp = dest.with_name(dest.name + ".part")
        shutil.copy2(src, tmp)                  # 只读源文件；保留修改时间
        if sha and sha256_file(tmp) != sha:
            tmp.unlink(missing_ok=True)
            raise IOError("复制后校验不一致")
        if dest.exists():
            tmp.unlink(missing_ok=True)
            raise FileExistsError(str(dest))
        os.rename(tmp, dest)
        return dest.relative_to(self.root).as_posix()

    def _log(self, batch_id, it: Item, dest_rel, decision):
        ai = it.ai or {}
        with self.store._lock:
            self.store.conn.execute(
                "INSERT INTO archive_log (batch_id, ts, root, src_path, src_name, sha256, "
                "dest_rel, size, category, location, sub_part, process, shoot_date, "
                "photographer, decision, note) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (batch_id, datetime.now().isoformat(timespec="seconds"), str(self.root),
                 it.src, it.name, it.sha256, dest_rel, it.size, it.category, it.location,
                 it.sub_part, it.process, it.date, ai.get("photographer"), decision,
                 "；".join(it.notes) + ((" | " + ai["scene"]) if ai.get("scene") else "")))
            self.store.conn.commit()

    def last_batch(self) -> dict | None:
        r = self.store.conn.execute(
            "SELECT * FROM archive_batches WHERE root=? AND undone=0 ORDER BY ts DESC LIMIT 1",
            (str(self.root),)).fetchone()
        if not r:
            return None
        n = self.store.conn.execute(
            "SELECT COUNT(*) FROM archive_log WHERE batch_id=? AND undone=0",
            (r["batch_id"],)).fetchone()[0]
        return {"batch_id": r["batch_id"], "ts": r["ts"], "files": n}

    def undo_last(self) -> dict:
        """撤销上一批：删除本软件复制进去的文件（校验内容一致才删），删除本批新建的空文件夹。"""
        b = self.last_batch()
        if not b:
            return {"removed": 0, "kept": 0}
        removed = kept = 0
        rows = self.store.conn.execute(
            "SELECT id, dest_rel, sha256, src_path FROM archive_log WHERE batch_id=? AND undone=0",
            (b["batch_id"],)).fetchall()
        for r in rows:
            f = self.root / r["dest_rel"]
            if f.exists() and (not r["sha256"] or sha256_file(f) == r["sha256"]):
                f.unlink()
                removed += 1
            else:
                kept += 1
        created = json.loads(self.store.conn.execute(
            "SELECT created_dirs FROM archive_batches WHERE batch_id=?",
            (b["batch_id"],)).fetchone()[0])
        for rel in sorted(created, key=lambda x: -x.count("/")):
            d = self.root / rel
            try:
                d.rmdir()                       # 只删除空文件夹
            except OSError:
                pass
        with self.store._lock:
            self.store.conn.execute("UPDATE archive_log SET undone=1 WHERE batch_id=?",
                                    (b["batch_id"],))
            self.store.conn.execute("UPDATE archive_batches SET undone=1 WHERE batch_id=?",
                                    (b["batch_id"],))
            self.store.conn.commit()
        srcs = {r["src_path"] for r in rows}
        for it in self.items:
            if it.src in srcs and it.decision == DONE:
                it.archived_to = None
                it.decision = REVIEW
        self.plan()
        self.reload_tree()
        self.index_archive(progress=lambda m: None)
        try:
            self.export_ledger()
        except Exception:
            pass
        self.save_batch()
        return {"removed": removed, "kept": kept}

    def export_ledger(self) -> Path:
        """导出影像台账（本软件归档过的全部照片）到 归档目录/_整理记录/影像台账.xlsx。"""
        rows = self.store.conn.execute(
            "SELECT * FROM archive_log WHERE root=? AND undone=0 ORDER BY id",
            (str(self.root),)).fetchall()
        wb = Workbook()
        ws = wb.active
        ws.title = "影像台账"
        head = ["序号", "工程大类", "位置", "子部位", "工序", "拍摄日期", "拍摄人", "照片来源",
                "原始文件名", "归档文件名", "存储路径", "复核状态", "归档时间", "备注"]
        ws.append(head)
        for i, r in enumerate(rows, 1):
            ws.append([i, r["category"], r["location"], r["sub_part"], r["process"],
                       r["shoot_date"], r["photographer"], str(Path(r["src_path"]).parent),
                       r["src_name"], Path(r["dest_rel"]).name,
                       str(Path(r["dest_rel"]).parent), r["decision"], r["ts"], r["note"]])
        for c in ws[1]:
            c.font = Font(bold=True)
        for col, w in zip("ABCDEFGHIJKLMN", (6, 12, 12, 8, 20, 11, 8, 30, 28, 30, 40, 8, 18, 40)):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        d = self.root / LEDGER_DIR
        d.mkdir(exist_ok=True)
        out = d / "影像台账.xlsx"
        try:
            wb.save(out)
        except PermissionError:               # 台账正被 Excel 打开
            out = d / f"影像台账_{time.strftime('%Y%m%d-%H%M%S')}.xlsx"
            wb.save(out)
        return out

    # ------------------------------------------------------------------ 批次保存/恢复
    def save_batch(self):
        self.batch_file.parent.mkdir(parents=True, exist_ok=True)
        data = {"root": str(self.root), "template": self.template,
                "model_key": self.model_key,
                "items": [asdict(it) for it in self.items if it.decision != DONE]}
        tmp = self.batch_file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.batch_file)

    def load_batch(self) -> int:
        if not self.batch_file.exists():
            return 0
        data = json.loads(self.batch_file.read_text(encoding="utf-8"))
        if data.get("root") != str(self.root):
            return 0
        self.template = data.get("template") or DEFAULT_TEMPLATE
        fields = set(Item.__dataclass_fields__)
        self.items = [Item(**{k: v for k, v in d.items() if k in fields})
                      for d in data.get("items", []) if Path(d["src"]).exists()]
        self.refresh_stale()
        return len(self.items)


def _max_seq(names: list[str], prefix: str) -> int:
    """已有文件名中，与 prefix（含 \\0 序号占位）同格式的最大序号。"""
    a, _, b = prefix.partition("\0")
    pat = re.compile(re.escape(a) + r"(\d{1,4})" + re.escape(b) + r"(?:\(\d+\))?\.[^.]+$")
    best = 0
    for n in names:
        m = pat.match(n)
        if m:
            best = max(best, int(m.group(1)))
    return best
