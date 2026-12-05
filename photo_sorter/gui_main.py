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
from PySide6.QtCore import QEvent, QItemSelectionModel, QSettings, Qt, QThread, QTimer, QUrl, Signal
from PySide6.QtGui import (QAction, QBrush, QColor, QCursor, QDesktopServices, QFont, QImage,
                           QPainter, QPixmap)
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QCheckBox, QComboBox, QDialog,
                               QFileDialog, QFormLayout, QFrame, QGroupBox, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QMainWindow,
                               QMessageBox, QProgressBar, QPushButton, QScrollArea,
                               QSizePolicy, QSplitter, QStyle, QStyledItemDelegate,
                               QStyleOptionViewItem, QTableWidget, QTableWidgetItem,
                               QVBoxLayout, QWidget)

from . import __version__
from .config import load_settings, save_model_settings, user_settings_path
from .gui_v01 import Worker
from .tree import ArchiveTree, standard_tree_text
from .organizer import (CONFIRM, DECISION_TEXT, DEFAULT_TEMPLATE, DONE, FINISHED, READY,
                        REVIEW, SENT, SKIP, TEMPLATE_HELP, Organizer)
from .secret_store import get_api_key, mask, save_api_key
from . import theme

COLORS = {READY: "#d4edda", CONFIRM: "#fff3cd", REVIEW: "#f8d7da", SKIP: "#e2e3e5",
          DONE: "#cce5ff", SENT: "#e6d8f5", "new": "#eeeeee"}
# 档位顺序与默认档：实测 qwen3.7-flash（低价档）准确率与两段式相当、成本最低，作为推荐默认
MODELS = [("flash", "低价模型（推荐）"), ("plus", "标准模型"), ("max", "高级模型")]
COLS = ["状态", "原文件名", "大类", "位置", "子部位", "工序", "拍摄日期", "新文件名", "目标文件夹",
        "说明"]
NOTE_COL = len(COLS) - 1
# 各列（最小宽度, 最大宽度）：按内容自动调整但不超过上限，长说明不挤占关键列
COL_W = {0: (118, 140), 1: (120, 220), 2: (84, 110), 3: (64, 120), 4: (52, 70), 5: (100, 190),
         6: (88, 96), 7: (150, 250), 8: (150, 240)}
NOTE_W = 180
FILTERS = [("全部", None), ("待识别", "new"), ("可归档", READY), ("需确认", CONFIRM),
           ("放复核区", REVIEW), ("跳过（重复/损坏）", SKIP), ("已正式归档", DONE),
           ("已送人工复核", SENT)]
SKIP_TEXT = {"unreadable": "损坏·跳过", "dup_batch": "批内重复·跳过", "dup_archive": "库存重复·跳过"}


def state_text(it) -> str:
    if it.status == "new":
        return "待识别"
    if it.status in SKIP_TEXT and it.decision == SKIP:
        return SKIP_TEXT[it.status]
    if it.status == "failed" and it.decision == REVIEW:
        return "识别失败"
    return DECISION_TEXT.get(it.decision, it.decision)


def filter_match(it, want) -> bool:
    if want is None:
        return True
    if want == "new":
        return it.status == "new"
    return it.status != "new" and it.decision == want


STATE_ROLE = Qt.UserRole + 1


class StatePillDelegate(QStyledItemDelegate):
    """状态列画成圆角色块（浅色底 + 深色字），不受主题隔行底色影响，深浅主题都看得清。"""

    def paint(self, painter, option, index):
        key = index.data(STATE_ROLE)
        if key is None:
            return super().paint(painter, option, index)
        opt = QStyleOptionViewItem(option)
        self.initStyleOption(opt, index)
        text = opt.text
        opt.text = ""
        opt.backgroundBrush = QBrush()     # 整格不铺底色，只画色块
        style = opt.widget.style() if opt.widget else QApplication.style()
        style.drawControl(QStyle.CE_ItemViewItem, opt, painter, opt.widget)  # 选中/隔行底色
        painter.save()
        painter.setRenderHint(QPainter.Antialiasing)
        r = option.rect.adjusted(4, 4, -4, -4)
        painter.setPen(Qt.NoPen)
        painter.setBrush(QColor(COLORS.get(key, "#eeeeee")))
        painter.drawRoundedRect(r, 6, 6)
        painter.setPen(QColor("#1a1a1a"))
        painter.drawText(r.adjusted(6, 0, -4, 0), Qt.AlignVCenter | Qt.AlignLeft,
                         painter.fontMetrics().elidedText(text, Qt.ElideRight, r.width() - 10))
        painter.restore()


class ClickableLabel(QLabel):
    clicked = Signal()

    def mouseReleaseEvent(self, e):
        if e.button() == Qt.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(e)


