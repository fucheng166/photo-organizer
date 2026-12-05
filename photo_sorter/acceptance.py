"""打包后验收：PhotoOrganizer.exe --acceptance <输出文件夹>

在真实的主窗口上（模拟模式，不调用 API）自动走一遍：
  旧版数据兼容 → 导入 ZIP（正常/批内重复/库存重复/损坏）和文件夹 → 识别 → 修改并预览
  → 确认归档（正式归档 + 人工复核）→ 对照 主界面计数 / 台账 / 实际文件 → 撤销 → 再对照。
同时模拟受限 Windows 会话中凭据管理器拒绝访问（CredRead: WinError 5）。
结果写入 <输出文件夹>/验收报告.md、report.json、截图和台账副本；全部通过时退出码为 0。
所有文件只写在输出文件夹内，不会写到程序目录。
"""
from __future__ import annotations

import hashlib
import re
import io
import json
import shutil
import sqlite3
import sys
import time
import traceback
import zipfile
from pathlib import Path

import yaml
from PIL import Image, ImageDraw

STOCK_REL = "风力发电机组/AG41/基础浇筑/AG41_基础浇筑_20261101_001.jpg"


class Checker:
    def __init__(self):
        self.items: list[dict] = []

    def check(self, name: str, ok: bool, detail="") -> bool:
        detail = re.sub(r"<[^>]+>", "", str(detail)).replace("&nbsp;", " ")
        self.items.append({"name": name, "ok": bool(ok), "detail": detail})
        return ok

    @property
    def passed(self) -> bool:
        return bool(self.items) and all(i["ok"] for i in self.items)


def _jpeg(seed: int, text: str = "", size=(1600, 1200)) -> bytes:
    im = Image.new("RGB", size, (seed * 37 % 200 + 30, seed * 91 % 200 + 30, 140))
    d = ImageDraw.Draw(im)
    d.rectangle([40, size[1] - 220, 900, size[1] - 40], fill=(0, 0, 0))
    d.text((60, size[1] - 200), f"WATERMARK {text} #{seed}", fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85)
    return buf.getvalue()


def _ledger_rows(path: Path) -> list[dict]:
    from openpyxl import load_workbook
    ws = load_workbook(path).active
    rows = list(ws.iter_rows(values_only=True))
    return [dict(zip(rows[0], r)) for r in rows[1:]]


