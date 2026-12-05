"""主窗口：整理归档。

上方：选归档目录 → 添加待整理照片 → 开始识别
中间：结果列表（左）+ 照片预览与修改（右）
下方：命名规则 → 确认归档 / 撤销上一批 / 打开台账
"""
from __future__ import annotations

import os
import re
import sys
import threading
from pathlib import Path

from PIL import Image, ImageOps
from PySide6.QtCore import QSettings, Qt, QThread, QUrl
from PySide6.QtGui import QAction, QBrush, QColor, QDesktopServices, QFont, QImage, QPixmap
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox,
                               QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow,
                               QMessageBox, QProgressBar, QPushButton, QScrollArea,
                               QSizePolicy, QSplitter, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from . import __version__
from .config import load_settings
from .gui_v01 import Worker
from .tree import ArchiveTree, standard_tree_text
from .organizer import (CONFIRM, DECISION_TEXT, DEFAULT_TEMPLATE, DONE, READY, REVIEW, SKIP,
                        TEMPLATE_HELP, Organizer)
from .secret_store import get_api_key, mask, save_api_key

COLORS = {READY: "#d4edda", CONFIRM: "#fff3cd", REVIEW: "#f8d7da", SKIP: "#e2e3e5",
          DONE: "#cce5ff"}
MODELS = [("plus", "标准模型（推荐）"), ("flash", "低价模型"), ("max", "高级模型")]
COLS = ["状态", "原文件名", "大类", "位置", "子部位", "工序", "拍摄日期", "新文件名", "目标文件夹",
        "说明"]
FILTERS = [("全部", None), ("可归档", READY), ("需确认", CONFIRM), ("放复核区", REVIEW),
           ("跳过（重复等）", SKIP), ("已归档", DONE)]


def load_preview(path: str, max_side: int = 900) -> QPixmap | None:
    """用 Pillow 读取（支持 HEIC），修正方向后转成 Qt 图片。"""
    try:
        with Image.open(path) as im:
            im = ImageOps.exif_transpose(im)
            im.thumbnail((max_side, max_side))
            im = im.convert("RGB")
            data = im.tobytes("raw", "RGB")
            qi = QImage(data, im.width, im.height, im.width * 3, QImage.Format_RGB888)
            return QPixmap.fromImage(qi.copy())
    except Exception:
        return None