class ImageViewer(QDialog):
    """大图查看：适应窗口 / 原始大小，滚轮缩放，按住左键拖动。用于看清水印。"""

    def __init__(self, path: str, title: str, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.pm = load_preview(path, max_side=8000)
        self.scale = 1.0
        self.fit = True
        self._drag = None
        v = QVBoxLayout(self)
        h = QHBoxLayout()
        for text, fn in (("适应窗口", self.do_fit), ("原始大小", lambda: self.zoom_to(1.0)),
                         ("放大", lambda: self.zoom_to(self.scale * 1.25)),
                         ("缩小", lambda: self.zoom_to(self.scale / 1.25))):
            b = QPushButton(text)
            b.clicked.connect(fn)
            h.addWidget(b)
        self.lbl_zoom = QLabel("")
        h.addWidget(self.lbl_zoom)
        h.addStretch(1)
        h.addWidget(QLabel("滚轮缩放，按住左键拖动，Esc 关闭"))
        v.addLayout(h)
        self.area = QScrollArea()
        self.area.setAlignment(Qt.AlignCenter)
        self.area.setStyleSheet("background:#222;")
        self.img = QLabel("无法预览" if self.pm is None else "")
        self.img.setAlignment(Qt.AlignCenter)
        self.area.setWidget(self.img)
        self.area.viewport().installEventFilter(self)
        v.addWidget(self.area, 1)
        scr = (parent.screen() if parent else QApplication.primaryScreen()).availableGeometry()
        self.resize(int(scr.width() * 0.85), int(scr.height() * 0.85))

    def showEvent(self, e):
        super().showEvent(e)
        QTimer.singleShot(0, self.do_fit)

    def resizeEvent(self, e):
        super().resizeEvent(e)
        if self.fit:
            self.do_fit()

    def do_fit(self):
        if not self.pm:
            return
        vp = self.area.viewport().size()
        s = min(vp.width() / self.pm.width(), vp.height() / self.pm.height())
        self._apply(s)
        self.fit = True

    def zoom_to(self, s: float):
        if self.pm:
            self.fit = False
            self._apply(max(0.05, min(s, 8.0)))

    def _apply(self, s: float):
        self.scale = s
        sz = self.pm.size() * s
        self.img.setPixmap(self.pm.scaled(sz, Qt.KeepAspectRatio, Qt.SmoothTransformation))
        self.img.resize(sz)
        self.lbl_zoom.setText(f"{s * 100:.0f}%（原图 {self.pm.width()}×{self.pm.height()}）")

    def eventFilter(self, obj, e):
        t = e.type()
        if t == QEvent.Wheel and self.pm:
            self.zoom_to(self.scale * (1.25 if e.angleDelta().y() > 0 else 0.8))
            return True
        if t == QEvent.MouseButtonPress and e.button() == Qt.LeftButton:
            self._drag = e.position().toPoint()
            self.area.viewport().setCursor(QCursor(Qt.ClosedHandCursor))
            return True
        if t == QEvent.MouseMove and self._drag is not None:
            p = e.position().toPoint()
            d = p - self._drag
            self._drag = p
            self.area.horizontalScrollBar().setValue(self.area.horizontalScrollBar().value() - d.x())
            self.area.verticalScrollBar().setValue(self.area.verticalScrollBar().value() - d.y())
            return True
        if t == QEvent.MouseButtonRelease:
            self._drag = None
            self.area.viewport().unsetCursor()
        return super().eventFilter(obj, e)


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


class ApiDialog(QDialog):
    """接口与模型设置：选服务商（或自定义 OpenAI 兼容接口）、填密钥、设三档模型，每档可单独测试。"""
    _done = Signal(str, object)          # 后台测试线程 → 界面（档位, 结果）

    def __init__(self, settings, parent=None, mock: bool = False):
        super().__init__(parent)
        from PySide6.QtWidgets import QDoubleSpinBox, QGridLayout
        from .apitest import CUSTOM, PRESETS, preset_for
        from .secret_store import account_for
        self.settings, self.mock = settings, mock
        self._presets = PRESETS
        self.setWindowTitle("接口与模型设置")
        self.resize(980, 700)
        v = QVBoxLayout(self)

        box = QGroupBox("接口")
        box.setObjectName("card")
        f = QFormLayout(box)
        self.cmb_preset = QComboBox()
        for name, _, _ in PRESETS:
            self.cmb_preset.addItem(name)
        self.cmb_preset.addItem(CUSTOM)
        self.ed_url = QLineEdit(settings.api.get("base_url", ""))
        self.ed_url.setPlaceholderText("例如 https://dashscope.aliyuncs.com/compatible-mode/v1")
        self.cmb_preset.setCurrentText(preset_for(self.ed_url.text()))
        self.cmb_preset.currentTextChanged.connect(self._preset_changed)
        self.ed_url.textChanged.connect(self._url_changed)
        self.chk_json = QCheckBox("使用 JSON 模式（服务商支持时更稳定；测试报“请求被拒绝”时可取消勾选）")
        self.chk_json.setChecked(bool(settings.api.get("use_json_mode", True)))
        self.ed_key = QLineEdit()
        self.ed_key.setEchoMode(QLineEdit.Password)
        self.lbl_keyhint = QLabel("")
        self.lbl_keyhint.setObjectName("sub")
        f.addRow("服务商", self.cmb_preset)
        f.addRow("接口地址", self.ed_url)
        f.addRow("", self.chk_json)
        f.addRow("API 密钥", self.ed_key)
        f.addRow("", self.lbl_keyhint)
        v.addWidget(box)

        box = QGroupBox("三档模型（识别时在主界面选择用哪一档）")
        box.setObjectName("card")
        grid = QGridLayout(box)
        for c, t in enumerate(("档位", "模型名称", "输入价格", "输出价格", "深度思考", "")):
            grid.addWidget(QLabel(f"<b>{t}</b>"), 0, c)
        self.rows = {}
        for r, (k, label) in enumerate(MODELS, start=1):
            m = settings.models.get(k)
            name = QComboBox()
            name.setEditable(True)
            name.setCurrentText(m.name if m else "")
            name.setMinimumWidth(260)
            pin, pout = QDoubleSpinBox(), QDoubleSpinBox()
            for sb, val in ((pin, m.price_input if m else 0), (pout, m.price_output if m else 0)):
                sb.setDecimals(3)
                sb.setRange(0, 1000)
                sb.setValue(val)
            think = QComboBox()
            for t, val in (("模型默认", None), ("关闭（更快更省）", False), ("开启", True)):
                think.addItem(t, val)
            think.setCurrentIndex({None: 0, False: 1, True: 2}[m.thinking if m else None])
            think.setToolTip("“关闭”会在请求里发送 enable_thinking=false（百炼的千问、DeepSeek 等支持）。\n"
                             "回复为空、太慢或太贵时可关闭；不支持的服务商测试时会报错。")
            btn = QPushButton("测试")
            btn.setToolTip("用一张程序生成的测试图调用一次该模型（不上传真实照片，费用极少）")
            btn.clicked.connect(lambda _=False, k=k: self.run_test(k))
            grid.addWidget(QLabel(label), r, 0)
            grid.addWidget(name, r, 1)
            grid.addWidget(pin, r, 2)
            grid.addWidget(pout, r, 3)
            grid.addWidget(think, r, 4)
            grid.addWidget(btn, r, 5)
            self.rows[k] = (name, pin, pout, btn, think)
        h = QHBoxLayout()
        self.btn_list = QPushButton("从服务商获取模型列表")
        self.btn_list.clicked.connect(self.fetch_models)
        self.btn_test_all = QPushButton("全部测试")
        self.btn_test_all.clicked.connect(lambda: [self.run_test(k) for k in self.rows])
        h.addWidget(self.btn_list)
        h.addWidget(self.btn_test_all)
        h.addStretch(1)
        grid.addLayout(h, len(MODELS) + 1, 0, 1, 6)
        tip = QLabel("模型名称要和服务商控制台里的“模型代码”完全一致，并且要选支持图片输入的视觉模型。"
                     "价格单位：元/百万 Token，只用于估算花费和预算控制，请按服务商官方价格页填写。")
        tip.setWordWrap(True)
        tip.setObjectName("sub")
        grid.addWidget(tip, len(MODELS) + 2, 0, 1, 6)
        v.addWidget(box)

        self.lbl_result = QLabel("点“测试”检查：接口能否连通、密钥是否有效、模型是否存在、能否看懂图片。")
        self.lbl_result.setWordWrap(True)
        self.lbl_result.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_result.setAlignment(Qt.AlignTop)
        sc = QScrollArea()
        sc.setWidgetResizable(True)
        sc.setWidget(self.lbl_result)
        v.addWidget(sc, 1)
        self._results: dict[str, str] = {}
        self._busy: set[str] = set()
        self._done.connect(self._show_result)

        h = QHBoxLayout()
        h.addWidget(QLabel(f"保存位置：{user_settings_path()}（密钥只保存在 Windows 凭据管理器）"))
        h.addStretch(1)
        ok, cancel = QPushButton("保存"), QPushButton("取消")
        ok.setObjectName("primary")
        ok.clicked.connect(self._ok)
        cancel.clicked.connect(self.reject)
        h.addWidget(ok)
        h.addWidget(cancel)
        v.addLayout(h)
        self._account_for = account_for
        self._url_changed()

    # ---------------- 接口
    def _preset_changed(self, name):
        for n, url, js in self._presets:
            if n == name:
                self.ed_url.setText(url)
                self.chk_json.setChecked(js)
                return

    def _url_changed(self, *_):
        from .apitest import preset_for
        p = preset_for(self.ed_url.text())
        if self.cmb_preset.currentText() != p:
            self.cmb_preset.blockSignals(True)
            self.cmb_preset.setCurrentText(p)
            self.cmb_preset.blockSignals(False)
        if self.mock:
            self.lbl_keyhint.setText("模拟模式：不读取、不保存密钥，测试结果为模拟。")
            return
        k = self._stored_key()
        self.lbl_keyhint.setText(f"这个接口已保存密钥 {mask(k)}，留空表示继续使用；填写则替换。" if k
                                 else "这个接口还没有保存密钥，请粘贴（每个接口地址单独保存）。")

    def _stored_key(self):
        if self.mock:
            return None
        env = ("DASHSCOPE_API_KEY" if "dashscope" in self.ed_url.text() else "PHOTO_SORTER_API_KEY")
        return get_api_key(env, self._account_for(self.ed_url.text().strip()))

    def _key(self):
        return self.ed_key.text().strip() or self._stored_key()

    # ---------------- 模型列表
    def fetch_models(self):
        from .apitest import list_models
        if self.mock:
            names = ["mock-vl-flash", "mock-vl-plus", "mock-vl-max"]
        else:
            key = self._key()
            if not key:
                QMessageBox.information(self, "缺少密钥", "请先填写 API 密钥。")
                return
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                names = list_models(self.ed_url.text().strip(), key)
            except Exception as e:  # noqa: BLE001
                QApplication.restoreOverrideCursor()
                QMessageBox.information(self, "获取失败",
                                        "这个服务商不提供模型列表，或密钥/地址不对。\n"
                                        "可以直接手动填写模型名称。\n\n" + str(e)[:300])
                return
            QApplication.restoreOverrideCursor()
        for name, *_ in self.rows.values():
            cur = name.currentText()
            name.clear()
            name.addItems(names)
            name.setCurrentText(cur)
        self.lbl_result.setText(f"已获取 {len(names)} 个模型，可在下拉框中选择"
                                "（列表包含文字模型，请选名称带 vl / vision 等的视觉模型）。")

    # ---------------- 测试
    def run_test(self, k):
        from .apitest import TestResult, test_model
        from .store import Store
        if k in self._busy:
            return
        name, pin, pout, btn, think = self.rows[k]
        thinking = think.currentData()
        model = name.currentText().strip()
        url, js = self.ed_url.text().strip(), self.chk_json.isChecked()
        if self.mock:
            self._done.emit(k, TestResult(True, "测试通过（模拟模式，未真正调用接口）",
                                          f"模型 {model}", 0.1, 300, 20))
            return
        key = self._key()
        store = Store(self.settings.work_dir / "v01.db")
        try:
            spent, limit = store.month_spent(), float(self.settings.budget["monthly_limit_yuan"])
        finally:
            store.close()
        if spent >= limit:
            self._done.emit(k, TestResult(False, "本月预算已用完，未发起测试",
                                          f"本月已花 {spent:.2f} 元，上限 {limit:.0f} 元。"))
            return
        self._busy.add(k)
        btn.setEnabled(False)
        btn.setText("测试中…")
        prices = (pin.value(), pout.value())

        def work():
            res = test_model(url, key, model, js, timeout_s=120, thinking=thinking)
            if res.input_tokens or res.output_tokens:
                cost = (res.input_tokens * prices[0] + res.output_tokens * prices[1]) / 1e6
                st = Store(self.settings.work_dir / "v01.db")
                try:
                    st.log_call("api-test", model, "", res.input_tokens, res.output_tokens,
                                cost, res.ok)
                finally:
                    st.close()
            self._done.emit(k, res)
        threading.Thread(target=work, daemon=True).start()

    def _show_result(self, k, res):
        name, pin, pout, btn, _think = self.rows[k]
        self._busy.discard(k)
        btn.setEnabled(True)
        btn.setText("测试")
        color = "#1a7f37" if res.ok else "#cf222e"
        extra = ""
        if res.input_tokens or res.output_tokens:
            cost = (res.input_tokens * pin.value() + res.output_tokens * pout.value()) / 1e6
            extra = (f"<br>耗时 {res.latency_s:.1f} 秒，Token {res.input_tokens}+{res.output_tokens}，"
                     f"约 {cost:.5f} 元")
        self._results[k] = (f"<p><b>{_esc(dict(MODELS)[k])} · {_esc(name.currentText())}</b>："
                            f"<span style='color:{color};font-weight:bold'>{'✔' if res.ok else '✘'} "
                            f"{_esc(res.title)}</span>{extra}<br>"
                            f"{_esc(res.detail).replace(chr(10), '<br>')}</p>")
        self.lbl_result.setText("".join(self._results[x] for x in self.rows if x in self._results))

    # ---------------- 保存
    def _ok(self):
        url = self.ed_url.text().strip()
        if not re.match(r"^https?://", url):
            QMessageBox.warning(self, "接口地址不对", "接口地址要以 https:// 开头。")
            return
        for k, (name, *_rest) in self.rows.items():
            if not re.fullmatch(r"[A-Za-z0-9._:/\-]+", name.currentText().strip()):
                QMessageBox.warning(self, "模型名称不对",
                                    f"“{dict(MODELS)[k]}”的模型名称只能包含英文字母、数字和 . _ - / :，"
                                    "请从服务商控制台复制模型代码。")
                return
        if not self.mock and self.ed_key.text().strip():
            key = self.ed_key.text().strip()
            if not save_api_key(key, self._account_for(url)):
                os.environ[self.api_values()["api_key_env"]] = key
                QMessageBox.information(self, "密钥", "本机不能使用凭据管理器，密钥仅本次打开期间有效。")
        self.accept()

    def api_values(self) -> dict:
        url = self.ed_url.text().strip().rstrip("/")
        return {"base_url": url, "use_json_mode": self.chk_json.isChecked(),
                "provider": self.cmb_preset.currentText(),
                "api_key_env": "DASHSCOPE_API_KEY" if "dashscope" in url else "PHOTO_SORTER_API_KEY"}

    def values(self) -> dict:
        return {k: {"name": n.currentText().strip(), "price_input": a.value(),
                    "price_output": b.value(), "thinking": t.currentData()}
                for k, (n, a, b, _btn, t) in self.rows.items()}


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
            w = QLabel("模拟模式：不调用 API，本次费用 ¥0（识别结果是随机的，仅用于熟悉操作）。"
                       "注意：“确认归档”会真的把照片复制写入所选归档目录，请用测试目录练习。")
            w.setObjectName("mockBanner")
            w.setWordWrap(True)
            # 明确指定文字颜色：深色主题下默认白字在浅黄底上看不清
            w.setStyleSheet("QLabel#mockBanner{background:#fff3cd;color:#3d2e00;"
                            "border:1px solid #d9b44a;padding:6px;border-radius:4px;"
                            "font-weight:bold;}")
            self.banner = w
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
        a = QAction("接口与模型设置（可测试）…", self)
        a.triggered.connect(self.edit_models)
        m.addAction(a)
        sub = m.addMenu("外观")
        cur = self.qs.value("theme", "auto")
        for k, label in theme.MODES:
            a = QAction(label, self, checkable=True)
            a.setChecked(k == cur)
            a.triggered.connect(lambda _=False, k=k: self._set_theme(k))
            sub.addAction(a)
        from PySide6.QtGui import QActionGroup
        grp = QActionGroup(self)
        for a in sub.actions():
            grp.addAction(a)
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
        g.setObjectName("card")
        v = QVBoxLayout(g)
        v.setSpacing(8)
        # ① 归档目录
        h = QHBoxLayout()
        h.addWidget(self._step("①"))
        h.addWidget(self._title("归档目录："))
        self.btn_root = QPushButton("选择…")
        self.btn_root.clicked.connect(self.choose_archive)
        self.lbl_root = QLabel("请选择已经建好目录树的归档文件夹（例如“888工序见证照片”）")
        h.addWidget(self.btn_root)
        h.addWidget(self.lbl_root, 1)
        v.addLayout(h)
        self.lbl_tree = QLabel("")
        self.lbl_tree.setObjectName("sub")
        self.lbl_tree.setStyleSheet("margin-left:34px;")
        v.addWidget(self.lbl_tree)
        # ② 待整理照片
        h = QHBoxLayout()
        h.addWidget(self._step("②"))
        h.addWidget(self._title("待整理照片："))
        self.btn_add_dir = QPushButton("添加文件夹…")
        self.btn_add_dir.clicked.connect(self.add_folder)
        self.btn_add_files = QPushButton("添加照片 / 压缩包…")
        self.btn_add_files.clicked.connect(self.add_files)
        self.btn_clear = QPushButton("清空列表")
        self.btn_clear.clicked.connect(self.clear_items)
        self.lbl_items = QLabel("可以直接把文件夹或照片拖到窗口里")
        self.lbl_items.setObjectName("sub")
        for w in (self.btn_add_dir, self.btn_add_files, self.btn_clear):
            h.addWidget(w)
        h.addWidget(self.lbl_items, 1)
        v.addLayout(h)
        # ③ 识别
        h = QHBoxLayout()
        h.addWidget(self._step("③"))
        h.addWidget(self._title("识别模型："))
        self.cmb_model = QComboBox()
        self._fill_models()
        saved = self.qs.value("model", "flash")
        self.cmb_model.setCurrentIndex(max(0, [k for k, _ in MODELS].index(saved)
                                           if saved in dict(MODELS) else 0))
        self.cmb_model.currentIndexChanged.connect(self._model_changed)
        h.addWidget(self.cmb_model)
        self.btn_start = QPushButton("开始识别")
        self.btn_start.setObjectName("primary")
        self.btn_start.setMinimumHeight(32)
        self.btn_start.clicked.connect(self.start_recognize)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.clicked.connect(lambda: (self._stop.set(), self._log("正在停止…")))
        h.addWidget(self.btn_start)
        h.addWidget(self.btn_stop)
        self.lbl_est = QLabel("")
        h.addWidget(self.lbl_est, 1)
        self.lbl_key = QLabel("")
        h.addWidget(self.lbl_key)
        v.addLayout(h)
        h = QHBoxLayout()
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setMaximumHeight(8)
        self.progress.setTextVisible(False)
        self.lbl_status = QLabel("")
        self.lbl_status.setObjectName("sub")
        h.addWidget(self.progress, 1)
        h.addWidget(self.lbl_status, 2)
        v.addLayout(h)
        return g

    @staticmethod
    def _step(t):
        """圆形步骤编号（样式见 theme.py 的 QLabel#step）。"""
        lb = QLabel({"①": "1", "②": "2", "③": "3", "④": "4", "⑤": "5"}.get(t, t))
        lb.setObjectName("step")
        return lb

    @staticmethod
    def _title(t):
        lb = QLabel(t)
        lb.setObjectName("stepTitle")
        return lb

    # ================================================================ 中间：列表 + 详情
    def _build_center(self):
        sp = QSplitter(Qt.Horizontal)
        left = QWidget()
        lv = QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        h = QHBoxLayout()
        h.addWidget(self._step("④"))
        h.addWidget(self._title("检查结果：显示"))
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
        self.table.horizontalHeader().setMinimumSectionSize(40)
        self.table.setTextElideMode(Qt.ElideMiddle)       # 路径/文件名保留首尾
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self.table.setItemDelegateForColumn(0, StatePillDelegate(self.table))
        self.table.setShowGrid(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        self.table.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        for c, (lo, _) in COL_W.items():
            self.table.setColumnWidth(c, lo)
        self.table.setColumnWidth(NOTE_COL, NOTE_W)
        self._size_sig = None
        self.table.itemSelectionChanged.connect(self.show_detail)
        lv.addWidget(self.table)
        tip = QLabel("提示：按住 Ctrl 或 Shift 可多选，在右侧一次修改多张；"
                     "完整说明和拟归档路径显示在右侧。")
        tip.setObjectName("sub")
        lv.addWidget(tip)
        sp.addWidget(left)

        right = QWidget()
        rv = QVBoxLayout(right)
        rv.setContentsMargins(4, 0, 0, 0)
        self.lbl_img = ClickableLabel("选择左侧照片查看")
        self.lbl_img.setAlignment(Qt.AlignCenter)
        self.lbl_img.setMinimumSize(320, 150)
        self.lbl_img.setObjectName("imageBox")
        self.lbl_img.setCursor(QCursor(Qt.PointingHandCursor))
        self.lbl_img.setToolTip("点击查看大图（看清水印）")
        self.lbl_img.clicked.connect(self.open_viewer)
        # 忽略图片自身尺寸，避免放入大图后把下方文字挤压/重叠
        self.lbl_img.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
        rv.addWidget(self.lbl_img, 3)
        h = QHBoxLayout()
        self.btn_view = QPushButton("查看大图")
        self.btn_view.clicked.connect(self.open_viewer)
        t = QLabel("点击图片可放大看水印")
        t.setObjectName("sub")
        h.addWidget(t)
        h.addStretch(1)
        h.addWidget(self.btn_view)
        rv.addLayout(h)
        # 拟归档去向：完整路径 + 新文件名（修改字段时实时预览）
        self.lbl_dest = QLabel("")
        self.lbl_dest.setObjectName("destBox")
        self.lbl_dest.setWordWrap(True)
        self.lbl_dest.setTextInteractionFlags(Qt.TextSelectableByMouse)
        rv.addWidget(self.lbl_dest)
        self.lbl_info = QLabel("")
        self.lbl_info.setWordWrap(True)
        self.lbl_info.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.lbl_info.setAlignment(Qt.AlignTop)
        info_scroll = QScrollArea()
        info_scroll.setMinimumHeight(50)
        info_scroll.setWidgetResizable(True)
        info_scroll.setFrameShape(QFrame.NoFrame)
        info_scroll.setWidget(self.lbl_info)
        rv.addWidget(info_scroll, 2)
        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(200)
        self._preview_timer.timeout.connect(self.update_dest_preview)
        form_box = QGroupBox("修改（作用于选中的照片）")
        form_box.setObjectName("card")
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
        for cb in (self.ed_cat, self.ed_loc, self.ed_sub, self.ed_proc):
            cb.currentTextChanged.connect(self._schedule_preview)
        self.ed_date.textChanged.connect(self._schedule_preview)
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
        sp.setSizes([1000, 460])
        return sp

    # ================================================================ 下方：归档
    def _build_bottom(self):
        g = QGroupBox()
        g.setObjectName("card")
        v = QVBoxLayout(g)
        h = QHBoxLayout()
        h.addWidget(self._step("⑤"))
        h.addWidget(self._title("命名规则："))
        self.ed_tpl = QLineEdit(self.qs.value("template", DEFAULT_TEMPLATE))
        self.ed_tpl.setToolTip(TEMPLATE_HELP)
        self.ed_tpl.editingFinished.connect(self.apply_template)
        h.addWidget(self.ed_tpl, 1)
        self.lbl_tpl = QLabel(TEMPLATE_HELP)
        self.lbl_tpl.setObjectName("sub")
        h.addWidget(self.lbl_tpl)
        v.addLayout(h)
        h = QHBoxLayout()
        self.chk_review = QCheckBox("“需确认”和“放复核区”的照片复制到 归档目录\\人工复核区")
        self.chk_review.setChecked(True)
        self.chk_review.toggled.connect(self._review_toggled)
        h.addWidget(self.chk_review)
        h.addStretch(1)
        self.lbl_archive_hint = QLabel("")
        self.lbl_archive_hint.setObjectName("hintWarn")
        h.addWidget(self.lbl_archive_hint)
        self.btn_archive = QPushButton("确认归档")
        self.btn_archive.setMinimumHeight(34)
        self.btn_archive.setObjectName("primary")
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
            carry = [it for it in self.org.items if it.decision not in FINISHED]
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
        self.org.review_unresolved = self.chk_review.isChecked()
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
                msg += f"，{st['unreadable']} 个文件损坏（已跳过）"
            if st["already"]:
                msg += f"，{st['already']} 张之前已添加"
            self._log(msg)
            self.refresh_table()
            problems = []
            if st.get("bad_zip"):
                problems.append("以下压缩包打不开，未导入：\n  " + "\n  ".join(st["bad_zip"]))
            if st.get("unreadable_names"):
                names = st["unreadable_names"]
                problems.append(f"{len(names)} 个文件损坏或不是有效图片，已跳过，不会归档：\n  "
                                + "\n  ".join(names[:10]) + ("\n  …" if len(names) > 10 else ""))
            if problems:
                QMessageBox.warning(self, "有文件无法读取", msg + "。\n\n" + "\n\n".join(problems)
                                    + "\n\n可在 ④ 选择“跳过（重复/损坏）”查看。")
        self._start(lambda progress: self.org.add_sources(paths, progress), on_done=done)

    def clear_items(self):
        if self.org and self.org.items:
            if QMessageBox.question(self, "清空", "清空待整理列表？（不会删除任何照片，已识别的结果"
                                    "会保留，再次添加时不重复花钱）") == QMessageBox.Yes:
                self.org.clear()
                self.refresh_table()

    # ================================================================ 识别
    def _fill_models(self):
        """档位下拉框：显示档位名 + 实际模型名称，便于核对。"""
        cur = self.cmb_model.currentData()
        self.cmb_model.blockSignals(True)
        self.cmb_model.clear()
        for k, label in MODELS:
            m = self.settings.models.get(k)
            extra = {False: "（关闭思考）", True: "（开启思考）"}.get(m.thinking, "") if m else ""
            self.cmb_model.addItem(f"{label} · {m.name}{extra}" if m else label, k)
        if cur is not None:
            self.cmb_model.setCurrentIndex(max(0, self.cmb_model.findData(cur)))
        self.cmb_model.blockSignals(False)

    def edit_models(self):
        dlg = ApiDialog(self.settings, self, mock=self.mock)
        if dlg.exec() != QDialog.Accepted:
            return
        try:
            path = save_model_settings(dlg.values(), dlg.api_values())
        except Exception as e:  # noqa: BLE001
            QMessageBox.critical(self, "保存失败", f"保存模型设置失败：{e}")
            return
        self.settings = load_settings()
        if self.org:
            self.org.settings = self.settings
        self._fill_models()
        self._model_changed()
        self._refresh_key()
        self._log(f"接口与模型设置已保存到 {path}")

    def _set_theme(self, mode: str):
        self.qs.setValue("theme", mode)
        theme.apply_theme(QApplication.instance(), mode)
        self.refresh_table()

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
        if self.mock:
            return None
        return get_api_key(self.settings.key_env, self.settings.key_account())

    def _refresh_key(self):
        if self.mock:                     # 模拟模式不读凭据管理器（受限会话中读取会被拒绝）
            self.lbl_key.setText("模拟模式：不需要 API 密钥")
            return
        k = self.api_key()
        prov = self.settings.api.get("provider") or ""
        self.lbl_key.setText((f"{prov} · " if prov else "") + "密钥：" +
                             (mask(k) if k else "未设置（工具 → 接口与模型设置）"))

    def set_key(self):
        if self.mock:
            QMessageBox.information(self, "模拟模式", "模拟模式不调用 API，不需要设置密钥。")
            return
        k, ok = QInputDialog.getText(self, "设置 API 密钥",
                                     f"粘贴接口 {self.settings.api.get('base_url', '')} 的 API 密钥：\n"
                                     "密钥保存在 Windows 凭据管理器，不会写进任何文件。",
                                     QLineEdit.Password)
        if ok and k.strip():
            if save_api_key(k.strip(), self.settings.key_account()):
                QMessageBox.information(self, "已保存", "密钥已保存。")
            else:
                os.environ[self.settings.key_env] = k.strip()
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
        keep = set(self.selected()) if self._rows else set()
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        self._rows = []
        if not self.org:
            self.table.blockSignals(False)
            self._set_enabled()
            return
        want = FILTERS[self.cmb_filter.currentIndex()][1]
        self.table.setUpdatesEnabled(False)
        black = QBrush(QColor("#1a1a1a"))
        for i, it in enumerate(self.org.items):
            if not filter_match(it, want):
                continue
            r = self.table.rowCount()
            self.table.insertRow(r)
            self._rows.append(i)
            dest_name = it.archived_to and Path(it.archived_to).name or it.new_name or ""
            dest_dir = it.archived_to and str(Path(it.archived_to).parent) or it.target_dir or ""
            full_note = "；".join(it.notes)
            short = it.notes[0] if it.notes else ""
            if len(short) > 24 or len(it.notes) > 1:
                short = short[:24] + "…"
            vals = [state_text(it), it.name, it.category or "", it.location or "",
                    it.sub_part or "", it.process or "", it.date or "", dest_name, dest_dir, short]
            tips = {1: it.origin, 7: dest_name, 8: dest_dir, NOTE_COL: full_note}
            key = "new" if it.status == "new" else it.decision
            for c, v in enumerate(vals):
                cell = QTableWidgetItem(v)
                cell.setToolTip(tips.get(c) or v)
                if c == 0:
                    cell.setData(STATE_ROLE, key)   # 由 StatePillDelegate 画成色块
                    cell.setBackground(QBrush(QColor(COLORS.get(key, "#ffffff"))))
                    cell.setForeground(black)
                self.table.setItem(r, c, cell)
        self.table.setUpdatesEnabled(True)
        self._autosize()
        if keep:
            sm = self.table.selectionModel()
            for r, i in enumerate(self._rows):
                if i in keep:
                    sm.select(self.table.model().index(r, 0),
                              QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.table.blockSignals(False)
        c = self.org.counts()
        skip_detail = []
        if c["dup"]:
            skip_detail.append(f"重复 {c['dup']}")
        if c["unreadable"]:
            skip_detail.append(f"损坏 {c['unreadable']}")
        def chip(key, text):
            return (f"<span style='background:{COLORS[key]};color:#1a1a1a;'>"
                    f"&nbsp;{text}&nbsp;</span>")
        parts = [f"共 {c['total']} 张", chip(READY, f"可归档 {c[READY]}"),
                 chip(CONFIRM, f"需确认 {c[CONFIRM]}"), chip(REVIEW, f"放复核区 {c[REVIEW]}"),
                 chip(SKIP, f"跳过 {c[SKIP]}" + (f"（{'，'.join(skip_detail)}）"
                                                 if skip_detail else "")),
                 chip(DONE, f"已正式归档 {c[DONE]}"), chip(SENT, f"已送人工复核 {c[SENT]}")]
        if c["unrecognized"]:
            parts.append(chip("new", f"待识别 {c['unrecognized']}"))
        self.lbl_counts.setText("&nbsp; ".join(parts))
        self.lbl_items.setText(f"列表中 {c['total']} 张")
        self._counts = c
        self._refresh_est()
        self._set_enabled()
        self.show_detail()

    def _autosize(self):
        """照片数量或识别结果变化时，按内容调整关键列宽（有上下限）；说明列固定宽度。"""
        if not self.org or not self._rows:
            return
        sig = (len(self.org.items), self.org.recognized_count(),
               sum(1 for it in self.org.items if it.decision in FINISHED))
        if sig == self._size_sig:
            return
        self._size_sig = sig
        for c, (lo, hi) in COL_W.items():
            self.table.resizeColumnToContents(c)
            self.table.setColumnWidth(c, max(lo, min(hi, self.table.columnWidth(c))))
        self.table.setColumnWidth(NOTE_COL, NOTE_W)

    def selected(self) -> list[int]:
        rows = sorted({i.row() for i in self.table.selectedIndexes()})
        return [self._rows[r] for r in rows if r < len(self._rows)]

    def show_detail(self):
        sel = self.selected()
        if not sel or not self.org:
            self.lbl_dest.setText("在左侧选择照片，这里显示完整的拟归档路径和新文件名。")
            self.lbl_info.setText("")
            self.lbl_img.setPixmap(QPixmap())
            self.lbl_img.setText("选择左侧照片查看")
            return
        it = self.org.items[sel[0]]
        pm = load_preview(it.src)
        if pm:
            self.lbl_img.setPixmap(pm.scaled(self.lbl_img.size(), Qt.KeepAspectRatio,
                                             Qt.SmoothTransformation))
        else:
            self.lbl_img.setPixmap(QPixmap())
            self.lbl_img.setText("无法预览（文件损坏或不是图片）")
        ai = it.ai or {}
        req = (self.org.tree.requirement_for(it.category, it.sub_part, it.process)
               if it.category and it.process else None)
        info = [f"<b>{_esc(it.name)}</b>　"
                f"{'（共选中 %d 张，显示第 1 张）' % len(sel) if len(sel) > 1 else ''}",
                f"来源：{_esc(it.origin)}"]
        if ai:
            info += [f"水印：{_esc(ai.get('watermark_text') or '无')}",
                     f"画面：{_esc(ai.get('scene') or '')}　"
                     f"{('[' + _esc(ai['shot']) + ']') if ai.get('shot') else ''}",
                     f"依据：{_esc(ai.get('reason') or '')}"]
        if req:
            info.append(f"<span style='color:#1a8f50'>业主要求：{_esc(req)}</span>")
        if it.notes:
            info.append("<b>说明：</b><br>" + "<br>".join(
                f"<span style='color:#b00020'>· {_esc(n)}</span>" for n in it.notes))
        self.lbl_info.setText("<br>".join(info))
        self.lbl_dest.setText(self._dest_html(it))
        self._loading_detail = True
        self.ed_cat.setCurrentText(it.category or "")
        self._cat_changed()
        self.ed_loc.setCurrentText(it.location or "")
        self.ed_sub.setCurrentText(it.sub_part or "")
        self._fill_processes()
        self.ed_proc.setCurrentText(it.process or "")
        self.ed_date.setText(it.date or "")
        self._loading_detail = False
        self._preview_timer.stop()

    def _dest_html(self, it, preview=None) -> str:
        """拟归档去向（完整路径）。preview 为修改字段后、尚未应用时的预览结果。"""
        root = self.org.root
        p = preview or it
        head = f"<b>状态：</b>{_esc(state_text(p))}"
        if it.archived_to:
            kind = "已送人工复核到" if it.decision == SENT else "已正式归档到"
            return f"{head}<br><b>{kind}：</b>{_esc(str(root / it.archived_to))}"
        if p.status in ("unreadable", "dup_batch", "dup_archive") or p.decision == SKIP:
            return f"{head}<br>本次不归档。"
        if p.status == "new":
            return f"{head}<br>尚未识别，识别后显示拟归档路径。"
        lines = [head]
        if preview is not None:
            lines[0] = "<span style='color:#b35c00'><b>修改后预览（点“应用修改”生效）</b></span><br>" + head
        if p.decision == READY and p.target_dir and p.new_name:
            lines += [f"<b>拟归档到：</b>{_esc(str(root / p.target_dir / p.new_name))}",
                      f"<b>新文件名：</b>{_esc(p.new_name)}"]
            if p.new_dirs:
                lines.append("将新建文件夹：" + _esc("、".join(p.new_dirs)))
        else:
            if p.target_dir and p.new_name:
                lines.append(f"确认后将归档到：{_esc(str(root / p.target_dir / p.new_name))}")
            if self.org.review_unresolved:
                lines.append(f"<b>本次将送人工复核区：</b>"
                             f"{_esc(str(root / self.org.review_dest() / it.name))}（保留原文件名）")
            else:
                lines.append("本次不归档，留在列表中。")
        return "<br>".join(lines)

    def _schedule_preview(self, *_):
        if not self._loading_detail and self.org and self.selected():
            self._preview_timer.start()

    def update_dest_preview(self):
        sel = self.selected()
        if not sel or not self.org:
            return
        it = self.org.items[sel[0]]
        if it.decision in FINISHED or it.status in ("unreadable", "dup_archive"):
            return
        d = self.ed_date.text().strip()
        fields = {"category": self.ed_cat.currentText().strip(),
                  "location": self.ed_loc.currentText().strip(),
                  "sub_part": self.ed_sub.currentText().strip(),
                  "process": self.ed_proc.currentText().strip()}
        if re.match(r"^\d{4}-\d{2}-\d{2}$", d) or not d:
            fields["date"] = d
        same = all((getattr(it, k) or "") == v for k, v in fields.items())
        self.lbl_dest.setText(self._dest_html(it) if same
                              else self._dest_html(it, self.org.preview(sel[0], **fields)))

    def open_viewer(self):
        sel = self.selected()
        if not sel or not self.org:
            return
        it = self.org.items[sel[0]]
        if not Path(it.src).exists():
            return
        self._viewer = ImageViewer(it.src, f"{it.name} — {it.origin}", self)
        self._viewer.show()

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
    def _review_toggled(self, on: bool):
        if self.org:
            self.org.review_unresolved = on
            self.refresh_table()

    def do_archive(self):
        if not self.org:
            return
        self.apply_template()
        self.org.review_unresolved = self.chk_review.isChecked()
        c = self.org.counts()
        if c["to_formal"] + c["to_review"] == 0:
            QMessageBox.information(self, "提示", self._archive_hint(c) or "没有需要归档的照片。")
            return
        new_dirs = sorted({d for it in self.org.items if it.decision == READY
                           for d in it.new_dirs})
        msg = f"将正式归档 {c['to_formal']} 张照片到归档目录（改名，原照片不动）。"
        if c["to_review"]:
            msg += f"\n另有 {c['to_review']} 张需确认或无法确定位置的照片送“人工复核区”（不改名）。"
        if new_dirs:
            msg += f"\n\n会新建 {len(new_dirs)} 个文件夹，例如：\n  " + "\n  ".join(new_dirs[:5])
        if c[CONFIRM] and not self.org.review_unresolved:
            msg += f"\n\n{c[CONFIRM]} 张“需确认”的照片这次不归档，留在列表中。"
        if c["unrecognized"]:
            msg += f"\n\n{c['unrecognized']} 张待识别的照片这次不归档，留在列表中。"
        if self.mock:
            msg += "\n\n（模拟模式：费用 ¥0，但会真的复制写入所选归档目录。）"
        if QMessageBox.question(self, "确认归档", msg + "\n\n是否开始？") != QMessageBox.Yes:
            return

        def done(r):
            self.refresh_table()
            text = f"归档完成：正式归档 {r['archived']} 张，送人工复核 {r['review']} 张。"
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
                f"撤销 {b['ts'].replace('T', ' ')} 的这批归档（正式归档 {b['formal']} 张，"
                f"送人工复核 {b['review']} 张）？\n"
                "只删除本软件复制进去且内容未改动过的文件，以及本批新建的空文件夹；"
                "台账中的对应记录同时删除；原始照片不受影响。") != QMessageBox.Yes:
            return
        self._start(lambda progress: self.org.undo_last(), on_done=lambda r: (
            self.refresh_table(), self._show_tree_summary(),
            self._log(f"已撤销：删除 {r['removed']} 个文件"),
            QMessageBox.information(self, "已撤销", f"已删除 {r['removed']} 个文件"
                                    + (f"，{r['kept']} 个文件已被改动或移走，未删除" if r["kept"] else "")
                                    + f"；台账已移除 {r['ledger_rows_removed']} 条记录。"
                                    "相关照片已回到列表中。")))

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
                  self.btn_view):
            b.setEnabled(items and not busy)
        # “确认归档”只在本次确实有照片要写入正式目录或人工复核区时可用
        if busy:                          # 后台任务进行中，不读取列表（避免与后台线程同时访问）
            self.btn_archive.setEnabled(False)
            return
        c = self.org.counts() if has else None
        can = bool(c and c["to_formal"] + c["to_review"] > 0)
        self.btn_archive.setEnabled(can)
        self.lbl_archive_hint.setText(self._archive_hint(c) if has else "")
        for b in (self.btn_undo, self.btn_open_root, self.btn_ledger):
            b.setEnabled(has and not busy)

    def _archive_hint(self, c) -> str:
        if not c or not c["total"]:
            return ""
        wait = f"还有 {c['unrecognized']} 张待识别" if c["unrecognized"] else ""
        if c["to_formal"] + c["to_review"] == 0:
            if wait:
                return wait + "，请先点 ③ 开始识别"
            if c[CONFIRM] and not self.chk_review.isChecked():
                return f"{c[CONFIRM]} 张需确认：核对后点“确认无误”"
            return "没有需要归档的照片"
        t = f"本次：正式归档 {c['to_formal']} 张，送人工复核 {c['to_review']} 张"
        return t + (f"（{wait}，不会归档）" if wait else "")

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


def _esc(t) -> str:
    return (str(t).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def main(argv=None):
    argv = sys.argv if argv is None else argv
    if "--acceptance" in argv:           # 打包后验收（开发用）：photo_sorter/acceptance.py
        from .acceptance import main as acceptance_main
        return acceptance_main(argv)
    mock = "--mock" in argv or os.environ.get("PHOTO_SORTER_MOCK") == "1"
    app = QApplication(argv)
    app.setApplicationName("施工影像整理归档")
    theme.apply_theme(app, str(QSettings("photo-organizer", "main").value("theme", "auto")))
    from .v01_flow import setup_logging
    setup_logging(load_settings().work_dir)
    w = MainWindow(mock=mock)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