def run(out: Path) -> Checker:
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QMessageBox

    from . import gui_main as g
    from .config import load_settings
    from .organizer import CONFIRM, DONE, READY, REVIEW, SENT
    from .paths import bundle_dir
    from .tree import ArchiveTree, standard_tree_text
    from .v01_flow import setup_logging

    ck = Checker()
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    shots = out / "截图"
    shots.mkdir()
    work = out / "work"
    raw = yaml.safe_load((bundle_dir() / "config" / "settings.example.yaml")
                         .read_text(encoding="utf-8"))
    raw["work_dir"] = str(work)
    sp = out / "settings.yaml"
    sp.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    settings = load_settings(sp)
    setup_logging(work)

    # ---------- 界面替身：设置写到输出目录，弹窗自动回答“是”并记录 ----------
    ini = str(out / "界面设置.ini")
    g.load_settings = lambda *a, **k: settings
    g.QSettings = lambda *a: QSettings(ini, QSettings.IniFormat)
    msgs: list[tuple[str, str, str]] = []

    def rec(kind, ret=None):
        def f(*a, **k):
            msgs.append((kind, str(a[1]) if len(a) > 1 else "", str(a[2]) if len(a) > 2 else ""))
            return ret
        return staticmethod(f)
    QMessageBox.question = rec("question", QMessageBox.Yes)
    QMessageBox.information = rec("information")
    QMessageBox.warning = rec("warning")
    QMessageBox.critical = rec("critical")
    g.QDesktopServices.openUrl = staticmethod(lambda *a: True)

    # ---------- 模拟受限会话：凭据管理器读取被拒绝 ----------
    keyring_calls = []
    try:
        import keyring

        def denied(*a, **k):
            keyring_calls.append(a)
            raise OSError(5, "CredRead", "拒绝访问。")
        keyring.get_password = denied
    except ImportError:
        pass

    app = QApplication.instance()

    def wait(w, extra=0.3):
        t = time.time()
        while w.is_busy() or time.time() - t < extra:
            app.processEvents()
            time.sleep(0.02)
            if time.time() - t > 120:
                raise TimeoutError("后台任务超时")
        app.processEvents()

    # ---------- 测试数据 ----------
    archive = out / "验收归档目录"
    archive.mkdir()
    n_dirs = ArchiveTree.from_text(standard_tree_text()).create_dirs(archive)
    stock = _jpeg(1, "STOCK")
    (archive / STOCK_REL).write_bytes(stock)

    src_root = out / "待整理"
    src_root.mkdir()
    sample_zip = src_root / "样例照片.zip"
    good = {i: _jpeg(10 + i, f"photo{i:02d}") for i in range(1, 7)}
    with zipfile.ZipFile(sample_zip, "w") as zf:
        for i, b in good.items():
            zf.writestr(f"某班组/施工照片_{i:02d}.jpg", b)
        zf.writestr("某班组/施工照片_01_副本.jpg", good[1])        # 批内重复
        zf.writestr("其他/库存照片.jpg", stock)                     # 归档目录里已有
        zf.writestr("某班组/损坏.jpg", b"\xff\xd8 this is not a jpeg")
        zf.writestr("某班组/截断.jpg", _jpeg(99)[:500])
    folder = src_root / "微信下载"
    (folder / "微信").mkdir(parents=True)
    wx = {1: _jpeg(31, "wx1"), 2: _jpeg(32, "wx2")}
    for i, b in wx.items():
        (folder / "微信" / f"微信图片_{i:02d}.jpg").write_bytes(b)

    # ---------- 旧版（v0.2.1）数据：旧表结构 + 旧批次文件 + 无来源清单的解压目录 ----------
    old_zip = src_root / "旧批次.zip"
    old_pending = _jpeg(41, "old-pending")
    with zipfile.ZipFile(old_zip, "w") as zf:
        zf.writestr("班组A/旧照片.jpg", _jpeg(40, "old-archived"))
        zf.writestr("班组A/待整理.jpg", old_pending)
    h = hashlib.sha1(str(old_zip.resolve()).encode("utf-8")).hexdigest()[:12]
    unz = work / "unzipped" / h
    with zipfile.ZipFile(old_zip) as zf:
        zf.extractall(unz)
    db = sqlite3.connect(work / "v01.db")
    db.executescript("""CREATE TABLE IF NOT EXISTS archive_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id TEXT, ts TEXT, root TEXT,
        src_path TEXT, src_name TEXT, sha256 TEXT, dest_rel TEXT, size INTEGER,
        category TEXT, location TEXT, sub_part TEXT, process TEXT, shoot_date TEXT,
        photographer TEXT, decision TEXT, note TEXT, undone INTEGER DEFAULT 0);""")
    db.execute("INSERT INTO archive_log (batch_id, ts, root, src_path, src_name, sha256, dest_rel,"
               " category, location, process, decision) VALUES "
               "('old','2026-12-01T09:00:00',?,?,?,'',?,'风力发电机组','AG41','基础浇筑','已归档')",
               (str(archive.resolve()), str(unz / "班组A" / "旧照片.jpg"), "旧照片.jpg", STOCK_REL))
    db.commit()
    db.close()
    pend = unz / "班组A" / "待整理.jpg"
    (work / "batches").mkdir(parents=True)
    (work / "batches" / "current.json").write_text(json.dumps({
        "root": str(archive.resolve()), "template": "{部位}_{工序}_{日期}_{序号}",
        "items": [{"src": str(pend), "name": pend.name,
                   "sha256": hashlib.sha256(old_pending).hexdigest(), "size": len(old_pending),
                   "qhash": "", "source_root": str(old_zip), "status": "new",
                   "decision": "review", "notes": [], "new_dirs": [], "user_edited": False}],
    }, ensure_ascii=False), encoding="utf-8")
    # 旧格式台账（旧列名）也放一份，新版应能直接覆盖为新格式
    from openpyxl import Workbook
    (archive / "_整理记录").mkdir()
    wb = Workbook()
    wb.active.append(["序号", "工程大类", "位置", "子部位", "工序", "拍摄日期", "拍摄人", "照片来源",
                      "原始文件名", "归档文件名", "存储路径", "复核状态", "归档时间", "备注"])
    wb.active.append([1, "风力发电机组", "AG41", None, "基础浇筑", None, None, str(unz / "班组A"),
                      "旧照片.jpg", Path(STOCK_REL).name, str(Path(STOCK_REL).parent), "已归档",
                      "2026-12-01T09:00:00", ""])
    wb.save(archive / "_整理记录" / "影像台账.xlsx")

    # 模拟识别结果（按文件内容决定）
    sha = lambda b: hashlib.sha256(b).hexdigest()  # noqa: E731

    def r(cat, loc, proc, date, **kw):
        d = {"watermark_text": f"{loc}|{proc}", "category": cat, "location": loc,
             "sub_part": None, "process": proc, "process_is_new": False, "shoot_date": date,
             "photographer": "验收", "shot": "全景", "scene": "验收模拟", "reason": "验收模拟",
             "is_construction": True, "conflict": False, "need_review": False,
             "review_reason": None}
        d.update(kw)
        return d
    W = "风力发电机组"
    answers = {
        sha(good[1]): r(W, "AG41", "基础浇筑", "2026-12-01"),
        sha(good[2]): r(W, "AG41", "基础浇筑", "2026-12-01"),
        sha(good[3]): r(W, "AG41", "垫层施工", "2026-12-02"),
        sha(good[4]): r(W, None, "基础浇筑", "2026-12-03"),                    # 无位置 → 复核
        sha(good[5]): r(W, "AG41", "基础验槽", "2026-12-04", need_review=True,
                        review_reason="水印模糊"),                             # 需确认
        sha(good[6]): r(W, "AG41", "二次灌浆施工", None),                     # 日期不详
        sha(wx[1]): r(W, "AG41", "基础验槽", "2026-12-05"),
        sha(wx[2]): r(W, "AG41", "基础验槽", "2026-12-05", is_construction=False),  # 非施工
        sha(old_pending): r(W, "AG41", "平台清表", "2026-11-30"),
    }

    # ================= 1. 启动（模拟模式不读凭据管理器） =================
    w = g.MainWindow(mock=True)
    w.resize(1500, 920)
    w.show()
    app.processEvents()
    ck.check("模拟模式启动：不读取 API 密钥（凭据管理器调用 0 次）", not keyring_calls,
             f"调用次数 {len(keyring_calls)}；密钥区显示：{w.lbl_key.text()}")
    banner = getattr(w, "banner", None)
    ck.check("模拟模式提示条写明“本次费用 ¥0”和“写入所选目录”",
             banner is not None and "¥0" in banner.text() and "写入所选归档目录" in banner.text(),
             banner.text() if banner else "无提示条")

    # ================= 2. 打开归档目录（含旧批次、旧数据库） =================
    w.open_archive(archive, restore=True)
    wait(w)
    org = w.org
    org._mock_response = lambda s: answers.get(s, r(W, None, None, None))
    ck.check("打开含旧版数据的归档目录", org is not None and org.tree.has_folders(),
             f"标准目录树 {n_dirs} 个文件夹；{w.lbl_tree.text()}")
    old = [it for it in org.items if it.name == "待整理.jpg"]
    ck.check("读取旧批次记录（v0.2.1 格式）并还原 ZIP 来源",
             len(old) == 1 and old[0].origin == "旧批次.zip → 班组A/待整理.jpg",
             old[0].origin if old else "未恢复")

    # ================= 3. 导入 ZIP 和文件夹 =================
    n_warn = len([m for m in msgs if m[0] == "warning"])
    w._add([sample_zip])
    wait(w)
    by_rel = {it.origin_rel: it for it in org.items}
    warn = [m for m in msgs if m[0] == "warning"][n_warn:]
    ck.check("ZIP 批内重复被跳过",
             by_rel.get("某班组/施工照片_01_副本.jpg") is not None
             and by_rel["某班组/施工照片_01_副本.jpg"].status == "dup_batch",
             by_rel.get("某班组/施工照片_01_副本.jpg") and by_rel["某班组/施工照片_01_副本.jpg"].notes)
    ck.check("ZIP 库存重复（归档目录已有）被跳过",
             by_rel.get("其他/库存照片.jpg") is not None
             and by_rel["其他/库存照片.jpg"].status == "dup_archive",
             by_rel.get("其他/库存照片.jpg") and by_rel["其他/库存照片.jpg"].notes)
    bad = [by_rel.get("某班组/损坏.jpg"), by_rel.get("某班组/截断.jpg")]
    ck.check("损坏图（无效文件、截断文件）标记为损坏并跳过",
             all(b is not None and b.status == "unreadable" for b in bad),
             [(b.origin_rel, b.notes) for b in bad if b])
    ck.check("损坏图有明确弹窗提示", bool(warn) and "损坏" in warn[0][2]
             and "某班组/损坏.jpg" in warn[0][2] and "某班组/截断.jpg" in warn[0][2],
             warn[0][2] if warn else "没有弹窗")
    w._add([folder])
    wait(w)
    w.cmb_filter.setCurrentIndex(0)
    c = org.counts()
    ck.check("识别前“确认归档”不可用，并提示待识别张数",
             not w.btn_archive.isEnabled() and f"还有 {c['unrecognized']} 张待识别"
             in w.lbl_archive_hint.text(), w.lbl_archive_hint.text())
    w.table.selectRow(0)
    app.processEvents()
    w.grab().save(str(shots / "1_导入后.png"))

    # ================= 4. 识别 =================
    w.start_recognize()
    wait(w)
    c = org.counts()
    ck.check("识别后：可正式归档 6、送人工复核 3（与预设结果一致）",
             (c["to_formal"], c["to_review"]) == (6, 3),
             f"to_formal={c['to_formal']} to_review={c['to_review']}；{w.lbl_counts.text()}")
    ck.check("有照片要写入时“确认归档”可用，旁边显示本次张数",
             w.btn_archive.isEnabled() and "正式归档 6 张，送人工复核 3 张" in w.lbl_archive_hint.text(),
             w.lbl_archive_hint.text())

    # ================= 5. 选中照片：完整路径、修改预览、应用 =================
    def select_item(pred):
        for r_, i in enumerate(w._rows):
            if pred(org.items[i]):
                w.table.clearSelection()
                w.table.selectRow(r_)
                app.processEvents()
                return org.items[i]
        return None
    it1 = select_item(lambda x: x.origin_rel == "某班组/施工照片_01.jpg")
    exp1 = str(archive.resolve() / "风力发电机组/AG41/基础浇筑/AG41_基础浇筑_20261201_001.jpg")
    ck.check("选中照片后右侧显示完整拟归档路径和新文件名",
             it1 is not None and exp1 in w.lbl_dest.text().replace("&amp;", "&")
             and "AG41_基础浇筑_20261201_001.jpg" in w.lbl_dest.text(), w.lbl_dest.text())
    it4 = select_item(lambda x: x.origin_rel == "某班组/施工照片_04.jpg")
    before = it4.decision if it4 else None
    w.ed_loc.setCurrentText("AG41")
    t = time.time()
    while time.time() - t < 0.6:
        app.processEvents()
        time.sleep(0.02)
    prev_txt = w.lbl_dest.text()
    ck.check("修改位置后右侧实时预览新路径（未应用前不改列表）",
             "修改后预览" in prev_txt and "AG41_基础浇筑_20261203_001.jpg" in prev_txt
             and it4.decision == before == REVIEW, prev_txt)
    w.apply_edit()
    app.processEvents()
    after_txt = w.lbl_dest.text()
    ck.check("应用修改后同步刷新：变为可归档，显示最终路径",
             it4.decision == READY and "修改后预览" not in after_txt
             and str(archive.resolve() / "风力发电机组/AG41/基础浇筑/AG41_基础浇筑_20261203_001.jpg")
             in after_txt, after_txt)
    widths = {g.COLS[i]: w.table.columnWidth(i) for i in range(len(g.COLS))}
    ck.check("列宽：状态/文件名/位置/目标文件夹不被说明列挤占",
             widths["状态"] >= 100 and widths["原文件名"] >= 120 and widths["位置"] >= 64
             and widths["目标文件夹"] >= 150 and widths["说明"] <= g.NOTE_W + 400,
             widths)
    w.grab().save(str(shots / "2_识别后_选中照片详情.png"))
    w.open_viewer()
    app.processEvents()
    time.sleep(0.3)
    app.processEvents()
    v = getattr(w, "_viewer", None)
    ck.check("照片预览可点开大图", v is not None and v.isVisible() and v.pm is not None,
             v.lbl_zoom.text() if v else "未打开")
    if v:
        v.grab().save(str(shots / "3_大图_适应窗口.png"))
        v.zoom_to(1.0)
        app.processEvents()
        v.grab().save(str(shots / "3_大图_原始大小.png"))
        v.close()

    # ================= 6. 确认归档 =================
    n_info = len([m for m in msgs if m[0] == "information"])
    w.do_archive()
    wait(w)
    info = [m for m in msgs if m[0] == "information"][n_info:]
    done_msg = info[-1][2] if info else ""
    c = org.counts()
    ck.check("完成弹窗：正式归档 7 张、送人工复核 2 张",
             "正式归档 7 张，送人工复核 2 张" in done_msg, done_msg.split("\n")[0])
    ck.check("关掉弹窗后主表分别计数：已正式归档 7、已送人工复核 2",
             c[DONE] == 7 and c[SENT] == 2 and "已正式归档 7" in w.lbl_counts.text()
             and "已送人工复核 2" in w.lbl_counts.text(), w.lbl_counts.text())
    rows_by = {}
    for idx, (name, key) in enumerate(g.FILTERS):
        w.cmb_filter.setCurrentIndex(idx)
        app.processEvents()
        rows_by[name] = w.table.rowCount()
    w.cmb_filter.setCurrentIndex(0)
    ck.check("筛选“已正式归档”7 行、“已送人工复核”2 行",
             rows_by.get("已正式归档") == 7 and rows_by.get("已送人工复核") == 2, rows_by)
    ledger = archive / "_整理记录" / "影像台账.xlsx"
    rows = _ledger_rows(ledger)
    shutil.copy2(ledger, out / "影像台账_归档后.xlsx")
    new_rows = [x for x in rows if x["原始文件名"] != "旧照片.jpg"]
    n_f = sum(1 for x in new_rows if x["归档状态"] == "已正式归档")
    n_r = sum(1 for x in new_rows if x["归档状态"] == "已送人工复核")
    ck.check("台账与主界面一致：正式 7 / 复核 2", (n_f, n_r) == (7, 2), f"台账 正式 {n_f} 复核 {n_r}")
    real = [p for p in archive.rglob("*.jpg")]
    rel = [p.relative_to(archive).as_posix() for p in real]
    in_review = [x for x in rel if x.startswith("人工复核区/")]
    formal = [x for x in rel if not x.startswith("人工复核区/") and x != STOCK_REL]
    ck.check("实际文件与台账一致：正式目录 7 张、人工复核区 2 张",
             len(formal) == 7 and len(in_review) == 2
             and all((archive / x["存储路径"] / x["归档文件名"]).exists() for x in new_rows),
             {"正式": formal, "复核区": in_review})
    origins = {x["原始文件名"]: x["照片来源"] for x in rows}
    ck.check("台账来源：ZIP 记为“压缩包名 → 包内路径”，不出现 unzipped 解压路径",
             origins.get("施工照片_01.jpg") == "样例照片.zip → 某班组/施工照片_01.jpg"
             and all("unzipped" not in (o or "") for o in origins.values()), origins)
    ck.check("台账来源：文件夹导入记为“导入根目录 → 相对路径”",
             origins.get("微信图片_01.jpg") == f"{folder} → 微信/微信图片_01.jpg",
             origins.get("微信图片_01.jpg"))
    ck.check("旧台账记录可继续读取：旧照片来源还原为 旧批次.zip，状态改为新写法",
             origins.get("旧照片.jpg") == "旧批次.zip → 班组A/旧照片.jpg"
             and next(x for x in rows if x["原始文件名"] == "旧照片.jpg")["归档状态"] == "已正式归档",
             origins.get("旧照片.jpg"))
    ck.check("归档后没有待写入照片，“确认归档”变为不可用",
             not w.btn_archive.isEnabled(), w.lbl_archive_hint.text())
    w.grab().save(str(shots / "4_归档后.png"))

    # ================= 7. 撤销 =================
    n_info = len([m for m in msgs if m[0] == "information"])
    w.do_undo()
    wait(w)
    info = [m for m in msgs if m[0] == "information"][n_info:]
    rows2 = _ledger_rows(ledger)
    shutil.copy2(ledger, out / "影像台账_撤销后.xlsx")
    rel2 = [p.relative_to(archive).as_posix() for p in archive.rglob("*.jpg")]
    c = org.counts()
    ck.check("撤销：本批复制的 9 个文件全部删除，库存照片保留",
             rel2 == [STOCK_REL] and not list(archive.glob("人工复核区/*")), rel2)
    ck.check("撤销：台账只剩旧记录（本批 9 条已移除）",
             [x["原始文件名"] for x in rows2] == ["旧照片.jpg"],
             [x["原始文件名"] for x in rows2])
    ck.check("撤销：主表计数回退（已正式归档 0、已送人工复核 0，待写入 7+2）",
             c[DONE] == 0 and c[SENT] == 0 and (c["to_formal"], c["to_review"]) == (7, 2)
             and w.btn_archive.isEnabled(), w.lbl_counts.text())
    ck.check("撤销提示写明删除文件数和台账记录数",
             bool(info) and "已删除 9 个文件" in info[-1][2] and "台账已移除 9 条" in info[-1][2],
             info[-1][2] if info else "")
    ck.check("原始 ZIP 和文件夹未被改动",
             sample_zip.exists() and all((folder / "微信" / f"微信图片_{i:02d}.jpg").read_bytes() == b
                                         for i, b in wx.items()), "")
    w.grab().save(str(shots / "5_撤销后.png"))

    # ================= 7b. 接口与模型设置窗口（模拟模式测试按钮）=================
    from .apitest import make_test_image
    from .gui_main import ApiDialog
    data_url, code = make_test_image()
    dlg = ApiDialog(w.settings, w, mock=True)
    dlg.show()
    dlg.run_test("flash")
    app.processEvents()
    dlg.grab().save(str(shots / "7_接口与模型设置.png"))
    ck.check("接口与模型设置窗口可打开，测试按钮可用；测试图可生成",
             "测试通过" in dlg.lbl_result.text() and len(data_url) > 1000 and code.startswith("PS-"),
             re.sub(r"<[^>]+>", "", dlg.lbl_result.text())[:120])
    dlg.reject()

    # ================= 8. 深色主题下的提示条 =================
    from . import theme
    w.grab().save(str(shots / "6_浅色主题_主窗口.png"))
    theme.apply_theme(app, "dark")
    w.refresh_table()
    app.processEvents()
    if banner:
        img = banner.grab().toImage()
        bg = img.pixelColor(3, img.height() // 2)
        dark_px = sum(1 for x in range(0, img.width(), 2) for y in range(0, img.height(), 2)
                      if img.pixelColor(x, y).lightness() < 90)
        banner.grab().save(str(shots / "6_深色主题_提示条.png"))
        ck.check("深色主题：提示条为浅底深字（文字像素可见）",
                 bg.lightness() > 180 and dark_px > 50,
                 f"底色亮度 {bg.lightness()}，深色文字像素 {dark_px}")
    w.grab().save(str(shots / "6_深色主题_主窗口.png"))
    theme.apply_theme(app, "light")
    w.close()
    app.processEvents()

    # ================= 9. 正式模式 + 凭据管理器拒绝访问 =================
    keyring_calls.clear()
    try:
        w2 = g.MainWindow(mock=False)
        w2.show()
        app.processEvents()
        ok = True
        detail = f"凭据管理器调用 {len(keyring_calls)} 次（均被拒绝）；密钥区：{w2.lbl_key.text()}"
        w2.close()
    except Exception as e:  # noqa: BLE001
        ok, detail = False, f"{type(e).__name__}: {e}"
    ck.check("正式模式下凭据管理器拒绝访问（CredRead WinError 5）也能打开主界面", ok, detail)
    crit = [m for m in msgs if m[0] == "critical"]
    ck.check("全程没有出错弹窗", not crit, crit)
    return ck


def write_report(out: Path, ck: Checker, error: str | None = None):
    import platform

    from . import __version__
    frozen = getattr(sys, "frozen", False)
    head = [f"# 验收报告 v{__version__}", "",
            f"- 运行方式：{'打包后的 EXE（' + sys.executable + '）' if frozen else '源码'}",
            f"- 系统：{platform.platform()}",
            f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
            f"- 结果：{'全部通过' if ck.passed and not error else '有未通过项'}"
            f"（{sum(i['ok'] for i in ck.items)}/{len(ck.items)}）", "",
            "| # | 检查项 | 结果 | 详情 |", "|---|---|---|---|"]
    for n, i in enumerate(ck.items, 1):
        d = i["detail"].replace("|", "/").replace("\n", " ")[:400]
        head.append(f"| {n} | {i['name']} | {'通过' if i['ok'] else '**未通过**'} | {d} |")
    if error:
        head += ["", "## 异常", "```", error, "```"]
    (out / "验收报告.md").write_text("\n".join(head), encoding="utf-8")
    (out / "report.json").write_text(json.dumps(
        {"version": __version__, "frozen": frozen, "passed": ck.passed and not error,
         "checks": ck.items, "error": error}, ensure_ascii=False, indent=1), encoding="utf-8")


def main(argv) -> int:
    from PySide6.QtWidgets import QApplication
    i = argv.index("--acceptance")
    out = Path(argv[i + 1] if len(argv) > i + 1 else "验收结果").resolve()
    app = QApplication.instance() or QApplication([a for a in argv if a != "--acceptance"])
    app.setApplicationName("施工影像整理归档-验收")
    from . import theme
    theme.apply_theme(app, "light")
    ck, err = Checker(), None
    try:
        ck = run(out)
    except Exception:  # noqa: BLE001
        err = traceback.format_exc()
    out.mkdir(parents=True, exist_ok=True)
    write_report(out, ck, err)
    return 0 if ck.passed and not err else 1
