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
from photo_sorter.organizer import CONFIRM, DONE, READY, REVIEW, SKIP, Organizer, _max_seq  # noqa: E402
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
    assert all(x.decision in (DONE, SKIP) for x in org.items)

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
