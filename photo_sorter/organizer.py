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
import zlib
from dataclasses import asdict, dataclass, field, replace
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
READY, CONFIRM, REVIEW, SKIP = "ready", "confirm", "review", "skip"
DONE, SENT = "done", "sent"              # 已正式归档 / 已送人工复核（都已复制，本批不再处理）
FINISHED = (DONE, SENT)
DECISION_TEXT = {READY: "可归档", CONFIRM: "需确认", REVIEW: "放复核区", SKIP: "跳过",
                 DONE: "已正式归档", SENT: "已送人工复核"}
# 台账“归档状态”列的写法（旧版本写的是 已归档 / 复核区）
LOG_FORMAL, LOG_REVIEW = "已正式归档", "已送人工复核"
LEGACY_LOG_TEXT = {"已归档": LOG_FORMAL, "复核区": LOG_REVIEW}

ORG_SCHEMA = """
CREATE TABLE IF NOT EXISTS archive_index (
    root TEXT NOT NULL, rel_path TEXT NOT NULL, size INTEGER, mtime REAL, qhash TEXT,
    PRIMARY KEY (root, rel_path));
CREATE INDEX IF NOT EXISTS idx_ai_q ON archive_index(root, size, qhash);
CREATE TABLE IF NOT EXISTS archive_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, ts TEXT, root TEXT,
    src_path TEXT, src_name TEXT, sha256 TEXT, dest_rel TEXT, size INTEGER,
    category TEXT, location TEXT, sub_part TEXT, process TEXT, shoot_date TEXT,
    photographer TEXT, decision TEXT, note TEXT, undone INTEGER DEFAULT 0,
    origin_kind TEXT, origin_container TEXT, origin_rel TEXT);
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


def origin_text(kind: str | None, container: str | None, rel: str | None,
                fallback: str = "") -> str:
    """台账/界面显示的照片来源：样例照片.zip → 某班组/施工照片_01.jpg；文件夹 → 相对路径。"""
    if kind == "zip" and container:
        return f"{Path(container).name} → {rel}"
    if kind == "folder" and container:
        return f"{container} → {rel}"
    if kind == "file" and container:
        return str(Path(container) / (rel or ""))
    return fallback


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
    spec_key: str | None = None    # 识别时使用的提示词标识（含目录树词表）
    vocab_key: str | None = None   # 识别时的大类结构；大类结构变了（如换归档目录）才需要重新识别
    # 真实来源（ZIP 记录压缩包路径 + 包内相对路径；文件夹记录导入根目录 + 相对路径）
    origin_kind: str | None = None        # zip / folder / file
    origin_container: str | None = None
    origin_rel: str | None = None

    # 供识别模块使用的字段名
    def as_photo(self) -> dict:
        return {"sha256": self.sha256, "abs_path": self.src, "exif_time": self.exif_time,
                "device": self.device, "width": self.width, "height": self.height,
                "rel_path": self.name, "label_category": None}

    @property
    def origin(self) -> str:
        return origin_text(self.origin_kind, self.origin_container, self.origin_rel, self.src)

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
        cols = {r[1] for r in self.store.conn.execute("PRAGMA table_info(archive_log)")}
        for c in ("origin_kind", "origin_container", "origin_rel"):   # 旧版数据库补列
            if c not in cols:
                self.store.conn.execute(f"ALTER TABLE archive_log ADD COLUMN {c} TEXT")
        self.store.conn.commit()
        self.tree = ArchiveTree.scan(self.root)
        self.spec = archive_spec(self.tree)
        self.vocab_key = self._vocab_key()
        try:                                  # 已付费的结果按当前解析程序重新解析（不花钱）
            self.store.reparse(self.spec.key, self.spec.parse)
        except Exception:  # noqa: BLE001
            log.exception("重新解析缓存结果失败")
        self.items: list[Item] = []
        self.template = DEFAULT_TEMPLATE
        self.review_unresolved = True
        self.batch_file = self.settings.work_dir / "batches" / "current.json"

    def close(self):
        self.store.close()

    def _vocab_key(self) -> str:
        """大类结构标识。归档时新建工序/位置文件夹不改变它，换成别的归档目录或空目录才会变。"""
        cats = [c for c in self.tree.top.children]
        return hashlib.sha1(json.dumps(cats, ensure_ascii=False).encode()).hexdigest()[:8]

    def reload_tree(self):
        self.tree = ArchiveTree.scan(self.root)
        self.spec = archive_spec(self.tree)
        self.vocab_key = self._vocab_key()
        self.refresh_stale()

    def adopt(self, items: list[Item]) -> int:
        """换了归档目录后，把还没归档的照片接过来（识别结果按新目录树判断是否需重新识别）。"""
        have = {it.sha256 for it in self.items}
        n = 0
        for it in items:
            if it.status == "dup_archive" or it.archived_to or (it.sha256 and it.sha256 in have):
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
            if it.status != "recognized" or it.user_edited or it.decision in FINISHED:
                continue
            stale = (it.vocab_key != self.vocab_key if it.vocab_key
                     else it.spec_key != self.spec.key)      # 旧版本记录只有 spec_key
            if stale:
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
        # (文件, source_root, 来源类型, 来源容器, 相对路径)
        files: list[tuple[Path, str, str, str, str]] = []
        stats = {"added": 0, "dup_batch": 0, "dup_archive": 0, "unreadable": 0, "already": 0,
                 "unreadable_names": [], "bad_zip": []}
        for p in map(Path, paths):
            if p.is_dir():
                files += [(f, str(p), "folder", str(p), f.relative_to(p).as_posix())
                          for f in sorted(p.rglob("*"))
                          if f.is_file() and f.suffix.lower() in IMAGE_EXTS]
            elif p.suffix.lower() == ".zip":
                try:
                    d = self._extract_zip(p)
                except Exception as e:
                    log.warning("压缩包无法打开 %s: %s", p, e)
                    stats["bad_zip"].append(f"{p.name}（{e}）")
                    continue
                zp = str(p.resolve())
                for name in self.zip_bad_members(p):
                    src = f"{zp}::{name}"
                    if src in {it.src for it in self.items}:
                        continue
                    self.items.append(Item(
                        src=src, name=Path(name).name, sha256="", size=0, qhash="",
                        source_root=str(p), status="unreadable", decision=SKIP,
                        notes=["压缩包内此文件损坏，无法解压，已跳过，不会归档"],
                        origin_kind="zip", origin_container=zp, origin_rel=name))
                    stats["unreadable"] += 1
                    stats["unreadable_names"].append(name)
                files += [(f, str(p), "zip", zp, f.relative_to(d).as_posix())
                          for f in sorted(d.rglob("*"))
                          if f.is_file() and f.suffix.lower() in IMAGE_EXTS]
            elif p.is_file() and p.suffix.lower() in IMAGE_EXTS:
                files.append((p, str(p.parent), "file", str(p.parent), p.name))
        known_src = {it.src for it in self.items}
        by_sha = {it.sha256: it for it in self.items if it.sha256}
        for i, (f, root, kind, container, rel) in enumerate(files, 1):
            if str(f) in known_src:
                stats["already"] += 1
                continue
            origin = {"origin_kind": kind, "origin_container": container, "origin_rel": rel}
            try:
                size = f.stat().st_size
                sha = sha256_file(f)
                qh = quick_hash(f, size)
                it = Item(src=str(f), name=f.name, sha256=sha, size=size, qhash=qh,
                          source_root=root, **origin)
                with Image.open(f) as im:
                    im.verify()                 # 检查文件是否完整
                with Image.open(f) as im:
                    ex = read_exif(im)
                    im.load()                   # 真正解码一次，截断/损坏的图片在这里报错
                it.exif_time, it.device, it.width, it.height = (ex.shoot_time, ex.device,
                                                                ex.width, ex.height)
            except Exception as e:  # 损坏或不支持的文件
                it = Item(src=str(f), name=f.name, sha256="", size=0, qhash="",
                          source_root=root, status="unreadable", decision=SKIP,
                          notes=[f"文件损坏或不是有效图片，已跳过，不会归档（{type(e).__name__}）"],
                          **origin)
                stats["unreadable"] += 1
                stats["unreadable_names"].append(rel)
                self.items.append(it)
                continue
            if sha in by_sha:
                it.status, it.dup_of, it.decision = "dup_batch", by_sha[sha].src, SKIP
                it.notes = [f"批内重复：与本批 {by_sha[sha].origin_rel or by_sha[sha].name} 完全相同，已跳过"]
                stats["dup_batch"] += 1
            else:
                hit = self._archived_match(size, qh) or self._logged_match(sha)
                if hit:
                    it.status, it.dup_of, it.decision = "dup_archive", hit, SKIP
                    it.notes = [f"库存重复：归档目录中已有 {hit}，已跳过"]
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

    def _zip_dest(self, z: Path) -> Path:
        return self.settings.work_dir / "unzipped" / hashlib.sha1(
            str(Path(z).resolve()).encode("utf-8")).hexdigest()[:12]

    def _write_zip_manifest(self, z: Path, dest: Path, bad: list[str] | None = None):
        """记下解压目录对应的原压缩包，旧台账记录也能据此还原真实来源。"""
        m = dest.with_name(dest.name + ".source.json")
        if bad is not None or not m.exists():
            try:
                m.write_text(json.dumps({"zip": str(Path(z).resolve()), "bad": bad or []},
                                        ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass

    def _extract_zip(self, z: Path) -> Path:
        dest = self._zip_dest(z)
        if not dest.exists():
            tmp = dest.with_name(dest.name + ".tmp")
            shutil.rmtree(tmp, ignore_errors=True)     # 上次解压到一半的残留
            tmp.mkdir(parents=True)
            try:
                bad = self._unzip_into(z, tmp)
            except zipfile.BadZipFile:
                shutil.rmtree(tmp, ignore_errors=True)
                raise ValueError("压缩包损坏或不是 ZIP 格式") from None
            except Exception:
                shutil.rmtree(tmp, ignore_errors=True)
                raise
            os.replace(tmp, dest)
            self._write_zip_manifest(z, dest, bad)
        self._write_zip_manifest(z, dest)
        return dest

    def zip_bad_members(self, z: Path) -> list[str]:
        m = self._zip_dest(z).with_name(self._zip_dest(z).name + ".source.json")
        try:
            return json.loads(m.read_text(encoding="utf-8")).get("bad", [])
        except (OSError, ValueError):
            return []

    @staticmethod
    def _unzip_into(z: Path, dest: Path) -> list[str]:
        """解压到 dest；单个文件损坏时跳过该文件并返回其包内路径。"""
        bad: list[str] = []
        root = str(dest.resolve())
        with zipfile.ZipFile(z) as zf:
            for info in zf.infolist():
                name = info.filename
                if not (info.flag_bits & 0x800):      # 非 UTF-8 文件名（Windows 压缩包常见）
                    try:
                        name = name.encode("cp437").decode("gbk")
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        pass
                target = (dest / name).resolve()
                if not str(target).startswith(root) or info.is_dir():
                    continue                         # 防止路径穿越
                target.parent.mkdir(parents=True, exist_ok=True)
                try:
                    with zf.open(info) as src, open(target, "wb") as out:
                        shutil.copyfileobj(src, out)
                except (zipfile.BadZipFile, OSError, EOFError, zlib.error) as e:
                    log.warning("压缩包内文件损坏 %s: %s", name, e)
                    target.unlink(missing_ok=True)
                    bad.append(name.replace("\\", "/"))
        return bad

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
            r = self.store.get_result(it.sha256, model.cache_id, self.spec.key,
                                      self.settings.image["max_side"])
            if r is None:
                continue
            if r["status"] == "ok":
                it.ai = json.loads(r["result_json"])
                it.status = "recognized"
                it.spec_key = self.spec.key
                it.vocab_key = self.vocab_key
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
            self._plan_item(it)
        self._assign_names()

    def _plan_item(self, it: Item):
        if it.status in ("dup_archive", "dup_batch", "unreadable") or it.decision in FINISHED:
            return
        if it.status == "new":
            it.decision, it.target_dir, it.notes = REVIEW, None, ["尚未识别"]
            return
        if it.status == "failed" and not it.user_edited:
            it.decision, it.target_dir = REVIEW, None
            return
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

    def preview(self, index: int, **fields) -> Item:
        """不改动列表，预览把第 index 张改成 fields 后的去向和新文件名（界面实时显示用）。"""
        it = self.items[index]
        vals = {k: ((v or None) if isinstance(v, str) else v) for k, v in fields.items()}
        tmp = replace(it, notes=[], new_dirs=[], user_edited=True, **vals)
        if tmp.status in ("new", "failed"):
            tmp.status = "failed"
        self._plan_item(tmp)
        tmp.new_name = None
        if tmp.decision in (READY, CONFIRM) and tmp.target_dir:
            prefix = self._render(tmp, "\0")
            names = self._existing_names(tmp.target_dir) + [
                o.new_name for o in self.items
                if o is not it and o.target_dir == tmp.target_dir and o.new_name
                and o.decision in (READY, CONFIRM)]
            tmp.new_name = (prefix.replace("\0", f"{_max_seq(names, prefix) + 1:03d}")
                            + Path(it.name).suffix.lower())
        return tmp

    def review_dest(self) -> str:
        return f"{REVIEW_DIR}/{time.strftime('%Y%m%d-%H%M')}"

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
            elif it.decision not in FINISHED:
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
            if it.decision in FINISHED or it.status in ("dup_archive", "unreadable"):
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
            if it.decision in FINISHED or it.status == "unreadable":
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
        c["unreadable"] = sum(1 for it in self.items if it.status == "unreadable")
        c["dup"] = sum(1 for it in self.items if it.status in ("dup_batch", "dup_archive"))
        formal, review = self._archive_todo()
        c["to_formal"], c["to_review"] = len(formal), len(review)
        return c

    def _archive_todo(self) -> tuple[list[Item], list[Item]]:
        """本次“确认归档”实际要写入 正式目录 / 人工复核区 的照片。"""
        formal = [it for it in self.items
                  if it.decision == READY and it.target_dir and it.new_name]
        review = [it for it in self.items
                  if self.review_unresolved and it.decision in (CONFIRM, REVIEW)
                  and it.status not in ("unreadable", "new")]     # 未识别的留在列表里，等识别
        return formal, review

    # ------------------------------------------------------------------ 归档
    def archive(self, progress=print) -> dict:
        """复制归档。只复制“可归档”的；“需确认/放复核区”的按设置复制到 人工复核区。"""
        self.plan()
        batch_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        created_dirs: list[str] = []
        res = {"archived": 0, "review": 0, "errors": [], "batch_id": batch_id}
        review_sub = self.review_dest()
        formal, review = self._archive_todo()
        todo = formal + review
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
            self._log(batch_id, it, dest_rel, LOG_REVIEW if to_review else LOG_FORMAL)
            it.decision = SENT if to_review else DONE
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
                "photographer, decision, note, origin_kind, origin_container, origin_rel) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (batch_id, datetime.now().isoformat(timespec="seconds"), str(self.root),
                 it.src, it.name, it.sha256, dest_rel, it.size, it.category, it.location,
                 it.sub_part, it.process, it.date, ai.get("photographer"), decision,
                 "；".join(it.notes) + ((" | " + ai["scene"]) if ai.get("scene") else ""),
                 it.origin_kind, it.origin_container, it.origin_rel))
            self.store.conn.commit()

    def last_batch(self) -> dict | None:
        r = self.store.conn.execute(
            "SELECT * FROM archive_batches WHERE root=? AND undone=0 ORDER BY ts DESC LIMIT 1",
            (str(self.root),)).fetchone()
        if not r:
            return None
        rows = self.store.conn.execute(
            "SELECT decision FROM archive_log WHERE batch_id=? AND undone=0",
            (r["batch_id"],)).fetchall()
        n_rev = sum(1 for x in rows if LEGACY_LOG_TEXT.get(x[0], x[0]) == LOG_REVIEW)
        return {"batch_id": r["batch_id"], "ts": r["ts"], "files": len(rows),
                "formal": len(rows) - n_rev, "review": n_rev}

    def undo_last(self) -> dict:
        """撤销上一批：删除本软件复制进去的文件（校验内容一致才删），删除本批新建的空文件夹。"""
        b = self.last_batch()
        if not b:
            return {"removed": 0, "kept": 0, "ledger_rows_removed": 0}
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
            if it.src in srcs and it.decision in FINISHED:
                it.archived_to = None
                it.decision = REVIEW
        self.plan()
        self.reload_tree()
        self.index_archive(progress=lambda m: None)
        try:
            self.export_ledger()
        except Exception:
            log.exception("撤销后更新台账失败")
        self.save_batch()
        return {"removed": removed, "kept": kept, "ledger_rows_removed": len(rows)}

    LEDGER_HEAD = ["序号", "工程大类", "位置", "子部位", "工序", "拍摄日期", "拍摄人", "照片来源",
                   "原始文件名", "归档文件名", "存储路径", "归档状态", "归档时间", "备注",
                   "来源压缩包/文件夹（完整路径）"]

    def ledger_path(self) -> Path:
        return self.root / LEDGER_DIR / "影像台账.xlsx"

    def ledger_rows(self) -> list[dict]:
        """台账内容（本软件在此归档目录归档过、且未撤销的照片）。"""
        rows = self.store.conn.execute(
            "SELECT * FROM archive_log WHERE root=? AND undone=0 ORDER BY id",
            (str(self.root),)).fetchall()
        out = []
        for r in rows:
            kind, cont, rel = r["origin_kind"], r["origin_container"], r["origin_rel"]
            if not kind:                       # 旧版本记录：从解压目录还原压缩包来源
                kind, cont, rel = self._legacy_origin(r["src_path"])
            out.append({
                "category": r["category"], "location": r["location"], "sub_part": r["sub_part"],
                "process": r["process"], "shoot_date": r["shoot_date"],
                "photographer": r["photographer"],
                "origin": origin_text(kind, cont, rel, r["src_path"]),
                "src_name": r["src_name"], "dest_name": Path(r["dest_rel"]).name,
                "dest_dir": str(Path(r["dest_rel"]).parent),
                "status": LEGACY_LOG_TEXT.get(r["decision"], r["decision"]),
                "ts": r["ts"], "note": r["note"], "container": cont or "",
                "dest_rel": r["dest_rel"]})
        return out

    def _legacy_origin(self, src_path: str) -> tuple[str | None, str | None, str | None]:
        src = Path(src_path)
        unz = (self.settings.work_dir / "unzipped").resolve()
        try:
            rel = src.resolve().relative_to(unz)
        except (ValueError, OSError):
            return "file", str(src.parent), src.name
        h, inner = rel.parts[0], Path(*rel.parts[1:]).as_posix()
        try:
            z = json.loads((unz / f"{h}.source.json").read_text(encoding="utf-8"))["zip"]
            return "zip", z, inner
        except (OSError, ValueError, KeyError):
            return "zip", f"（旧记录，原压缩包未知，解压目录 {h}）", inner

    def export_ledger(self) -> Path:
        """导出影像台账（本软件归档过的全部照片）到 归档目录/_整理记录/影像台账.xlsx。
        台账每次按归档记录完整重写，撤销后对应行会消失。"""
        rows = self.ledger_rows()
        wb = Workbook()
        ws = wb.active
        ws.title = "影像台账"
        ws.append(self.LEDGER_HEAD)
        for i, r in enumerate(rows, 1):
            ws.append([i, r["category"], r["location"], r["sub_part"], r["process"],
                       r["shoot_date"], r["photographer"], r["origin"], r["src_name"],
                       r["dest_name"], r["dest_dir"], r["status"], r["ts"], r["note"],
                       r["container"]])
        for c in ws[1]:
            c.font = Font(bold=True)
        for col, w in zip("ABCDEFGHIJKLMNO",
                          (6, 12, 12, 8, 20, 11, 8, 40, 28, 30, 40, 12, 18, 40, 50)):
            ws.column_dimensions[col].width = w
        ws.freeze_panes = "A2"
        ws.auto_filter.ref = ws.dimensions
        n_formal = sum(1 for r in rows if r["status"] == LOG_FORMAL)
        s2 = wb.create_sheet("汇总")
        for row in (["归档状态", "张数"], [LOG_FORMAL, n_formal],
                    [LOG_REVIEW, len(rows) - n_formal], ["合计", len(rows)]):
            s2.append(row)
        d = self.root / LEDGER_DIR
        d.mkdir(exist_ok=True)
        out = self.ledger_path()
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
                "items": [asdict(it) for it in self.items if it.decision not in FINISHED]}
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
        for it in self.items:
            if it.decision == DONE and (it.archived_to or "").startswith(REVIEW_DIR):
                it.decision = SENT
            if not it.origin_kind:
                self._fill_legacy_origin(it)
        self.refresh_stale()
        return len(self.items)


    def _fill_legacy_origin(self, it: Item):
        """旧版本批次记录没有来源字段：按 source_root 还原（ZIP 的 source_root 就是压缩包路径）。"""
        root = Path(it.source_root)
        if root.suffix.lower() == ".zip":
            dest = self._zip_dest(root)
            try:
                rel = Path(it.src).resolve().relative_to(dest.resolve()).as_posix()
            except ValueError:
                rel = it.name
            it.origin_kind, it.origin_container, it.origin_rel = "zip", str(root.resolve()), rel
            if dest.exists():
                self._write_zip_manifest(root, dest)
        else:
            try:
                rel = Path(it.src).relative_to(root).as_posix()
                it.origin_kind = "folder" if rel != it.name or root != Path(it.src).parent else "file"
            except ValueError:
                rel, it.origin_kind = it.name, "file"
            it.origin_container, it.origin_rel = str(root), rel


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
