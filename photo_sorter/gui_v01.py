"""V0.1 识别测试窗口：按 ①②③④ 步骤操作，不需要命令行。"""
from __future__ import annotations

import os
import re
import sys
import threading
import traceback
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFont
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QButtonGroup, QComboBox,
                               QFileDialog, QGroupBox, QHBoxLayout, QHeaderView, QLabel,
                               QLineEdit, QMainWindow, QMessageBox, QPlainTextEdit,
                               QProgressBar, QPushButton, QRadioButton, QScrollArea,
                               QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget)

from . import __version__
from .config import load_settings
from .imageprep import prepare_image
from .prompt import build_messages
from .runner import make_client
from .secret_store import get_api_key, keyring_available, mask, save_api_key
from .v01_flow import PLANS, SCHEMES, V01Project
from .vlm import extract_json, normalize_result

BAILIAN_URL = "https://bailian.console.aliyun.com/"

METRIC_HELP = (
    "怎么看结果：\n"
    "• 主分类准确率：AI 分的类和你原来分的类一致的比例，越高越好。\n"
    "• 需复核比例：AI 自己拿不准、建议人工看一眼的照片比例。\n"
    "• 免复核照片的准确率：AI 认为有把握的那部分照片的准确率——它决定以后能否放心自动归档。\n"
    "• 每千张费用：按本次实际消耗推算整理 1000 张照片要花多少钱。\n"
    "• 线路/塔号/日期准确率：只有在标注表里填了正确答案时才会显示，否则为“—”。"
)


class Worker(QObject):
    progress = Signal(str)
    done = Signal(object)
    failed = Signal(str)

    def __init__(self, fn, *args, **kw):
        super().__init__()
        self.fn, self.args, self.kw = fn, args, kw

    def run(self):
        try:
            r = self.fn(*self.args, progress=self.progress.emit, **self.kw)
            self.done.emit(r)
        except Exception as e:  # 显示给用户，同时写日志
            import logging
            logging.getLogger("photo_sorter").exception("任务出错")
            self.failed.emit(f"{type(e).__name__}: {e}\n\n{traceback.format_exc(limit=3)}")


def _wrap(text: str) -> QLabel:
    lb = QLabel(text)
    lb.setWordWrap(True)
    lb.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return lb


