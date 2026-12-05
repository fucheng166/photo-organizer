"""整理归档流程测试：用用户的目录树（仅文件夹名）生成测试归档目录，用模拟模型跑通全流程。"""
import io
import os
import sys
import zipfile
from pathlib import Path

import pytest
import yaml
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from photo_sorter.config import load_settings  # noqa: E402
from photo_sorter.imageprep import sha256_file  # noqa: E402
from photo_sorter.organizer import (CONFIRM, DONE, READY, REVIEW, SENT, SKIP,  # noqa: E402
                                   Organizer, _max_seq)
from photo_sorter.tree import ArchiveTree  # noqa: E402

TREE_TXT = (ROOT / "tests/fixtures/目录树样例.txt").read_text(encoding="utf-8-sig")


def _img(path: Path, seed: int, size=(800, 600)):
    path.parent.mkdir(parents=True, exist_ok=True)
    im = Image.new("RGB", size, ((seed * 37) % 256, (seed * 91) % 256, (seed * 53) % 256))
    for x in range(0, size[0], 50):           # 加点纹理，避免不同照片字节相同
        im.putpixel((x, seed % size[1]), (seed % 256, 0, 0))
    im.save(path, quality=90)
    return path


def make_archive(root: Path) -> Path:
    """按目录树样例建立空文件夹，并在 WN05/塔筒吊装 放一张已归档照片。"""
    t = ArchiveTree.from_text(TREE_TXT, requirements=[])
    for n in t.top.walk():
        if n.rel:
            (root / n.rel).mkdir(parents=True, exist_ok=True)
    _img(root / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_001.jpg", 999)
    return root


# 模拟 AI 输出：按源文件名决定识别结果
TRUTH = {
    "a1.jpg": ("风力发电机组", "WN05", None, "塔筒吊装", "2026-12-01"),      # 接着已有 001 编号
    "a2.jpg": ("风力发电机组", "WN05", None, "塔筒吊装", "2026-12-01"),
    "a3.jpg": ("风力发电机组", "WN05", "箱变", "基础浇筑", "2026-12-02"),
    "a4.jpg": ("集电线路", "A线NA12", None, "基础浇筑", "2026-12-03"),
    "a5.jpg": ("集电线路", "NA40", None, "基础开挖", "2026-12-03"),          # 新塔号 → 需确认
    "a6.jpg": ("道路工程", "6号线", None, "挡土墙施工", None),               # 无日期
    "a8.jpg": ("风力发电机组", "WN05", None, "拆模", "2026-12-05"),          # 词表内新工序文件夹 → 直接可归档
    "a9.jpg": ("风力发电机组", "WN05", None, "奇怪工序", "2026-12-05"),      # 词表外工序 → 需确认
    "a7.jpg": ("风力发电机组", None, None, "基础浇筑", "2026-12-04"),        # 无位置 → 复核
}


@pytest.fixture
def env(tmp_path):
    raw = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text(encoding="utf-8"))
    raw["work_dir"] = str(tmp_path / "work")
    sp = tmp_path / "settings.yaml"
    sp.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    settings = load_settings(sp)
    archive = make_archive(tmp_path / "归档")
    src = tmp_path / "下载"
    for i, name in enumerate(TRUTH):
        _img(src / name, i)
    (src / "子文件夹").mkdir()
    (src / "子文件夹" / "a1_copy.jpg").write_bytes((src / "a1.jpg").read_bytes())   # 本批重复
    (src / "已归档.jpg").write_bytes(
        (archive / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_001.jpg").read_bytes())
    (src / "坏文件.jpg").write_bytes(b"not image")
    org = Organizer(archive, settings, mock=True)

    by_sha = {}
    for f in src.rglob("*.jpg"):
        if f.name in TRUTH:
            by_sha[sha256_file(f)] = TRUTH[f.name]

    def responder(sha):
        cat, loc, sub, proc, date = by_sha.get(sha, ("风力发电机组", None, None, None, None))
        return {"watermark_text": f"{loc}|{proc}", "category": cat, "location": loc,
                "sub_part": sub, "process": proc, "process_is_new": False, "shoot_date": date,
                "photographer": "张三", "shot": "全景", "scene": "测试", "reason": "测试",
                "is_construction": True, "conflict": False, "need_review": False,
                "review_reason": None}
    org._mock_response = responder
    yield org, archive, src
    org.close()


def ledger(archive: Path) -> list[dict]:
    from openpyxl import load_workbook
    ws = load_workbook(archive / "_整理记录/影像台账.xlsx").active
    rows = list(ws.iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def snapshot(d: Path):
    return {p: (p.stat().st_mtime_ns, sha256_file(p)) for p in d.rglob("*") if p.is_file()}


def by_name(org, name):
    return next(i for i, it in enumerate(org.items) if it.name == name)


def test_tree_scan(env):
    org, archive, _ = env
    s = dict((c, n) for c, n, _ in org.tree.summary())
    assert s["风力发电机组"] == 26 and s["集电线路"] == 102
    assert org.tree.get("风力发电机组/WN05/塔筒吊装").photos == 1


def test_full_flow(env):
    org, archive, src = env
    before_src = snapshot(src)
    org.index_archive(progress=lambda m: None)
    st = org.add_sources([src], progress=lambda m: None)
    assert st["dup_batch"] == 1 and st["dup_archive"] == 1 and st["unreadable"] == 1
    assert org.estimate()["calls"] == len(TRUTH)
    org.recognize(progress=lambda m: None)
    it = {x.name: x for x in org.items}
    assert it["a1.jpg"].decision == READY
    assert it["a1.jpg"].target_dir == "风力发电机组/WN05/塔筒吊装"
    assert it["a1.jpg"].new_name == "WN05_塔筒吊装_20261201_002.jpg"   # 接着已有的 001
    assert it["a2.jpg"].new_name == "WN05_塔筒吊装_20261201_003.jpg"
    assert it["a3.jpg"].target_dir == "风力发电机组/WN05/箱变/基础浇筑"
    assert it["a3.jpg"].new_name.startswith("WN05_箱变_基础浇筑_20261202_")
    assert it["a4.jpg"].target_dir == "集电线路/A线/NA12/基础浇筑"
    assert it["a5.jpg"].decision == CONFIRM and it["a5.jpg"].target_dir == "集电线路/A线/NA40/基础开挖"
    assert it["a6.jpg"].new_name == "6号线_挡土墙施工_日期不详_001.jpg"
    assert it["a7.jpg"].decision == REVIEW
    assert it["a8.jpg"].decision == READY and it["a8.jpg"].target_dir == "风力发电机组/WN05/拆模"
    assert it["a9.jpg"].decision == CONFIRM
    assert it["已归档.jpg"].decision == SKIP and it["a1_copy.jpg"].decision == SKIP

    # 人工给无位置的照片指定位置 → 可归档
    org.set_fields([by_name(org, "a7.jpg")], location="WN06")
    assert org.items[by_name(org, "a7.jpg")].decision == READY
    # 改命名规则
    org.set_template("{工序}_{位置}_{序号}")
    assert org.items[by_name(org, "a4.jpg")].new_name == "基础浇筑_NA12_001.jpg"
    org.set_template("{部位}_{工序}_{日期}_{序号}")

    c = org.counts()
    assert (c["to_formal"], c["to_review"]) == (7, 2)
    org.review_unresolved = False
    assert org.counts()["to_review"] == 0
    org.review_unresolved = True
    res = org.archive(progress=lambda m: None)
    assert res["errors"] == []
    assert res["archived"] == 7            # a1 a2 a3 a4 a6 a7 a8；a5 a9 需确认 → 复核区
    assert res["review"] == 2
    assert (archive / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_002.jpg").exists()
    assert (archive / "风力发电机组/WN06/基础浇筑").is_dir()
    rv = list((archive / "人工复核区").rglob("*.jpg"))
    assert sorted(p.name for p in rv) == ["a5.jpg", "a9.jpg"]
    assert (archive / "风力发电机组/WN05/拆模/WN05_拆模_20261205_001.jpg").exists()
    assert (archive / "_整理记录/影像台账.xlsx").exists()
    assert snapshot(src) == before_src     # 原照片未被改动
    assert all(x.decision in (DONE, SENT, SKIP) for x in org.items)
    c = org.counts()
    assert c[DONE] == 7 and c[SENT] == 2 and c["to_formal"] == 0 and c["to_review"] == 0
    # 台账与主界面计数一致；来源记录导入根目录 + 相对路径
    rows = ledger(archive)
    assert len(rows) == 9
    assert sum(r["归档状态"] == "已正式归档" for r in rows) == 7
    assert sum(r["归档状态"] == "已送人工复核" for r in rows) == 2
    a1 = next(r for r in rows if r["原始文件名"] == "a1.jpg")
    assert a1["照片来源"] == f"{src} → a1.jpg"
    for r in rows:
        assert (archive / r["存储路径"] / r["归档文件名"]).exists()
    assert org.last_batch()["formal"] == 7 and org.last_batch()["review"] == 2

    # 再次添加同一批照片 → 全部识别为已归档
    org.clear()
    st = org.add_sources([src], progress=lambda m: None)
    assert st["dup_archive"] >= 9

    # 撤销上一批
    existing = archive / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_001.jpg"
    u = org.undo_last()
    assert u["removed"] == 9 and u["kept"] == 0
    assert not (archive / "风力发电机组/WN05/拆模").exists()          # 本批新建的文件夹已删除
    assert existing.exists()                                        # 原有照片不受影响
    assert not (archive / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_002.jpg").exists()
    assert not list((archive / "人工复核区").glob("*"))              # 本批新建的空文件夹已删除
    assert (archive / "风力发电机组/WN05/塔筒吊装").is_dir()          # 原有文件夹保留
    assert ledger(archive) == []                                    # 台账记录同步回退


def test_no_overwrite(env):
    org, archive, src = env
    org.add_sources([src / "a1.jpg"], progress=lambda m: None)
    org.recognize(progress=lambda m: None)
    i = by_name(org, "a1.jpg")
    org.items[i].new_name = "WN05_塔筒吊装_20261201_001.jpg"   # 故意与已有文件同名
    created = []
    rel = org._copy(src / "a1.jpg", org.items[i].target_dir, org.items[i].new_name,
                    org.items[i].sha256, created)
    assert rel.endswith("WN05_塔筒吊装_20261201_001(2).jpg")
    assert sha256_file(archive / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_001.jpg") != \
        sha256_file(src / "a1.jpg")


def test_zip_and_batch_restore(env, tmp_path):
    org, archive, src = env
    z = tmp_path / "微信图片.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.write(src / "a3.jpg", "群照片/a3.jpg")
        zf.writestr("../evil.jpg", b"x")                # 路径穿越应被忽略
    st = org.add_sources([z], progress=lambda m: None)
    assert st["added"] == 1
    assert not (tmp_path / "work" / "evil.jpg").exists()
    org.recognize(progress=lambda m: None)
    org.set_fields([0], process="基础养护")
    org.close()
    org2 = Organizer(archive, org.settings, mock=True)
    assert org2.load_batch() == 1
    assert org2.items[0].process == "基础养护" and org2.items[0].user_edited
    org2.close()


def test_max_seq():
    names = ["A_工序_20261201_001.jpg", "A_工序_20261201_007(2).jpg", "A_工序_20261202_009.jpg"]
    assert _max_seq(names, "A_工序_20261201_\0") == 7
    assert _max_seq(names, "B_\0") == 0


def test_standard_tree_bundled_and_create(tmp_path):
    """内置标准目录树和业主要求都能读到；在空文件夹中只建文件夹。"""
    from photo_sorter.tree import load_requirements, standard_tree_text
    assert len(load_requirements()) > 50
    std = ArchiveTree.from_text(standard_tree_text())
    assert {"风力发电机组", "集电线路", "道路工程"} <= set(std.categories)
    d = tmp_path / "空文件夹"
    d.mkdir()
    (d / "说明.txt").write_text("x", encoding="utf-8")
    assert not ArchiveTree.scan(d).has_folders()
    n = std.create_dirs(d)
    assert n > 1000 and (d / "风力发电机组" / "AG41" / "基础浇筑").is_dir()
    assert (d / "说明.txt").read_text(encoding="utf-8") == "x"
    assert std.create_dirs(d) == 0            # 再建一次不重复
    t = ArchiveTree.scan(d)
    assert t.has_folders() and t.resolve("风力发电机组", "AG41", None, "基础浇筑").status == "ok"


def test_spec_change_marks_rerecognize(env, tmp_path):
    """换了归档目录（目录树词表变化）后，旧识别结果自动作废并可重新识别；人工改过的保留。"""
    org, archive, src = env
    empty = tmp_path / "空归档"
    empty.mkdir()
    o2 = Organizer(empty, org.settings, mock=True)
    o2._mock_response = org._mock_response
    o2.add_sources([src], progress=lambda m: None)
    o2.recognize(progress=lambda m: None)
    assert not o2.pending_items()
    assert all(it.decision == REVIEW for it in o2.items if it.status == "recognized")
    o2.items[0].user_edited = True
    items = o2.items
    n_rec = sum(1 for it in items if it.status == "recognized")
    o2.close()
    n = org.adopt(items)
    assert n >= len(TRUTH)
    pend = org.pending_items()
    assert len(pend) == n_rec - 1 and items[0] not in pend     # 人工改过的不重识别
    org.recognize(progress=lambda m: None)
    it = {x.name: x for x in org.items}
    assert it["a2.jpg"].decision == READY and it["a2.jpg"].target_dir == "风力发电机组/WN05/塔筒吊装"


def _jpeg_bytes(seed: int) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (320, 240), (seed * 37 % 255, seed * 91 % 255, 120)).save(buf, "JPEG")
    return buf.getvalue()


def test_zip_origin_dups_and_corrupt(env, tmp_path):
    """ZIP：正常图 / 批内重复 / 库存重复 / 损坏图 / 截断图；台账记录 ZIP 名 + 包内路径。"""
    org, archive, src = env
    org.index_archive(progress=lambda m: None)
    stock = (archive / "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_001.jpg").read_bytes()
    z = tmp_path / "样例照片.zip"
    good = _jpeg_bytes(201)
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("某班组/施工照片_01.jpg", good)
        zf.writestr("某班组/施工照片_02.jpg", _jpeg_bytes(202))
        zf.writestr("某班组/施工照片_01_副本.jpg", good)          # 批内重复
        zf.writestr("其他/库存照片.jpg", stock)                   # 归档目录已有
        zf.writestr("某班组/损坏.jpg", b"\xff\xd8not a jpeg")
        zf.writestr("某班组/截断.jpg", _jpeg_bytes(203)[:300])
    st = org.add_sources([z], progress=lambda m: None)
    assert st["dup_batch"] == 1 and st["dup_archive"] == 1 and st["unreadable"] == 2
    assert sorted(st["unreadable_names"]) == ["某班组/截断.jpg", "某班组/损坏.jpg"]
    it = {x.origin_rel: x for x in org.items}
    assert it["某班组/施工照片_01.jpg"].origin == "样例照片.zip → 某班组/施工照片_01.jpg"
    assert "损坏" in it["某班组/损坏.jpg"].notes[0]
    assert "批内重复" in it["某班组/施工照片_01_副本.jpg"].notes[0]
    assert "库存重复" in it["其他/库存照片.jpg"].notes[0]
    c = org.counts()
    assert c["unreadable"] == 2 and c["dup"] == 2 and c["unrecognized"] == 2
    assert c["to_formal"] == 0 and c["to_review"] == 0      # 未识别前没有可写入的照片
    org.recognize(progress=lambda m: None)                  # 模拟结果：无位置 → 复核区
    org.set_fields([org.items.index(it["某班组/施工照片_01.jpg"])], category="风力发电机组",
                   location="WN05", process="塔筒吊装", date="2026-12-05")
    c = org.counts()
    assert (c["to_formal"], c["to_review"]) == (1, 1)
    org.archive(progress=lambda m: None)
    rows = ledger(archive)
    origins = sorted(r["照片来源"] for r in rows)
    assert origins == ["样例照片.zip → 某班组/施工照片_01.jpg", "样例照片.zip → 某班组/施工照片_02.jpg"]
    assert all("unzipped" not in r["照片来源"] for r in rows)
    assert rows[0]["来源压缩包/文件夹（完整路径）"] == str(z.resolve())
    # 损坏的压缩包：给出提示，不中断
    bad = tmp_path / "坏.zip"
    bad.write_bytes(b"PK\x03\x04 broken")
    st = org.add_sources([bad], progress=lambda m: None)
    assert st["bad_zip"] and "坏.zip" in st["bad_zip"][0]


def test_preview_does_not_change_items(env):
    org, archive, src = env
    org.add_sources([src / "a7.jpg"], progress=lambda m: None)
    org.recognize(progress=lambda m: None)
    i = by_name(org, "a7.jpg")
    before = (org.items[i].decision, org.items[i].target_dir, org.items[i].new_name)
    p = org.preview(i, location="WN05", process="塔筒吊装", date="2026-12-05")
    assert p.decision == READY and p.target_dir == "风力发电机组/WN05/塔筒吊装"
    assert p.new_name == "WN05_塔筒吊装_20261205_001.jpg"
    assert (org.items[i].decision, org.items[i].target_dir, org.items[i].new_name) == before


def test_legacy_db_and_batch(tmp_path):
    """旧版（v0.2.1）数据库和批次文件：能打开，台账来源还原为压缩包，状态改用新写法。"""
    import json
    import sqlite3
    raw = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text(encoding="utf-8"))
    raw["work_dir"] = str(tmp_path / "work")
    sp = tmp_path / "settings.yaml"
    sp.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    settings = load_settings(sp)
    archive = make_archive(tmp_path / "归档")
    z = tmp_path / "旧压缩包.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("班组A/旧照片.jpg", _jpeg_bytes(301))
        zf.writestr("班组A/待整理.jpg", _jpeg_bytes(302))
    # 模拟 v0.2.1：解压目录（无来源清单）+ 旧表结构 + 旧批次文件
    import hashlib
    h = hashlib.sha1(str(z.resolve()).encode("utf-8")).hexdigest()[:12]
    unz = tmp_path / "work" / "unzipped" / h
    with zipfile.ZipFile(z) as zf:
        zf.extractall(unz)
    db = sqlite3.connect(tmp_path / "work" / "v01.db")
    db.executescript("""CREATE TABLE archive_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, ts TEXT, root TEXT,
        src_path TEXT, src_name TEXT, sha256 TEXT, dest_rel TEXT, size INTEGER,
        category TEXT, location TEXT, sub_part TEXT, process TEXT, shoot_date TEXT,
        photographer TEXT, decision TEXT, note TEXT, undone INTEGER DEFAULT 0);""")
    db.execute("INSERT INTO archive_log (batch_id, ts, root, src_path, src_name, sha256, dest_rel,"
               " decision) VALUES ('b1','2026-12-01T10:00:00',?,?,?,'', ?, '已归档')",
               (str(archive.resolve()), str(unz / "班组A" / "旧照片.jpg"), "旧照片.jpg",
                "风力发电机组/WN05/塔筒吊装/WN05_塔筒吊装_20261201_001.jpg"))
    db.commit()
    db.close()
    f = unz / "班组A" / "待整理.jpg"
    old_item = {"src": str(f), "name": f.name, "sha256": sha256_file(f), "size": f.stat().st_size,
                "qhash": "x", "source_root": str(z), "status": "new", "decision": "review",
                "notes": [], "new_dirs": [], "user_edited": False}
    bf = tmp_path / "work" / "batches" / "current.json"
    bf.parent.mkdir(parents=True)
    bf.write_text(json.dumps({"root": str(archive.resolve()), "template": "{部位}_{工序}_{日期}_{序号}",
                              "items": [old_item]}, ensure_ascii=False), encoding="utf-8")
    org = Organizer(archive, settings, mock=True)
    rows = org.ledger_rows()
    assert rows[0]["status"] == "已正式归档"
    assert rows[0]["origin"].endswith("→ 班组A/旧照片.jpg")      # 无清单时也不再显示解压路径
    assert org.load_batch() == 1
    it = org.items[0]
    assert it.origin == "旧压缩包.zip → 班组A/待整理.jpg"
    # 载入旧批次后已补写来源清单，旧台账记录也还原出压缩包名
    assert org.ledger_rows()[0]["origin"] == "旧压缩包.zip → 班组A/旧照片.jpg"
    assert org.export_ledger().exists()
    org.close()


def test_archive_prompt_a2_tolerant_names(tmp_path):
    from photo_sorter.archive_prompt import ARCHIVE_PROMPT_VERSION, archive_spec, normalize_archive
    tree = ArchiveTree.scan(make_archive(tmp_path / "归档"))
    r = normalize_archive({"category": "风力发电机组：风机及箱变", "location": "WN05",
                           "process": "塔筒吊装：塔筒起吊对接", "sub_part": "null"}, tree)
    assert r["category"] == "风力发电机组" and r["process"] == "塔筒吊装" and r["sub_part"] is None
    spec = archive_spec(tree)
    assert ARCHIVE_PROMPT_VERSION == "a2" and spec.key.startswith("a2-")

    class Img:
        def data_url(self):
            return "data:image/jpeg;base64,"
    msgs = spec.build(Img(), {"exif_time": None, "device": None,
                              "rel_path": "2026_10_01 WN12风机 t2塔筒拼装.jpg"})
    text = msgs[1]["content"][1]["text"]
    assert "原文件名：2026_10_01 WN12风机 t2塔筒拼装.jpg" in text and "易混工序区分要点" in text
    assert spec.parse('[{"category": "风力发电机组", "process": "塔筒吊装"}]')["process"] == "塔筒吊装"
