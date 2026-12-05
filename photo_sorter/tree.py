"""归档目录树：读取用户已建好的目标文件夹结构，并把识别结果解析到具体文件夹。

目录层级不写死。以本项目为例：
  风力发电机组 / 机位号(WN05) / [箱变 /] 工序
  集电线路 / 线路(A线) / 塔号(NA12) / 工序
  道路工程 / 道路(6号线) / 工序
软件只读取文件夹名，不读取、不修改文件夹里的照片。
"""
from __future__ import annotations

import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from .imageprep import IMAGE_EXTS
from .paths import bundle_dir

REVIEW_DIR = "人工复核区"
# 软件自己产生的、不属于工程结构的文件夹
IGNORED_DIRS = {REVIEW_DIR, "_整理记录"}


@dataclass
class Node:
    name: str
    rel: str                      # 相对归档根目录的路径（/ 分隔），根为 ""
    depth: int                    # 根为 0，大类为 1
    parent: "Node | None" = None
    children: dict[str, "Node"] = field(default_factory=dict)
    photos: int = 0               # 本文件夹直接包含的照片数

    def add(self, name: str) -> "Node":
        if name not in self.children:
            rel = f"{self.rel}/{name}" if self.rel else name
            self.children[name] = Node(name, rel, self.depth + 1, self)
        return self.children[name]

    def walk(self):
        yield self
        for c in self.children.values():
            yield from c.walk()

    @property
    def total_photos(self) -> int:
        return sum(n.photos for n in self.walk())

    def ancestors(self):
        n = self.parent
        while n is not None and n.depth > 0:
            yield n
            n = n.parent

    @property
    def category(self) -> str | None:
        n = self
        while n.parent is not None and n.depth > 1:
            n = n.parent
        return n.name if n.depth == 1 else None


# ---------------- 名称规范化 ----------------

def _nfkc(s: str) -> str:
    return unicodedata.normalize("NFKC", str(s or "")).strip()


def code_key(s: str | None) -> str:
    """位置编号规范化：'WN05'、'wn 5'、'WN-05号风机' → 'WN5'；'6号线' → '6'；'NA4-NA7段' → 'NA4NA7'。"""
    if not s:
        return ""
    s = _nfkc(s).upper()
    out = []
    for t in re.findall(r"[A-Z]+|\d+", s):
        out.append(str(int(t)) if t.isdigit() else t)
    return "".join(out)


def _has_code(name: str) -> bool:
    return bool(re.search(r"[A-Za-z]+\s*\d+|\d+\s*号", _nfkc(name)))


def process_key(s: str | None) -> str:
    """工序名称规范化：去掉括号内容、空白和标点。"""
    s = _nfkc(s)
    s = re.sub(r"[（(][^)）]*[)）]", "", s)
    s = re.sub(r"[\s\-—_、，,。.：:/\\]+", "", s)
    return s


def is_location_name(name: str) -> bool:
    """看起来像位置（机位/塔号/线路/道路/区段）而不是工序的文件夹名。"""
    n = _nfkc(name)
    if _has_code(n):
        return True
    # “A线”“CT线”“6号线”是线路/道路；“导地线”这类以“线”结尾的工序分组不是
    return bool(re.search(r"(^[A-Za-z]+线$|号线$|段$|便道$|共用$|升压站$)", n))


# ---------------- 业主工序要求 ----------------

@dataclass
class Requirement:
    part: str
    category: str
    sub_part: str | None
    process: str
    detail: str
    location: str | None = None     # 固定位置（如 升压站 下的“主变”）


def load_requirements(path: Path | None = None) -> list[Requirement]:
    path = path or bundle_dir() / "config" / "业主工序要求.yaml"
    if not Path(path).exists():
        return []
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    out = []
    for g in data.get("部位", []):
        for p in g.get("工序", []):
            out.append(Requirement(g["部位"], g["归档大类"], g.get("子部位"), p["名称"],
                                   p.get("要求", ""), g.get("位置")))
    return out


def standard_tree_text() -> str:
    """内置的标准目录树（888工序见证照片），用于在空文件夹里一键建好目录。"""
    p = bundle_dir() / "config" / "标准目录树.txt"
    return p.read_text(encoding="utf-8-sig") if p.exists() else ""