class MainWindow(QMainWindow):
    def __init__(self, mock: bool = False):
        super().__init__()
        self.mock = mock
        self.settings = load_settings()
        self.qs = QSettings("photo-organizer", "main")
        self.org: Organizer | None = None
        self._thread: QThread | None = None
        self._stop = threading.Event()
        self._rows: list[int] = []          # 表格行 → items 下标
        self._loading_detail = False
        self.setWindowTitle(f"施工影像整理归档 V{__version__}" + ("（模拟模式）" if mock else ""))
        self.resize(1400, 900)
        self.setAcceptDrops(True)
        self._build_menu()

        central = QWidget()
        lay = QVBoxLayout(central)
        if mock:
            w = QLabel("当前为模拟模式：不调用 API、不花钱，识别结果是随机的，仅用于熟悉操作。"
                       "模拟模式下“确认归档”会真的复制文件，请用测试文件夹练习。")
            w.setWordWrap(True)
            w.setStyleSheet("background:#fff3cd;padding:6px;border-radius:4px;")
            lay.addWidget(w)
        lay.addWidget(self._build_top())
        lay.addWidget(self._build_center(), 1)
        lay.addWidget(self._build_bottom())
        self.setCentralWidget(central)
        self._refresh_key()
        self._set_enabled()
        last = self.qs.value("archive_root", "")
        if last and Path(last).is_dir():
            self.open_archive(Path(last), restore=True)

    # ================================================================ 菜单
    def _build_menu(self):
        m = self.menuBar().addMenu("工具")
        a = QAction("设置 API 密钥…", self)
        a.triggered.connect(self.set_key)
        m.addAction(a)
        a = QAction("打开百炼控制台（获取密钥）", self)
        a.triggered.connect(lambda: QDesktopServices.openUrl(
            QUrl("https://bailian.console.aliyun.com/")))
        m.addAction(a)
        m.addSeparator()
        a = QAction("识别准确率测试（V0.1）…", self)
        a.triggered.connect(self.open_v01)
        m.addAction(a)
        a = QAction("打开软件数据文件夹", self)
        a.triggered.connect(lambda: QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(self.settings.work_dir))))
        m.addAction(a)
        a = QAction("查看本月 API 花费", self)
        a.triggered.connect(self.show_spend)
        m.addAction(a)

    # ================================================================ 上方：三步
    def _build_top(self):
        g = QGroupBox()
        v = QVBoxLayout(g)
        # ① 归档目录
        h = QHBoxLayout()
        h.addWidget(self._step("①"))
        h.addWidget(QLabel("归档目录："))
        self.btn_root = QPushButton("选择…")
        self.btn_root.clicked.connect(self.choose_archive)
        self.lbl_root = QLabel("请选择已经建好目录树的归档文件夹（例如“888工序见证照片”）")
        h.addWidget(self.btn_root)
        h.addWidget(self.lbl_root, 1)
        v.addLayout(h)
        self.lbl_tree = QLabel("")
        self.lbl_tree.setStyleSheet("color:#555;margin-left:32px;")
        v.addWidget(self.lbl_tree)
        # ② 待整理照片
        h = QHBoxLayout()
        h.addWidget(self._step("②"))
        h.addWidget(QLabel("待整理照片："))
        self.btn_add_dir = QPushButton("添加文件夹…")
        self.btn_add_dir.clicked.connect(self.add_folder)
        self.btn_add_files = QPushButton("添加照片 / 压缩包…")
        self.btn_add_files.clicked.connect(self.add_files)
        self.btn_clear = QPushButton("清空列表")
        self.btn_clear.clicked.connect(self.clear_items)
        self.lbl_items = QLabel("可以直接把文件夹或照片拖到窗口里")
        for w in (self.btn_add_dir, self.btn_add_files, self.btn_clear):
            h.addWidget(w)
        h.addWidget(self.lbl_items, 1)
        v.addLayout(h)
        # ③ 识别
        h = QHBoxLayout()
        h.addWidget(self._step("③"))
        h.addWidget(QLabel("识别模型："))
        self.cmb_model = QComboBox()
        for k, name in MODELS:
            self.cmb_model.addItem(name, k)
        saved = self.qs.value("model", "plus")
        self.cmb_model.setCurrentIndex(max(0, [k for k, _ in MODELS].index(saved)
                                           if saved in dict(MODELS) else 0))
        self.cmb_model.currentIndexChanged.connect(self._model_changed)
        h.addWidget(self.cmb_model)
        self.btn_start = QPushButton("开始识别")
        self.btn_start.setMinimumHeight(30)
        self.btn_start.clicked.connect(self.start_recognize)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.clicked.connect(lambda: (self._stop.set(), self._log("正在停止…")))
        h.addWidget(self.btn_start)
        h.addWidget(self.btn_stop)
        self.lbl_est = QLabel("")
        h.addWidget(self.lbl_est, 1)
        self.lbl_key = QLabel("")
        self.lbl_key.setStyleSheet("color:#555;")
        h.addWidget(self.lbl_key)
        v.addLayout(h)
        h = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setMaximumHeight(14)
        self.progress.setTextVisible(False)
        self.lbl_status = QLabel("")
        h.addWidget(self.progress, 1)
        h.addWidget(self.lbl_status, 2)
        v.addLayout(h)
        return g

    @staticmethod
    def _step(t):
        lb = QLabel(t)
        f = QFont()
        f.setPointSize(14)
        f.setBold(True)
        lb.setFont(f)
        return lb

    # ================================================================ 中间：列表 + 详情
    def _build_center(self):
        sp = QSplitter(Qt.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        h = QHBoxLayout()
        h.addWidget(self._step("④"))
        h.addWidget(QLabel("检查结果：显示"))
        self.cmb_filter = QComboBox()
        for name, _ in FILTERS:
            self.cmb_filter.addItem(name)
        self.cmb_filter.currentIndexChanged.connect(self.refresh_table)
        h.addWidget(self.cmb_filter)
        self.lbl_counts = QLabel("")
        h.addWidget(self.lbl_counts, 1)
        lv.addLayout(h)
        self.table = QTableWidget(0, len(COLS))
        self.table.setHorizontalHeaderLabels(COLS)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Interactive)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.itemSelectionChanged.connect(self.show_detail)
        lv.addWidget(self.table)
        lv.addWidget(QLabel("提示：按住 Ctrl 或 Shift 可多选，在右侧一次修改多张。"))
        sp.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(4, 0, 0, 0)
        self.lbl_img = QLabel("选择左侧照片查看")
        self.lbl_img.setAlignment(Qt.AlignCenter)
        self.lbl_img.setMinimumSize(360, 270)
        self.lbl_img.setStyleSheet("background:#222;color:#aaa;")
        # 忽略图片自身尺寸，避免放入大图后把下方文字挤压/重叠
        self.lbl_img.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        rv.addWidget(self.lbl_img, 3)
        self.lbl_info = QLabel("")
        self.lbl_info.setWordWrap(True)
        self.lbl_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_info.setAlignment(Qt.AlignTop)
        info_scroll = QScrollArea()
        info_scroll.setWidgetResizable(True)
        info_scroll.setFrameShape(QFrame.NoFrame)
        info_scroll.setWidget(self.lbl_info)
        rv.addWidget(info_scroll, 2)
        form_box = QGroupBox("修改（作用于选中的照片）")
        form = QFormLayout(form_box)
        self.ed_cat = QComboBox()
        self.ed_cat.setEditable(True)
        self.ed_cat.currentTextChanged.connect(self._cat_changed)
        self.ed_loc = QComboBox()
        self.ed_loc.setEditable(True)
        self.ed_loc.currentTextChanged.connect(self._fill_processes)
        self.ed_sub = QComboBox()
        self.ed_sub.setEditable(True)
        self.ed_sub.currentTextChanged.connect(self._fill_processes)
        self.ed_proc = QComboBox()
        self.ed_proc.setEditable(True)
        self.ed_date = QLineEdit()
        self.ed_date.setPlaceholderText("YYYY-MM-DD，不知道就留空")
        form.addRow("大类", self.ed_cat)
        form.addRow("位置", self.ed_loc)
        form.addRow("子部位", self.ed_sub)
        form.addRow("工序", self.ed_proc)
        form.addRow("拍摄日期", self.ed_date)
        rv.addWidget(form_box)
        h = QHBoxLayout()
        self.btn_apply = QPushButton("应用修改")
        self.btn_apply.clicked.connect(self.apply_edit)
        self.btn_confirm = QPushButton("确认无误")
        self.btn_confirm.setToolTip("把选中的“需确认”照片标为可归档")
        self.btn_confirm.clicked.connect(self.confirm_selected)
        self.btn_skip = QPushButton("不归档")
        self.btn_skip.clicked.connect(lambda: self._with_sel(lambda s: self.org.set_skip(s)))
        self.btn_unskip = QPushButton("恢复")
        self.btn_unskip.clicked.connect(lambda: self._with_sel(
            lambda s: self.org.set_skip(s, False)))
        for b in (self.btn_apply, self.btn_confirm, self.btn_skip, self.btn_unskip):
            h.addWidget(b)
        rv.addLayout(h)
        sp.addWidget(right)
        sp.setSizes([900, 480])
        return sp

    # ================================================================ 下方：归档
    def _build_bottom(self):
        g = QGroupBox()
        v = QVBoxLayout(g)
        h = QHBoxLayout()
        h.addWidget(self._step("⑤"))
        h.addWidget(QLabel("命名规则："))
        self.ed_tpl = QLineEdit(self.qs.value("template", DEFAULT_TEMPLATE))
        self.ed_tpl.setToolTip(TEMPLATE_HELP)
        self.ed_tpl.editingFinished.connect(self.apply_template)
        h.addWidget(self.ed_tpl, 1)
        self.lbl_tpl = QLabel(TEMPLATE_HELP)
        self.lbl_tpl.setStyleSheet("color:#666;")
        h.addWidget(self.lbl_tpl)
        v.addLayout(h)
        h = QHBoxLayout()
        self.chk_review = QCheckBox("“需确认”和“放复核区”的照片复制到 归档目录\\人工复核区")
        self.chk_review.setChecked(True)
        h.addWidget(self.chk_review)
        h.addStretch(1)
        self.btn_archive = QPushButton("确认归档")
        self.btn_archive.setMinimumHeight(34)
        self.btn_archive.setStyleSheet("font-weight:bold;")
        self.btn_archive.clicked.connect(self.do_archive)
        self.btn_undo = QPushButton("撤销上一批归档")
        self.btn_undo.clicked.connect(self.do_undo)
        self.btn_open_root = QPushButton("打开归档目录")
        self.btn_open_root.clicked.connect(lambda: self.org and QDesktopServices.openUrl(
            QUrl.fromLocalFile(str(self.org.root))))
        self.btn_ledger = QPushButton("打开影像台账")
        self.btn_ledger.clicked.connect(self.open_ledger)
        for b in (self.btn_archive, self.btn_undo, self.btn_open_root, self.btn_ledger):
            h.addWidget(b)
        v.addLayout(h)
        return g

    # ================================================================ 归档目录
    def choose_archive(self):
        d = QFileDialog.getExistingDirectory(self, "选择归档目录（已建好目录树的文件夹）",
                                             self.qs.value("archive_root", ""))
        if d:
            self.open_archive(Path(d))

    def open_archive(self, path: Path, restore: bool = False):
        carry = []
        if self.org:
            carry = [it for it in self.org.items if it.decision != DONE]
            self.org.close()
        if not restore:
            self._maybe_create_tree(path)
        try:
            self.org = Organizer(path, self.settings, mock=self.mock,
                                 model_key=self.cmb_model.currentData())
        except Exception as e:
            QMessageBox.critical(self, "打不开归档目录", str(e))
            return
        self.org.template = self.ed_tpl.text().strip() or DEFAULT_TEMPLATE
        self.qs.setValue("archive_root", str(path))
        self.lbl_root.setText(str(path))
        self._show_tree_summary()
        n = self.org.load_batch() if restore else 0
        if n:
            self._log(f"已恢复上次未归档完的 {n} 张照片。")
        if carry:
            n = self.org.adopt(carry)
            stale = self.org.counts()["unrecognized"]
            if n:
                self._log(f"已保留列表中的 {n} 张照片" +
                          (f"，其中 {stale} 张因归档目录变化需重新识别（点 ③ 开始识别）" if stale else ""))
        self.refresh_table()
        self._start(lambda progress: self.org.index_archive(progress), on_done=lambda n: (
            self._log(f"归档目录已读取：已有照片 {n} 张（用于识别重复照片）"),
            self._show_tree_summary()))

    def _maybe_create_tree(self, path: Path):
        """选的是空文件夹（没有目录树）时，提供一键创建内置的标准目录树。"""
        try:
            tree = ArchiveTree.scan(path, requirements=[])
        except OSError:
            return
        if tree.has_folders():
            return
        std = ArchiveTree.from_text(standard_tree_text(), requirements=[])
        if not std.has_folders():
            return
        r = QMessageBox.question(
            self, "这个文件夹里没有目录树",
            f"“{path}”里还没有归档用的文件夹。\n\n"
            "要在这里按标准目录树（888工序见证照片：风力发电机组 / 集电线路 / 道路工程 …）"
            "自动建好文件夹吗？\n\n只会新建空文件夹，不会动任何已有文件。\n"
            "选“否”则不建，但这样 AI 无法判断照片该放哪里。")
        if r == QMessageBox.Yes:
            n = std.create_dirs(path)
            self._log(f"已按标准目录树新建 {n} 个文件夹。")

    def _show_tree_summary(self):
        if not self.org:
            return
        parts = []
        unit_word = {"风力发电机组": "个机位", "集电线路": "个塔位/区段", "道路工程": "条道路"}
        total = 0
        for c, n_units, n_photos in self.org.tree.summary():
            parts.append(f"{c} {n_units} {unit_word.get(c, '个位置')}")
            total += n_photos
        procs = len({p for c in self.org.tree.categories for p in self.org.tree.processes(c)})
        if not self.org.tree.has_folders():
            parts = ["⚠ 这个文件夹里没有目录树，请重新选择"]
        self.lbl_tree.setText("　·　".join(parts) + f"　·　已有照片 {total:,} 张"
                              f"　·　工序词表 {procs} 项（含业主要求）")
        self.ed_cat.blockSignals(True)
        self.ed_cat.clear()
        self.ed_cat.addItems([""] + self.org.tree.categories)
        self.ed_cat.blockSignals(False)

    # ================================================================ 添加照片
    def add_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择待整理的照片文件夹（会包含子文件夹）",
                                             self.qs.value("last_src", ""))
        if d:
            self.qs.setValue("last_src", d)
            self._add([Path(d)])

    def add_files(self):
        fs, _ = QFileDialog.getOpenFileNames(
            self, "选择照片或 ZIP 压缩包", self.qs.value("last_src", ""),
            "照片或压缩包 (*.jpg *.jpeg *.png *.heic *.heif *.webp *.bmp *.zip)")
        if fs:
            self.qs.setValue("last_src", str(Path(fs[0]).parent))
            self._add([Path(f) for f in fs])

    def dragEnterEvent(self, e):
        if e.mimeData().hasUrls():
            e.acceptProposedAction()

    def dropEvent(self, e):
        paths = [Path(u.toLocalFile()) for u in e.mimeData().urls() if u.toLocalFile()]
        if paths:
            self._add(paths)

    def _add(self, paths):
        if not self.org:
            QMessageBox.warning(self, "提示", "请先在 ① 选择归档目录。")
            return
        if self.is_busy():
            return

        def done(st):
            msg = f"新增 {st['added']} 张"
            if st["dup_archive"]:
                msg += f"，其中 {st['dup_archive']} 张归档目录里已经有了（自动跳过）"
            if st["dup_batch"]:
                msg += f"，{st['dup_batch']} 张重复"
            if st["unreadable"]:
                msg += f"，{st['unreadable']} 个文件打不开"
            if st["already"]:
                msg += f"，{st['already']} 张之前已添加"
            self._log(msg)
            self.refresh_table()
        self._start(lambda progress: self.org.add_sources(paths, progress), on_done=done)

    def clear_items(self):
        if self.org and self.org.items:
            if QMessageBox.question(self, "清空", "清空待整理列表？（不会删除任何照片，已识别的结果"
                                    "会保留，再次添加时不重复花钱）") == QMessageBox.Yes:
                self.org.clear()
                self.refresh_table()

    # ================================================================ 识别
    def _model_changed(self):
        k = self.cmb_model.currentData()
        self.qs.setValue("model", k)
        if self.org:
            self.org.model_key = k
            self.org.items and self.org._apply_cached_results()
            self.refresh_table()

    def _refresh_est(self):
        if not self.org or not self.org.pending_items():
            self.lbl_est.setText("")
            return
        e = self.org.estimate()
        self.lbl_est.setText(f"待识别 {e['photos']} 张，预计花费约 {e['cost']:.2f} 元"
                             f"（本月已花 {e['month_spent']:.2f}/{e['month_limit']:.0f} 元）")

    def api_key(self):
        return get_api_key(self.settings.api.get("api_key_env", "DASHSCOPE_API_KEY"))

    def _refresh_key(self):
        k = self.api_key()
        self.lbl_key.setText("密钥：" + (mask(k) if k else "未设置（工具菜单 → 设置 API 密钥）"))

    def set_key(self):
        k, ok = QInputDialog.getText(self, "设置 API 密钥",
                                     "粘贴阿里云百炼的 API 密钥（sk- 开头）：\n"
                                     "密钥保存在 Windows 凭据管理器，不会写进任何文件。",
                                     QLineEdit.Password)
        if ok and k.strip():
            if save_api_key(k.strip()):
                QMessageBox.information(self, "已保存", "密钥已保存。")
            else:
                os.environ[self.settings.api.get("api_key_env", "DASHSCOPE_API_KEY")] = k.strip()
                QMessageBox.information(self, "已保存", "本机不支持凭据管理器，密钥仅本次打开期间有效。")
            self._refresh_key()

    def start_recognize(self):
        if not self.org:
            QMessageBox.information(self, "提示", "请先在 ① 选择归档目录。")
            return
        if not self.org.pending_items():
            if not self.org.items:
                QMessageBox.information(self, "提示", "列表是空的。请先在 ② 添加照片。")
            else:
                QMessageBox.information(
                    self, "提示",
                    f"列表里的照片都已经识别过了（{self.org.recognized_count()} 张），不用再识别。\n\n"
                    "请在 ④ 检查结果：认错的选中后在右侧修改，然后点 ⑤“确认归档”。\n"
                    "（如果换了归档目录或目录树有变化，软件会自动把需要重新识别的照片标成“待识别”。）")
            return
        if not self.org.tree.has_folders():
            QMessageBox.warning(self, "归档目录是空的",
                                "当前归档目录里没有目录树，AI 无法判断照片该放哪个文件夹，"
                                "所有照片都会放进人工复核区。\n\n请先在 ① 重新选择已建好目录树的文件夹，"
                                "或选择空文件夹后按提示创建标准目录树。")
            return
        if not self.mock and not self.api_key():
            self.set_key()
            if not self.api_key():
                return
        e = self.org.estimate()
        if not self.mock and e["calls"] > 0:
            r = QMessageBox.question(
                self, "开始识别",
                f"将把 {e['calls']} 张照片的压缩副本（不含拍摄位置信息）上传到阿里云百炼识别，"
                f"使用{self.cmb_model.currentText()}，预计花费约 {e['cost']:.2f} 元。\n\n"
                "请确认这些照片允许上传。是否开始？")
            if r != QMessageBox.Yes:
                return
        self._stop.clear()
        self.progress.setRange(0, 0)
        self._start(lambda progress: self.org.recognize(progress, self._stop),
                    on_done=lambda r: self.refresh_table())

    # ================================================================ 表格
    def refresh_table(self, *_):
        self.table.setRowCount(0)
        self._rows = []
        if not self.org:
            self._set_enabled()
            return
        want = FILTERS[self.cmb_filter.currentIndex()][1]
        self.table.setUpdatesEnabled(False)
        for i, it in enumerate(self.org.items):
            if want and it.decision != want:
                continue
            r = self.table.rowCount()
            self.table.insertRow(r)
            self._rows.append(i)
            state = ("待识别" if it.status == "new" else "识别失败" if it.status == "failed"
                     else DECISION_TEXT.get(it.decision, it.decision))
            vals = [state, it.name, it.category or "",
                    it.location or "", it.sub_part or "", it.process or "", it.date or "",
                    it.archived_to and Path(it.archived_to).name or it.new_name or "",
                    it.archived_to and str(Path(it.archived_to).parent) or it.target_dir or "",
                    "；".join(it.notes)]
            color = QBrush(QColor("#eeeeee" if it.status == "new"
                                  else COLORS.get(it.decision, "#ffffff")))
            for c, v in enumerate(vals):
                cell = QTableWidgetItem(v)
                if c == 0:
                    cell.setBackground(color)
                self.table.setItem(r, c, cell)
        self.table.setUpdatesEnabled(True)
        if self.table.rowCount() and not getattr(self, "_sized", False):
            self.table.resizeColumnsToContents()
            for c in (7, 8):
                self.table.setColumnWidth(c, min(self.table.columnWidth(c), 260))
            self._sized = True
        c = self.org.counts()
        self.lbl_counts.setText(
            f"共 {c['total']} 张：可归档 {c[READY]}，需确认 {c[CONFIRM]}，放复核区 {c[REVIEW]}，"
            f"跳过 {c[SKIP]}，已归档 {c[DONE]}" +
            (f"；待识别 {c['unrecognized']}（点 ③ 开始识别）" if c["unrecognized"] else ""))
        self.lbl_items.setText(f"列表中 {c['total']} 张")
        self._refresh_est()
        self._set_enabled()

    def selected(self) -> list[int]:
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [self._rows[r] for r in rows if r < len(self._rows)]

    def show_detail(self):
        sel = self.selected()
        if not sel or not self.org:
            return
        it = self.org.items[sel[0]]
        pm = load_preview(it.src)
        if pm:
            self.lbl_img.setPixmap(pm.scaled(self.lbl_img.size(), Qt.KeepAspectRatio,
                                             Qt.SmoothTransformation))
        else:
            self.lbl_img.setText("无法预览")
        ai = it.ai or {}
        req = (self.org.tree.requirement_for(it.category, it.sub_part, it.process)
               if it.category and it.process else None)
        info = [f"<b>{it.name}</b>　{'（共选中 %d 张）' % len(sel) if len(sel) > 1 else ''}",
                f"来源：{it.src}"]
        if ai:
            info += [f"水印：{ai.get('watermark_text') or '无'}",
                     f"画面：{ai.get('scene') or ''}　{('[' + ai['shot'] + ']') if ai.get('shot') else ''}",
                     f"依据：{ai.get('reason') or ''}"]
        if req:
            info.append(f"<span style='color:#0a5'>业主要求：{req}</span>")
        if it.notes:
            info.append(f"<span style='color:#b00'>{'；'.join(it.notes)}</span>")
        if it.target_dir and it.decision != DONE:
            info.append(f"将归档到：{it.target_dir}\\{it.new_name or ''}")
        if it.archived_to:
            info.append(f"已归档到：{it.archived_to}")
        self.lbl_info.setText("<br>".join(info))
        self._loading_detail = True
        self.ed_cat.setCurrentText(it.category or "")
        self._cat_changed()
        self.ed_loc.setCurrentText(it.location or "")
        self.ed_sub.setCurrentText(it.sub_part or "")
        self._fill_processes()
        self.ed_proc.setCurrentText(it.process or "")
        self.ed_date.setText(it.date or "")
        self._loading_detail = False

    def _cat_changed(self, *_):
        if not self.org:
            return
        cat = self.ed_cat.currentText().strip()
        loc, sub = self.ed_loc.currentText(), self.ed_sub.currentText()
        for cb, vals in ((self.ed_loc, self.org.tree.fixed_locations(cat) if cat else []),
                         (self.ed_sub, self.org.tree.sub_parts(cat) if cat else [])):
            cb.blockSignals(True)
            cb.clear()
            cb.addItems([""] + vals)
            cb.blockSignals(False)
        self.ed_loc.setCurrentText(loc)
        self.ed_sub.setCurrentText(sub)
        self._fill_processes()

    def _fill_processes(self, *_):
        if not self.org:
            return
        cat = self.ed_cat.currentText().strip()
        sub = self.ed_sub.currentText().strip() or None
        loc = self.ed_loc.currentText().strip() or None
        cur = self.ed_proc.currentText()
        procs = []
        if cat:
            procs = self.org.tree.processes(cat, sub)
            if loc:
                procs += [p for p in self.org.tree.processes(cat, sub, loc) if p not in procs]
        self.ed_proc.blockSignals(True)
        self.ed_proc.clear()
        self.ed_proc.addItems([""] + procs)
        self.ed_proc.blockSignals(False)
        self.ed_proc.setCurrentText(cur)

    def _with_sel(self, fn):
        sel = self.selected()
        if not sel or not self.org:
            QMessageBox.information(self, "提示", "请先在左侧列表中选择照片。")
            return
        fn(sel)
        self.refresh_table()

    def apply_edit(self):
        sel = self.selected()
        if not sel:
            QMessageBox.information(self, "提示", "请先在左侧列表中选择照片。")
            return
        fields = {"category": self.ed_cat.currentText().strip(),
                  "location": self.ed_loc.currentText().strip(),
                  "sub_part": self.ed_sub.currentText().strip(),
                  "process": self.ed_proc.currentText().strip()}
        d = self.ed_date.text().strip()
        if d and not re.match(r"^\d{4}-\d{2}-\d{2}$", d):
            QMessageBox.warning(self, "日期格式", "日期请写成 2026-12-03 这样的格式，或留空。")
            return
        fields["date"] = d
        if len(sel) > 1:
            if QMessageBox.question(self, "批量修改",
                                    f"把选中的 {len(sel)} 张都改成：\n"
                                    f"{fields['category']} / {fields['location']} / "
                                    f"{fields['sub_part'] or '-'} / {fields['process']}\n"
                                    f"日期：{d or '保持各自原日期'}") != QMessageBox.Yes:
                return
            if not d:
                fields.pop("date")
        self.org.set_fields(sel, **fields)
        self.refresh_table()

    def confirm_selected(self):
        self._with_sel(self.org.confirm)

    def apply_template(self):
        if self.org:
            self.org.set_template(self.ed_tpl.text())
            self.qs.setValue("template", self.org.template)
            self.refresh_table()

    # ================================================================ 归档
    def do_archive(self):
        if not self.org:
            return
        self.apply_template()
        self.org.review_unresolved = self.chk_review.isChecked()
        c = self.org.counts()
        n_rev = (c[CONFIRM] + c[REVIEW]) if self.org.review_unresolved else 0
        if c[READY] + n_rev == 0:
            QMessageBox.information(self, "提示", "没有可以归档的照片。")
            return
        new_dirs = sorted({d for it in self.org.items if it.decision == READY
                           for d in it.new_dirs})
        msg = f"将复制 {c[READY]} 张照片到归档目录（改名，原照片不动）。"
        if n_rev:
            msg += f"\n另有 {n_rev} 张需确认或无法识别的照片复制到“人工复核区”。"
        if new_dirs:
            msg += f"\n\n会新建 {len(new_dirs)} 个文件夹，例如：\n  " + "\n  ".join(new_dirs[:5])
        if c[CONFIRM] and not self.org.review_unresolved:
            msg += f"\n\n{c[CONFIRM]} 张“需确认”的照片这次不归档，留在列表中。"
        if QMessageBox.question(self, "确认归档", msg + "\n\n是否开始？") != QMessageBox.Yes:
            return

        def done(r):
            self.refresh_table()
            text = f"归档完成：{r['archived']} 张已归档，{r['review']} 张放入人工复核区。"
            if r.get("ledger"):
                text += f"\n影像台账：{r['ledger']}"
            if r["errors"]:
                text += f"\n\n{len(r['errors'])} 张失败：\n" + "\n".join(r["errors"][:5])
            self._log(text.split("\n")[0])
            QMessageBox.information(self, "归档完成", text)
            self._show_tree_summary()
        self._start(lambda progress: self.org.archive(progress), on_done=done)

    def do_undo(self):
        if not self.org:
            return
        b = self.org.last_batch()
        if not b:
            QMessageBox.information(self, "撤销", "没有可以撤销的归档。")
            return
        if QMessageBox.question(
                self, "撤销上一批归档",
                f"撤销 {b['ts'].replace('T', ' ')} 归档的 {b['files']} 张照片？\n"
                "只删除本软件复制进去且内容未改动过的文件，以及本批新建的空文件夹；"
                "原始照片不受影响。") != QMessageBox.Yes:
            return
        self._start(lambda progress: self.org.undo_last(), on_done=lambda r: (
            self.refresh_table(), self._show_tree_summary(),
            QMessageBox.information(self, "已撤销", f"已删除 {r['removed']} 个文件"
                                    + (f"，{r['kept']} 个文件已被改动或移走，未删除" if r["kept"] else "")
                                    + "。相关照片已回到列表中。")))

    def open_ledger(self):
        if not self.org:
            return
        p = self.org.root / "_整理记录" / "影像台账.xlsx"
        if not p.exists():
            try:
                p = self.org.export_ledger()
            except Exception as e:
                QMessageBox.warning(self, "台账", str(e))
                return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(p)))

    # ================================================================ 其他
    def show_spend(self):
        from .store import Store
        st = self.org.store if self.org else Store(self.settings.work_dir / "v01.db")
        QMessageBox.information(self, "本月 API 花费",
                                f"本月已花 {st.month_spent():.2f} 元（按参考价计算），"
                                f"上限 {self.settings.budget['monthly_limit_yuan']} 元。\n"
                                "实际以阿里云账单为准。")

    def open_v01(self):
        from .gui_v01 import MainWindow as V01Window
        self._v01 = V01Window(mock=self.mock)
        self._v01.show()

    def _log(self, msg: str):
        self.lbl_status.setText(msg)

    def _set_enabled(self, busy: bool = False):
        has = self.org is not None
        items = has and bool(self.org.items)
        for b in (self.btn_add_dir, self.btn_add_files):
            b.setEnabled(has and not busy)
        self.btn_root.setEnabled(not busy)
        self.btn_clear.setEnabled(items and not busy)
        self.btn_start.setEnabled(items and not busy)
        self.btn_stop.setEnabled(busy)
        for b in (self.btn_apply, self.btn_confirm, self.btn_skip, self.btn_unskip,
                  self.btn_archive):
            b.setEnabled(items and not busy)
        for b in (self.btn_undo, self.btn_open_root, self.btn_ledger):
            b.setEnabled(has and not busy)

    # ---- 后台任务（回调用本窗口的方法，保证在界面线程执行）----
    def _start(self, fn, on_done=None):
        self._on_done = on_done
        self._thread = QThread(self)
        self._worker = Worker(fn)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._worker_done)
        self._worker.failed.connect(self._worker_failed)
        self._set_enabled(True)
        self._thread.start()

    def _on_progress(self, msg: str):
        self._log(msg)
        m = re.search(r"进度 (\d+)/(\d+)", msg)
        if m:
            self.progress.setRange(0, int(m.group(2)))
            self.progress.setValue(int(m.group(1)))

    def _finish(self):
        self._thread.quit()
        self._thread.wait()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self._set_enabled(False)

    def _worker_done(self, r):
        self._finish()
        if self._on_done:
            self._on_done(r)

    def _worker_failed(self, msg):
        self._finish()
        self._log("出错：" + msg.split("\n")[0])
        QMessageBox.critical(self, "出错了", msg.split("\n")[0] +
                             "\n\n详细信息已记录在日志中（工具 → 打开软件数据文件夹 → logs）。")
        self.refresh_table()

    def is_busy(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    def closeEvent(self, ev):
        if self.is_busy():
            self._stop.set()
            self._thread.quit()
            self._thread.wait(15000)
        if self.org:
            self.org.save_batch()
            self.org.close()
        super().closeEvent(ev)


def main(argv=None):
    argv = sys.argv if argv is None else argv
    mock = "--mock" in argv or os.environ.get("PHOTO_SORTER_MOCK") == "1"
    app = QApplication(argv)
    app.setApplicationName("施工影像整理归档")
    from .v01_flow import setup_logging
    setup_logging(load_settings().work_dir)
    w = MainWindow(mock=mock)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