class MainWindow(QMainWindow):
    def __init__(self, mock: bool = False):
        super().__init__()
        self.mock = mock
        self.settings = load_settings()
        self.project: V01Project | None = None
        self._thread: QThread | None = None
        self._stop = threading.Event()
        self._session_key: str | None = None    # 凭据管理器不可用时仅保存在内存
        self.setWindowTitle(f"施工影像识别测试 V{__version__}" + ("（模拟模式）" if mock else ""))
        self.resize(1000, 900)

        body = QWidget()
        lay = QVBoxLayout(body)
        lay.setSpacing(12)
        title = QLabel("施工影像识别测试")
        f = QFont()
        f.setPointSize(16)
        f.setBold(True)
        title.setFont(f)
        lay.addWidget(title)
        lay.addWidget(_wrap("用你已经人工分好类的照片，测试 AI 识别得准不准、要花多少钱。"
                            "原始照片只读取、不会被修改。按 ① → ④ 的顺序操作即可。"))
        if mock:
            warn = _wrap("当前为模拟模式：不调用 API、不花钱，结果是随机模拟的，仅用于熟悉操作。")
            warn.setStyleSheet("background:#fff3cd;padding:6px;border-radius:4px;")
            lay.addWidget(warn)
        lay.addWidget(self._build_step1())
        lay.addWidget(self._build_step2())
        lay.addWidget(self._build_step3())
        lay.addWidget(self._build_step4())
        lay.addStretch(1)

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setWidget(body)
        self.setCentralWidget(scroll)
        self._refresh_key_status()
        self._set_enabled()

    # ---------------- ① ----------------
    def _build_step1(self):
        g = QGroupBox("① 选择样本照片文件夹")
        v = QVBoxLayout(g)
        v.addWidget(_wrap("文件夹里按分类放好子文件夹，例如：样本\\基坑开挖\\*.jpg、样本\\钢筋安装\\*.jpg。"
                          "子文件夹的名字就是分类名，软件会自动识别，不需要另外写规则。"))
        h = QHBoxLayout()
        self.btn_folder = QPushButton("选择文件夹…")
        self.btn_folder.clicked.connect(self.choose_folder)
        self.lbl_folder = QLabel("尚未选择")
        h.addWidget(self.btn_folder)
        h.addWidget(self.lbl_folder, 1)
        v.addLayout(h)
        self.lbl_scan = _wrap("")
        v.addWidget(self.lbl_scan)
        self.tbl_cats = QTableWidget(0, 3)
        self.tbl_cats.setHorizontalHeaderLabels(["分类", "照片数", "判断要点（可选：告诉 AI 这一类照片里通常能看到什么）"])
        hh = self.tbl_cats.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.Stretch)
        self.tbl_cats.setMinimumHeight(220)
        v.addWidget(self.tbl_cats)
        h2 = QHBoxLayout()
        h2.addWidget(QLabel("工程名称（可选）："))
        self.ed_project = QLineEdit()
        h2.addWidget(self.ed_project, 1)
        self.btn_save_hints = QPushButton("保存修改")
        self.btn_save_hints.clicked.connect(self.save_hints)
        h2.addWidget(self.btn_save_hints)
        v.addLayout(h2)
        return g

    def choose_folder(self):
        d = QFileDialog.getExistingDirectory(self, "选择已分类的样本照片文件夹")
        if d:
            self.open_folder(Path(d))

    def open_folder(self, path: Path):
        if self.project:
            self.project.close()
        self.project = V01Project(path, self.settings, mock=self.mock)
        self.lbl_folder.setText(str(path))
        self.lbl_scan.setText("正在扫描照片，请稍候…")
        self._start(self.project_scan, on_done=self._scan_done)

    def project_scan(self, progress):
        return self.project.scan()

    def _scan_done(self, s):
        tips = [f"共找到 <b>{s.total}</b> 张照片，<b>{sum(1 for c in s.categories if c[1])}</b> 个分类；"
                f"自动分成调试集 {s.dev} 张、独立验证集 {s.holdout} 张。"]
        if s.duplicates:
            tips.append(f"有 {s.duplicates} 张是完全重复的文件，只会识别一次。")
        if s.unreadable:
            tips.append(f"有 {s.unreadable} 个文件打不开，已跳过。")
        if s.unlabeled_root_photos:
            tips.append(f"⚠ 有 {s.unlabeled_root_photos} 张照片直接放在根目录、没有放进分类文件夹，不参与测试。")
        if s.total < 50:
            tips.append("⚠ 照片较少，准确率参考价值有限，建议 100～200 张。")
        small = [c[0] for c in s.categories if 0 < c[1] < 5]
        if small:
            tips.append("⚠ 这些分类照片少于 5 张，结果不稳定：" + "、".join(small))
        n_lab = self.project.labeled_category_count()
        if n_lab < 2:
            tips.insert(0, "<span style='color:#cf222e;font-weight:bold'>⚠ 照片没有按工序分文件夹"
                        f"（只找到 {n_lab} 个分类文件夹，“默认/未分类”这类文件夹不算），"
                        "测试算不出准确率。请先挑 50～100 张按工序放进不同文件夹，文件夹名就是正确答案。</span>")
        tips.append("“非施工照片”“其他施工影像”是软件自动加的兜底分类。")
        self.lbl_scan.setText("<br>".join(tips))
        self.tbl_cats.setRowCount(0)
        for name, n, hint in s.categories:
            r = self.tbl_cats.rowCount()
            self.tbl_cats.insertRow(r)
            for col, val in enumerate((name, str(n), hint)):
                it = QTableWidgetItem(val)
                if col < 2:
                    it.setFlags(it.flags() & ~Qt.ItemIsEditable)
                self.tbl_cats.setItem(r, col, it)
        self.ed_project.setText(self.project.rules.project_name)
        self._refresh_estimate()
        self._refresh_results()

    def save_hints(self):
        if not self.project:
            return
        hints = {self.tbl_cats.item(r, 0).text(): (self.tbl_cats.item(r, 2).text()
                                                   if self.tbl_cats.item(r, 2) else "")
                 for r in range(self.tbl_cats.rowCount())}
        self.project.update_hints(hints, self.ed_project.text())
        self._refresh_estimate()
        QMessageBox.information(self, "已保存",
                                "已保存。修改要点后，再次测试会重新识别（之前的结果仍保留）。")

    # ---------------- ② ----------------
    def _build_step2(self):
        g = QGroupBox("② 填写阿里云百炼 API 密钥")
        v = QVBoxLayout(g)
        tip = ("在阿里云百炼控制台“API-KEY”页面创建密钥（以 sk- 开头），粘贴到下面，点“保存”。"
               "密钥保存在 Windows 凭据管理器里，不会写进任何文件。")
        v.addWidget(_wrap(tip))
        h = QHBoxLayout()
        self.ed_key = QLineEdit()
        self.ed_key.setEchoMode(QLineEdit.Password)
        self.ed_key.setPlaceholderText("sk-…")
        b_save = QPushButton("保存")
        b_save.clicked.connect(self.save_key)
        self.btn_test = QPushButton("测试连接（约 1 分钱）")
        self.btn_test.clicked.connect(self.test_connection)
        b_open = QPushButton("打开百炼控制台")
        b_open.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(BAILIAN_URL)))
        for w in (self.ed_key, b_save, self.btn_test, b_open):
            h.addWidget(w, 1 if w is self.ed_key else 0)
        v.addLayout(h)
        self.lbl_key = QLabel()
        v.addWidget(self.lbl_key)
        return g

    def api_key(self):
        return self._session_key or get_api_key(self.settings.key_env, self.settings.key_account())

    def _refresh_key_status(self):
        k = self.api_key()
        self.lbl_key.setText(f"当前密钥：{mask(k)}" + ("" if k else "（请先填写）"))

    def save_key(self):
        k = self.ed_key.text().strip()
        if not k:
            return
        if save_api_key(k, self.settings.key_account()):
            self._session_key = None
            msg = "已保存到 Windows 凭据管理器，下次打开软件无需重新填写。"
        else:
            self._session_key = k
            msg = "本机不支持凭据管理器，密钥仅在本次打开期间有效。"
        self.ed_key.clear()
        self._refresh_key_status()
        self._set_enabled()
        QMessageBox.information(self, "密钥", msg)

    def _client(self):
        if self._session_key and not self.mock:
            os.environ[self.settings.api.get("api_key_env", "DASHSCOPE_API_KEY")] = self._session_key
        return make_client(self.settings, self.project.rules, self.mock)

    def test_connection(self):
        if not self.project or not self.project.photos_for(None):
            QMessageBox.warning(self, "提示", "请先在 ① 选择样本照片文件夹。")
            return
        self._start(self._probe, on_done=self._probe_done)

    def _probe(self, progress):
        p = self.project.photos_for(None)[0]
        model = self.settings.model("flash")
        img = prepare_image(Path(p["abs_path"]), self.settings.image["max_side"])
        client = self._client()
        if self.mock:
            client.oracle = lambda sha: {"category": p["label_category"]}
        try:
            msgs = build_messages(self.project.rules, img.data_url(), img.exif.shoot_time,
                                  img.exif.device)
            resp = (client.chat_for(img.sha256, model, msgs) if self.mock
                    else client.chat(model, msgs))
        finally:
            client.close()
        cost = model.cost(resp.input_tokens, resp.output_tokens)
        self.project.store.log_call("probe", model.name, img.sha256, resp.input_tokens,
                                    resp.output_tokens, cost, True, self.mock)
        res = normalize_result(extract_json(resp.content), self.project.rules)
        return p["rel_path"], p["label_category"], res, cost, resp.latency_s

    def _probe_done(self, r):
        rel, truth, res, cost, lat = r
        QMessageBox.information(
            self, "连接正常",
            f"测试照片：{rel}\n你的分类：{truth}\nAI 分类：{res['primary']}\n"
            f"画面描述：{res.get('scene') or ''}\n\n耗时 {lat:.1f} 秒，花费 {cost:.4f} 元。")

    # ---------------- ③ ----------------
    def _build_step3(self):
        g = QGroupBox("③ 选择测试方案并开始")
        v = QVBoxLayout(g)
        v.addWidget(_wrap("建议顺序：先“试跑”确认正常 → 再“模型对比” → 最后用推荐方案做“最终验证”。"
                          "已识别过的照片会直接沿用结果，不会重复花钱。"))
        self.plan_group = QButtonGroup(self)
        self.plan_radios = {}
        for i, (key, cfg) in enumerate(PLANS.items()):
            rb = QRadioButton(f"{cfg['title']} —— {cfg['desc']}")
            self.plan_group.addButton(rb, i)
            self.plan_radios[key] = rb
            v.addWidget(rb)
            if key == "final":
                h = QHBoxLayout()
                h.addSpacing(24)
                h.addWidget(QLabel("最终验证使用的方案："))
                self.cmb_scheme = QComboBox()
                for k, name in SCHEMES.items():
                    self.cmb_scheme.addItem(name, k)
                self.cmb_scheme.setCurrentIndex(list(SCHEMES).index("flash+max"))
                self.cmb_scheme.currentIndexChanged.connect(self._refresh_estimate)
                h.addWidget(self.cmb_scheme)
                h.addStretch(1)
                v.addLayout(h)
        self.plan_radios["trial"].setChecked(True)
        self.plan_group.buttonClicked.connect(lambda _: self._refresh_estimate())
        self.lbl_est = _wrap("")
        v.addWidget(self.lbl_est)
        h = QHBoxLayout()
        self.btn_start = QPushButton("开始测试")
        self.btn_start.setMinimumHeight(34)
        self.btn_start.clicked.connect(self.start_plan)
        self.btn_stop = QPushButton("停止")
        self.btn_stop.clicked.connect(self.stop_plan)
        h.addWidget(self.btn_start)
        h.addWidget(self.btn_stop)
        h.addStretch(1)
        v.addLayout(h)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        self.progress.setFormat("")
        v.addWidget(self.progress)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setMinimumHeight(140)
        v.addWidget(self.log)
        return g

    def current_plan(self):
        for k, rb in self.plan_radios.items():
            if rb.isChecked():
                return k, (self.cmb_scheme.currentData() if k == "final" else None)
        return "trial", None

    def _refresh_estimate(self):
        if not self.project or not self.project.rules:
            self.lbl_est.setText("请先完成 ①。")
            return
        n_lab = self.project.labeled_category_count()
        if n_lab < 2 and QMessageBox.question(
                self, "照片没有按工序分好",
                f"这批照片只有 {n_lab} 个人工分类文件夹（例如全部在“默认(不归类)”里），"
                "软件不知道每张照片的正确工序，所以算不出准确率，测试结果只能看看 AI 怎么判的。\n\n"
                "要比较模型，请先挑 50～100 张，按工序放进不同的文件夹（文件夹名就是正确答案）再测试。\n\n"
                "仍然继续吗？") != QMessageBox.Yes:
            return
        plan, scheme = self.current_plan()
        e = self.project.estimate_plan(plan, scheme)
        self.lbl_est.setText(
            f"本次涉及 {e['photos']} 张照片，需新调用约 {e['calls']} 次，"
            f"<b>预计花费约 {e['cost']:.2f} 元</b>（按参考价估算，以阿里云账单为准）。"
            f"本月已花 {e['month_spent']:.2f} / {e['month_limit']:.0f} 元；"
            f"单次超过 {e['task_limit']:.0f} 元会自动停止。")

    def start_plan(self):
        if not self.project:
            QMessageBox.warning(self, "提示", "请先在 ① 选择样本照片文件夹。")
            return
        if not self.mock and not self.api_key():
            QMessageBox.warning(self, "提示", "请先在 ② 填写并保存 API 密钥。")
            return
        plan, scheme = self.current_plan()
        e = self.project.estimate_plan(plan, scheme)
        if not self.mock and e["calls"] > 0:
            ok = QMessageBox.question(
                self, "确认开始",
                f"将把 {e['calls']} 张照片的压缩副本（不含拍摄位置等信息）上传到阿里云百炼识别，"
                f"预计花费约 {e['cost']:.2f} 元。\n请确认这些照片允许上传。是否开始？")
            if ok != QMessageBox.Yes:
                return
        if self._session_key and not self.mock:
            os.environ[self.settings.api.get("api_key_env", "DASHSCOPE_API_KEY")] = self._session_key
        self._stop.clear()
        self.log.clear()
        self.progress.setRange(0, 0)
        self._start(self.project.run_plan, plan, scheme, stop_event=self._stop,
                    on_done=self._plan_done)

    def stop_plan(self):
        self._stop.set()
        self.log.appendPlainText("正在停止（等待进行中的几张完成）…")

    def _plan_done(self, r):
        self._refresh_estimate()
        self._refresh_results(PLANS[self.current_plan()[0]]["split"])

    def _on_progress(self, msg: str):
        self.log.appendPlainText(msg)
        m = re.search(r"进度 (\d+)/(\d+)", msg)
        if m:
            self.progress.setRange(0, int(m.group(2)))
            self.progress.setValue(int(m.group(1)))
            self.progress.setFormat("%v / %m")

    # ---------------- ④ ----------------
    def _build_step4(self):
        g = QGroupBox("④ 查看结果")
        v = QVBoxLayout(g)
        h = QHBoxLayout()
        h.addWidget(QLabel("查看："))
        self.cmb_split = QComboBox()
        self.cmb_split.addItem("调试集（试跑 / 模型对比）", "dev")
        self.cmb_split.addItem("独立验证集（最终验证）", "holdout")
        self.cmb_split.currentIndexChanged.connect(lambda _: self._refresh_results())
        h.addWidget(self.cmb_split)
        h.addStretch(1)
        v.addLayout(h)
        self.lbl_reco = _wrap("")
        v.addWidget(self.lbl_reco)
        self.tbl_res = QTableWidget(0, 0)
        self.tbl_res.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.tbl_res.setMinimumHeight(150)
        v.addWidget(self.tbl_res)
        v.addWidget(_wrap(METRIC_HELP))
        h = QHBoxLayout()
        self.btn_reports = QPushButton("生成并打开详细报告（Excel）")
        self.btn_reports.clicked.connect(self.open_reports)
        self.btn_bundle = QPushButton("导出结果包（发给 Claude 分析）")
        self.btn_bundle.clicked.connect(self.export_bundle)
        h.addWidget(self.btn_reports)
        h.addWidget(self.btn_bundle)
        h.addStretch(1)
        v.addLayout(h)
        return g

    def _refresh_results(self, split: str | None = None):
        if split:
            idx = self.cmb_split.findData(split)
            if idx >= 0 and idx != self.cmb_split.currentIndex():
                self.cmb_split.setCurrentIndex(idx)   # 会再次触发刷新
                return
        split = self.cmb_split.currentData()
        r = self.project.results(split) if self.project else None
        self.tbl_res.clear()
        if not r:
            self.tbl_res.setRowCount(0)
            self.tbl_res.setColumnCount(0)
            self.lbl_reco.setText("还没有结果。完成 ③ 后显示在这里。")
            return
        # 只显示关键列；线路/塔号/日期列仅在有数据时显示。完整数据见 Excel 报告。
        want = ["主分类准确率", "需复核比例", "免复核照片的准确率", "线路识别准确率",
                "塔号识别准确率", "拍摄日期识别准确率", "每千张费用(元)", "平均耗时(秒)"]
        cols = [r["head"].index(k) for k in want
                if not all(str(row[r["head"].index(k)]) in ("—", "None") for row in r["rows"])]
        head = ["方案"] + [r["head"][c] for c in cols]
        self.tbl_res.setColumnCount(len(head))
        self.tbl_res.setHorizontalHeaderLabels(head)
        self.tbl_res.setRowCount(len(r["rows"]))
        for i, (sch, row) in enumerate(zip(r["schemes"], r["rows"])):
            it = QTableWidgetItem(SCHEMES.get(sch, sch))
            it.setToolTip(row[0])
            self.tbl_res.setItem(i, 0, it)
            for j, c in enumerate(cols, 1):
                self.tbl_res.setItem(i, j, QTableWidgetItem(str(row[c])))
        self.tbl_res.resizeColumnsToContents()
        self.tbl_res.resizeRowsToContents()
        best = self.project.recommend(split)
        self.lbl_reco.setText(
            f"对比照片 {r['n_common']} 张。" +
            (f"<b>推荐方案：{SCHEMES[best]}</b>（准确率最高；相差不到 2 个百分点时选更便宜的）。"
             if best else ""))
        if best and split == "dev":
            self.cmb_scheme.setCurrentIndex(list(SCHEMES).index(best))

    def open_reports(self):
        if not self.project:
            return
        self._start(lambda progress: self.project.write_reports(),
                    on_done=lambda files: QDesktopServices.openUrl(
                        QUrl.fromLocalFile(str(self.project.dir / "reports"))))

    def export_bundle(self):
        if not self.project:
            return

        def done(z):
            QMessageBox.information(
                self, "结果包已生成",
                f"已生成：\n{z}\n\n里面是识别报告和分类规则，不含照片本身，但包含照片文件名和水印文字。"
                "把这个 zip 文件发给 Claude 即可。")
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(z.parent)))
        self._start(lambda progress: self.project.export_bundle(), on_done=done)

    # ---------------- 公共 ----------------
    def _set_enabled(self, busy: bool = False):
        has = self.project is not None
        self.btn_folder.setEnabled(not busy)
        self.btn_save_hints.setEnabled(has and not busy)
        self.btn_test.setEnabled(has and not busy and (self.mock or bool(self.api_key())))
        self.btn_start.setEnabled(has and not busy)
        self.btn_stop.setEnabled(busy)
        self.btn_reports.setEnabled(has and not busy)
        self.btn_bundle.setEnabled(has and not busy)

    def _start(self, fn, *args, on_done=None, **kw):
        # 回调必须是本窗口的方法，Qt 才会把它们排队到界面线程执行
        self._on_done = on_done
        self._thread = QThread(self)
        self._worker = Worker(fn, *args, **kw)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.done.connect(self._worker_done)
        self._worker.failed.connect(self._worker_failed)
        self._set_enabled(True)
        self._thread.start()

    def _finish(self):
        self._thread.quit()
        self._thread.wait()
        self.progress.setRange(0, 1)
        self.progress.setValue(1 if not self._stop.is_set() else 0)
        self._set_enabled(False)

    def _worker_done(self, r):
        self._finish()
        if self._on_done:
            self._on_done(r)

    def _worker_failed(self, msg):
        self._finish()
        self.log.appendPlainText("出错：" + msg)
        QMessageBox.critical(self, "出错了",
                             msg.split("\n")[0] + "\n\n详细信息已记录在日志中，"
                             "可点“导出结果包”发给 Claude 排查。")

    def is_busy(self) -> bool:
        return self._thread is not None and self._thread.isRunning()

    def closeEvent(self, ev):
        if self.is_busy():
            self._stop.set()
            self._thread.quit()
            self._thread.wait(15000)
        if self.project:
            self.project.close()
        super().closeEvent(ev)


def main(argv=None):
    argv = sys.argv if argv is None else argv
    mock = "--mock" in argv or os.environ.get("PHOTO_SORTER_MOCK") == "1"
    app = QApplication(argv)
    app.setApplicationName("施工影像识别测试")
    from PySide6.QtCore import QSettings
    from . import theme
    theme.apply_theme(app, str(QSettings("photo-organizer", "main").value("theme", "auto")))
    w = MainWindow(mock=mock)
    w.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