# ---------------- 目录树 ----------------

@dataclass
class Resolution:
    rel_dir: str | None            # 目标文件夹（相对归档根）；None 表示无法确定
    status: str                    # ok / new_folder / ambiguous / unknown_location / unknown
    notes: list[str] = field(default_factory=list)
    new_dirs: list[str] = field(default_factory=list)   # 需要新建的文件夹（相对路径）
    location: str | None = None    # 匹配到的位置文件夹的标准名称（如 水印“A线NA12” → “NA12”）


class ArchiveTree:
    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root else None
        self.top = Node("", "", 0)
        self.requirements: list[Requirement] = []

    # ---- 构建 ----
    @classmethod
    def scan(cls, root: Path, requirements: list[Requirement] | None = None) -> "ArchiveTree":
        t = cls(root)
        root = Path(root)
        for d in sorted(root.rglob("*")):
            rel = d.relative_to(root)
            if any(part in IGNORED_DIRS or part.startswith(".") for part in rel.parts):
                continue
            if d.is_dir():
                t._ensure(rel.parts)
            elif d.suffix.lower() in IMAGE_EXTS and len(rel.parts) > 1:
                t._ensure(rel.parts[:-1]).photos += 1
        t.requirements = requirements if requirements is not None else load_requirements()
        return t

    @classmethod
    def from_text(cls, text: str, requirements: list[Requirement] | None = None) -> "ArchiveTree":
        """解析“├── 名称（N 张）”格式的目录树文本（用于测试，或用户提供的目录树清单）。"""
        t = cls(None)
        stack: list[Node] = [t.top]
        for line in text.splitlines():
            m = re.match(r"^((?:│   |    |│   )*)(?:├── |└── )(.*)$", line)
            if not m:
                continue
            depth = len(m.group(1)) // 4 + 1
            raw = m.group(2).strip()
            mm = re.match(r"^(.*?)（([\d,]+) 张）$", raw)
            name = mm.group(1) if mm else raw
            stack = stack[:depth]
            node = stack[-1].add(name)
            stack.append(node)
        t.requirements = requirements if requirements is not None else load_requirements()
        return t

    def has_folders(self) -> bool:
        """归档目录里是否已经有目录树（至少有一个大类文件夹）。"""
        return bool(self.top.children)

    def create_dirs(self, root: Path) -> int:
        """在 root 下按本目录树建文件夹（只建文件夹，已存在的跳过，不碰任何文件）。返回新建数量。"""
        n = 0
        stack = [(self.top, Path(root))]
        while stack:
            node, path = stack.pop()
            for child in node.children.values():
                d = path / _clean_dirname(child.name)
                if not d.exists():
                    d.mkdir(parents=True)
                    n += 1
                stack.append((child, d))
        return n

    def _ensure(self, parts) -> Node:
        n = self.top
        for p in parts:
            n = n.add(p)
        return n

    def get(self, rel: str) -> Node | None:
        n = self.top
        for p in [x for x in rel.split("/") if x]:
            n = n.children.get(p)
            if n is None:
                return None
        return n

    # ---- 词表 ----
    @property
    def categories(self) -> list[str]:
        cats = list(self.top.children)
        for r in self.requirements:
            if r.category and r.category not in cats:
                cats.append(r.category)
        return cats

    def location_nodes(self, category: str) -> list[Node]:
        """某大类下的“位置”文件夹（机位、塔号、道路等），不含子部位和工序。"""
        cat = self.top.children.get(category)
        if not cat:
            return []
        return [n for n in cat.walk() if self._is_loc(n) and not self._is_sub_part(n)]

    def _is_sub_part(self, n: Node) -> bool:
        return "箱变" in n.name

    @staticmethod
    def _is_loc(n: Node) -> bool:
        """位置文件夹：大类下第一层一律算位置；更深层按名称判断。"""
        return n.depth == 2 or (n.depth > 2 and is_location_name(n.name))

    def unit_nodes(self, category: str) -> list[Node]:
        """直接存放工序文件夹的位置（最深一层位置）。"""
        locs = self.location_nodes(category)
        return [n for n in locs if not any(self._is_loc(c) and not self._is_sub_part(c)
                                           for c in n.children.values())]

    def fixed_locations(self, category: str) -> list[str]:
        """业主要求中规定的固定位置（如 升压站 的 主变、GIS），以及目录中已有的位置。"""
        out = [n.name for n in self.unit_nodes(category)]
        for r in self.requirements:
            if r.category == category and r.location and r.location not in out:
                out.append(r.location)
        return out

    def processes(self, category: str, sub_part: str | None = None,
                  location: str | None = None) -> list[str]:
        """某大类（及子部位）下已有的工序名称 + 业主要求中的工序名称，按使用频次排序。
        location 用于升压站这类“位置决定工序清单”的情况。"""
        cnt: Counter = Counter()
        cat = self.top.children.get(category)
        if cat:
            for n in cat.walk():
                if n.depth < 3 or n.children or self._is_loc(n):
                    continue
                in_sub = any(self._is_sub_part(a) for a in n.ancestors())
                if bool(sub_part) == in_sub:
                    cnt[n.name] += max(1, n.photos)
        names = [k for k, _ in cnt.most_common()]
        keys = {process_key(x) for x in names}
        for r in self.requirements:
            if r.category == category and (r.sub_part or None) == (sub_part or None):
                if location is not None and (r.location or None) != location:
                    continue
                if location is None and r.location:
                    continue
                if process_key(r.process) not in keys:
                    names.append(r.process)
                    keys.add(process_key(r.process))
        return names

    def sub_parts(self, category: str) -> list[str]:
        out = []
        cat = self.top.children.get(category)
        if cat:
            for n in cat.walk():
                if self._is_sub_part(n) and "箱变" not in out:
                    out.append("箱变")
        for r in self.requirements:
            if r.category == category and r.sub_part and r.sub_part not in out:
                out.append(r.sub_part)
        return out

    def requirement_for(self, category: str, sub_part: str | None, process: str) -> str | None:
        k = process_key(process)
        for r in self.requirements:
            if (r.category == category and (r.sub_part or None) == (sub_part or None)
                    and process_key(r.process) == k):
                return r.detail
        return None

    def summary(self) -> list[tuple[str, int, int]]:
        """[(大类, 位置数, 照片数)]"""
        return [(c, len(self.unit_nodes(c)), n.total_photos)
                for c, n in self.top.children.items()]

    # ---- 解析识别结果 → 文件夹 ----
    def resolve(self, category: str | None, location: str | None, sub_part: str | None,
                process: str | None) -> Resolution:
        notes: list[str] = []
        new_dirs: list[str] = []
        if not category:
            return Resolution(None, "unknown", ["未识别出工程大类"])
        cat = self._match_child(self.top, category)
        if cat is None:
            cat_rel = _clean_dirname(category)
            new_dirs.append(cat_rel)
            notes.append(f"归档目录中没有“{category}”，将新建")
            cat = Node(cat_rel, cat_rel, 1, self.top)
        if not location:
            return Resolution(None, "unknown_location", ["看不出位置编号（机位/塔号/道路）"])

        base, st = self._match_location(cat, location, notes, new_dirs)
        if base is None:
            return Resolution(None, st, notes)
        loc_name = base.name
        if sub_part:
            sub = next((c for c in base.children.values()
                        if process_key(sub_part) and process_key(sub_part) in process_key(c.name)),
                       None)
            if sub is None:
                sub = Node(_clean_dirname(sub_part), f"{base.rel}/{_clean_dirname(sub_part)}",
                           base.depth + 1, base)
                new_dirs.append(sub.rel)
                notes.append(f"新建子部位文件夹“{sub.name}”")
            base = sub
        if not process:
            return Resolution(None, "unknown", notes + ["未识别出工序"], location=loc_name)
        proc = self._match_process(base, process)
        if proc is None:
            name = _clean_dirname(process)
            rel = f"{base.rel}/{name}"
            new_dirs.append(rel)
            notes.append(f"新建工序文件夹“{name}”")
            return Resolution(rel, "new_folder", notes, new_dirs, loc_name)
        return Resolution(proc.rel, "new_folder" if new_dirs else st, notes, new_dirs, loc_name)

    def _match_child(self, parent: Node, name: str) -> Node | None:
        k = process_key(name)
        for c in parent.children.values():
            if process_key(c.name) == k:
                return c
        for c in parent.children.values():
            ck = process_key(c.name)
            if len(k) >= 2 and (k in ck or ck in k):
                return c
        return None

    def _match_process(self, base: Node, process: str) -> Node | None:
        """在位置文件夹下找工序文件夹；允许中间还有一层分组（如“全场共用/导地线/压接工艺试验”），
        但不进入其他位置或子部位（箱变）文件夹。"""
        k = process_key(process)
        hits, stack = [], list(base.children.values())
        while stack:
            c = stack.pop()
            if self._is_loc(c) or (self._is_sub_part(c) and not self._is_sub_part(base)):
                continue
            if process_key(c.name) == k:
                hits.append(c)
            stack.extend(c.children.values())
        if len(hits) >= 1:
            return min(hits, key=lambda n: n.depth)
        return None

    def _match_location(self, cat: Node, location: str, notes, new_dirs):
        lk = code_key(location)
        if not lk:
            # 没有编号的位置（如“升压站”“全场共用”）按名称匹配
            hit = [n for n in cat.walk() if n.depth >= 2 and process_key(n.name)
                   and process_key(n.name) == process_key(location)]
            if len(hit) == 1:
                return hit[0], "ok"
            if len(hit) > 1:
                notes.append("位置匹配到多个文件夹：" + "、".join(n.rel for n in hit[:4]))
                return None, "ambiguous"
            # 无编号的位置（如升压站的“主变”“GIS”）直接在大类下新建
            name = _clean_dirname(location)
            node = Node(name, f"{cat.rel}/{name}", cat.depth + 1, cat)
            new_dirs.append(node.rel)
            notes.append(f"新建位置文件夹“{name}”")
            return node, "new_folder"
        locs = [n for n in cat.walk() if self._is_loc(n) and not self._is_sub_part(n)]
        scored = []
        for n in locs:
            nk = code_key(n.name)
            if not nk:
                continue
            score = 0
            if nk == lk:
                score = 10
            elif len(nk) >= 3 and lk.endswith(nk):
                score = 6      # 例：水印“A线NA12” → 文件夹“NA12”
            if score:
                anc = "".join(code_key(a.name) for a in n.ancestors())
                if anc and lk.startswith(anc[:len(lk)]):
                    score += 1
                # 名称也一致（含中文后缀，如“6号线”）再加分
                if process_key(n.name) == process_key(location):
                    score += 2
                scored.append((score, n))
        if scored:
            scored.sort(key=lambda x: -x[0])
            best = scored[0][0]
            tops = [n for s, n in scored if s == best]
            if len(tops) == 1:
                return tops[0], "ok"
            notes.append("位置匹配到多个文件夹：" + "、".join(n.rel for n in tops[:4]))
            return None, "ambiguous"
        # 新位置：找同前缀的兄弟位置，放到它们共同的上级下
        prefix = re.match(r"[A-Z]+", lk)
        if prefix:
            parents = Counter()
            for n in locs:
                m = re.match(r"[A-Z]+", code_key(n.name))
                if m and m.group(0) == prefix.group(0) and n.parent is not None:
                    parents[n.parent.rel] += 1
            if parents:
                prel = parents.most_common(1)[0][0]
                parent = self.get(prel) if prel != cat.rel else cat
                if parent is None:
                    parent = cat
                name = _clean_dirname(location)
                node = Node(name, f"{parent.rel}/{name}", parent.depth + 1, parent)
                new_dirs.append(node.rel)
                notes.append(f"归档目录中还没有“{location}”，将新建于 {parent.rel}")
                return node, "new_folder"
        notes.append(f"位置“{location}”在归档目录中找不到")
        return None, "unknown_location"


_BAD_CHARS = r'<>:"/\\|?*'


def _clean_dirname(name: str) -> str:
    s = str(name or "").strip()
    s = "".join("_" if ch in _BAD_CHARS or ord(ch) < 32 else ch for ch in s)
    return s.strip(" .") or "未命名"
