"""V0.1 图形界面流程相关测试（自动生成分类、测试流程、推荐方案、窗口冒烟测试）。"""
import json
import os
import sys
import time
from collections import Counter
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from photo_sorter.catgen import clean_name, merge_new_folders, rules_from_folders  # noqa: E402
from photo_sorter.config import load_categories, load_settings  # noqa: E402
from photo_sorter.prompt import prompt_key  # noqa: E402
from photo_sorter.v01_flow import V01Project, _ratio, stratified_sample  # noqa: E402
from synthetic import make_dataset  # noqa: E402


@pytest.fixture
def settings(tmp_path):
    raw = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text(encoding="utf-8"))
    raw["work_dir"] = str(tmp_path / "work")
    sp = tmp_path / "settings.yaml"
    sp.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    return load_settings(sp)


def test_clean_name():
    assert clean_name("03-混凝土浇筑") == "混凝土浇筑"
    assert clean_name("1.基坑开挖") == "基坑开挖"
    assert clean_name("2026") == "2026"


def test_rules_from_folders():
    lib = load_categories()
    rules = rules_from_folders(Counter({"03-混凝土浇筑": 5, "养护": 3, "怪名字": 2, "其他": 1}), lib)
    names = rules.names
    assert "混凝土浇筑" in names and "养护" in names and "怪名字" in names
    assert rules.canonical("03-混凝土浇筑") == "混凝土浇筑"
    hint = next(c.hint for c in rules.categories if c.name == "养护")
    assert "养护" in hint or "覆盖" in hint            # 从内置库补全要点
    assert rules.fallback_category == "其他"            # 沿用用户自己的兜底文件夹
    assert rules.non_construction_category == "非施工照片"
    added = merge_new_folders(rules, Counter({"养护": 3, "新工序": 2}), lib)
    assert added == ["新工序"]


def test_prompt_key_changes_with_hints():
    lib = load_categories()
    rules = rules_from_folders(Counter({"基坑开挖": 1}), lib)
    k1 = prompt_key(rules)
    rules.categories[0].hint = "改过的要点"
    assert prompt_key(rules) != k1


def test_ratio_and_sample():
    assert _ratio("18/22 = 81.8%") == pytest.approx(18 / 22)
    assert _ratio("—") is None
    photos = [{"label_category": c} for c in "aaaaabbc"]
    s = stratified_sample(photos, 3)
    assert sorted(p["label_category"] for p in s) == ["a", "b", "c"]


def test_flow_end_to_end(settings, tmp_path, monkeypatch):
    monkeypatch.setattr("photo_sorter.v01_flow.app_dir", lambda: tmp_path)
    d = make_dataset(tmp_path / "样本", per_cat=6)
    pr = V01Project(d, settings, mock=True)
    s = pr.scan()
    assert s.labeled == s.total and s.unreadable == 1
    assert pr.rules_path.exists()
    e = pr.estimate_plan("compare")
    assert e["calls"] > 0 and e["cost"] > 0
    pr.run_plan("trial", progress=lambda m: None)
    pr.run_plan("compare", progress=lambda m: None)
    r = pr.results("dev")
    assert r["schemes"] == ["plus", "flash", "flash+max"]
    assert pr.recommend("dev") in r["schemes"]
    pr.run_plan("final", "plus", progress=lambda m: None)
    assert pr.results("holdout")["schemes"] == ["plus"]
    # 修改要点 → 新提示词 → 需重新识别
    pr.update_hints({"养护": "新要点"})
    assert pr.estimate_plan("trial")["calls"] > 0
    z = pr.export_bundle()
    import zipfile
    names = zipfile.ZipFile(z).namelist()
    assert "说明.json" in names and "categories.yaml" in names
    assert not any(n.lower().endswith((".jpg", ".png", ".heic")) for n in names)  # 不含照片
    # 再次打开同一文件夹沿用之前的分类规则与结果
    pr.close()
    pr2 = V01Project(d, settings, mock=True)
    assert next(c.hint for c in pr2.rules.categories if c.name == "养护") == "新要点"
    pr2.close()


def test_flow_stop(settings, tmp_path):
    import threading
    d = make_dataset(tmp_path / "样本", per_cat=6)
    pr = V01Project(d, settings, mock=True)
    pr.scan()
    ev = threading.Event()
    ev.set()
    r = pr.run_plan("compare", progress=lambda m: None, stop_event=ev)
    assert r["stopped"]
    assert pr.results("dev") is None
    pr.close()


def test_gui_smoke(settings, tmp_path, monkeypatch):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtWidgets import QApplication, QMessageBox
    import photo_sorter.gui_v01 as g
    monkeypatch.setattr(g, "load_settings", lambda: settings)
    monkeypatch.setattr("photo_sorter.v01_flow.app_dir", lambda: tmp_path)
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: errors.append(a)))
    monkeypatch.setattr(g.QDesktopServices, "openUrl", staticmethod(lambda *a: True))
    app = QApplication.instance() or QApplication([])
    w = g.MainWindow(mock=True)
    d = make_dataset(tmp_path / "样本", per_cat=4)

    def wait():
        t = time.time()
        while w.is_busy() or time.time() - t < 0.2:
            app.processEvents()
            time.sleep(0.02)
            assert time.time() - t < 60
        app.processEvents()

    w.open_folder(d)
    wait()
    assert w.tbl_cats.rowCount() >= 5
    w.plan_radios["compare"].setChecked(True)
    w.start_plan()
    wait()
    assert w.tbl_res.rowCount() == 3 and "推荐方案" in w.lbl_reco.text()
    w.export_bundle()
    wait()
    assert not errors
    w.close()


def test_gui_main_smoke(settings, tmp_path, monkeypatch):
    """整理归档主窗口：打开归档目录 → 添加照片 → 识别（模拟）→ 批量修改 → 归档 → 撤销。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    from PySide6.QtCore import QSettings
    from PySide6.QtWidgets import QApplication, QMessageBox
    import photo_sorter.gui_main as g
    from test_organizer import _img, make_archive
    monkeypatch.setattr(g, "load_settings", lambda: settings)
    monkeypatch.setattr("photo_sorter.organizer.load_settings", lambda: settings)
    ini = str(tmp_path / "qs.ini")
    monkeypatch.setattr(g, "QSettings", lambda *a: QSettings(ini, QSettings.IniFormat))
    monkeypatch.setattr(QMessageBox, "question", staticmethod(lambda *a, **k: QMessageBox.Yes))
    monkeypatch.setattr(QMessageBox, "information", staticmethod(lambda *a, **k: None))
    errors = []
    monkeypatch.setattr(QMessageBox, "critical", staticmethod(lambda *a, **k: errors.append(a)))
    monkeypatch.setattr(QMessageBox, "warning", staticmethod(lambda *a, **k: errors.append(a)))
    monkeypatch.setattr(g.QDesktopServices, "openUrl", staticmethod(lambda *a: True))

    arch = make_archive(tmp_path / "888工序见证照片")
    before = sum(1 for _ in arch.rglob("*.jpg"))
    src = tmp_path / "下载"
    for i in range(6):
        _img(src / f"微信图片_{i:03d}.jpg", i + 100)
    app = QApplication.instance() or QApplication([])
    w = g.MainWindow(mock=True)

    def wait():
        t = time.time()
        while w.is_busy() or time.time() - t < 0.2:
            app.processEvents()
            time.sleep(0.02)
            assert time.time() - t < 60
        app.processEvents()

    w.open_archive(arch)
    wait()
    assert "风力发电机组" in w.lbl_tree.text()
    w._add([src])
    wait()
    w.start_recognize()
    wait()
    assert w.table.rowCount() == 6
    w.table.selectRow(0)
    w.ed_cat.setCurrentText("风力发电机组")
    w.ed_loc.setCurrentText("WN05")
    w.ed_sub.setCurrentText("")
    w.ed_proc.setCurrentText("塔筒吊装")
    w.ed_date.setText("2026-12-05")
    w.apply_edit()
    w.do_archive()
    wait()
    assert (arch / "风力发电机组/WN05/塔筒吊装").exists()
    assert sum(1 for _ in arch.rglob("*.jpg")) > before
    w.do_undo()
    wait()
    assert sum(1 for _ in arch.rglob("*.jpg")) == before
    assert len(list(src.glob("*.jpg"))) == 6          # 原图未动
    assert not errors, errors
    w.close()


def test_acceptance_script(tmp_path):
    """打包验收脚本（与 Windows EXE 上运行的是同一份）在源码下也能全部通过。"""
    import json
    import subprocess
    env = dict(os.environ, QT_QPA_PLATFORM="offscreen", PYTHONUTF8="1")
    out = tmp_path / "验收"
    p = subprocess.run([sys.executable, str(ROOT / "run_app.py"), "--acceptance", str(out)],
                       env=env, cwd=str(tmp_path), capture_output=True, text=True, timeout=300)
    rep = json.loads((out / "report.json").read_text(encoding="utf-8"))
    failed = [c for c in rep["checks"] if not c["ok"]]
    assert p.returncode == 0 and rep["passed"], (failed, rep.get("error"))
    assert len(rep["checks"]) >= 30


def test_model_settings_and_theme(tmp_path, monkeypatch):
    """工具 → 模型设置：保存到 程序目录/config/settings.yaml，保留其他设置；主题深浅可切换。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6")
    import photo_sorter.config as cfg
    monkeypatch.setattr(cfg, "app_dir", lambda: tmp_path)
    s0 = cfg.load_settings()
    assert s0.models["flash"].name == "qwen3.7-flash"      # 内置默认是实测可用的模型
    assert s0.raw["default_model"] == "flash"
    p = cfg.save_model_settings({"max": {"name": "qwen3.9-plus", "price_input": 3,
                                         "price_output": 9}})
    assert p == tmp_path / "config" / "settings.yaml"
    s1 = cfg.load_settings()
    assert s1.models["max"].name == "qwen3.9-plus" and s1.models["max"].price_output == 9
    assert s1.models["flash"].name == "qwen3.7-flash" and s1.budget == s0.budget

    from PySide6.QtWidgets import QApplication
    from photo_sorter import theme
    import photo_sorter.gui_main as g
    app = QApplication.instance() or QApplication([])
    assert theme.apply_theme(app, "dark") is True and theme.is_dark()
    assert theme.apply_theme(app, "light") is False
    assert "QPushButton#primary" in app.styleSheet()
    dlg = g.ApiDialog(s1, mock=True)
    assert dlg.values()["max"]["name"] == "qwen3.9-plus"
    dlg.cmb_preset.setCurrentText("硅基流动 SiliconFlow")
    a = dlg.api_values()
    assert a["base_url"] == "https://api.siliconflow.cn/v1" and a["use_json_mode"] is False
    assert a["api_key_env"] == "PHOTO_SORTER_API_KEY" and "api_key" not in a
    dlg.run_test("flash")                                   # 模拟模式：不联网
    app.processEvents()
    assert "测试通过" in dlg.lbl_result.text()
    p2 = cfg.save_model_settings(dlg.values(), a)
    s2 = cfg.load_settings()
    assert s2.api["base_url"] == "https://api.siliconflow.cn/v1"
    assert s2.key_account() == "api-key:api.siliconflow.cn"
    assert "sk-" not in p2.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        cfg.save_model_settings({}, {"api_key": "sk-123"})


def test_api_test_function(monkeypatch):
    """测试按钮背后的逻辑：读出测试图文字 → 通过；读不出 → 可能不支持图片；404/401 → 对应提示。"""
    import httpx
    import photo_sorter.apitest as at
    from photo_sorter.vlm import OpenAICompatClient

    def client(handler):
        c = OpenAICompatClient("https://x/v1", "sk-test", max_retries=0)
        c._http = httpx.Client(transport=httpx.MockTransport(handler))
        return c

    def ok_reply(req):
        body = json.loads(req.content)
        assert body["messages"][0]["content"][0]["type"] == "image_url"
        return httpx.Response(200, json={"choices": [{"message": {"content":
            json.dumps({"shape": "圆形", "color": "红色", "text": "PS-1234"})}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 20}})

    real = at.make_test_image
    data_url, code = real()
    assert data_url.startswith("data:image/jpeg;base64,") and code.startswith("PS-")
    monkeypatch.setattr(at, "make_test_image", lambda: (data_url, "PS-1234"))
    r = at.test_model("https://x/v1", "sk", "m", client=client(ok_reply))
    assert r.ok and r.input_tokens == 300
    r = at.test_model("https://x/v1", "sk", "m", client=client(lambda req: httpx.Response(
        200, json={"choices": [{"message": {"content": "我看不到图片"}}]})))
    assert not r.ok and "不支持图片" in r.detail
    r = at.test_model("https://x/v1", "sk", "nope", client=client(lambda req: httpx.Response(
        404, json={"error": {"message": "Model not exist."}})))
    assert not r.ok and "模型名称" in r.title
    r = at.test_model("https://x/v1", "sk", "m", client=client(lambda req: httpx.Response(
        401, json={"error": {"message": "Invalid API-key"}})))
    assert not r.ok and "密钥" in r.title
    assert not at.test_model("https://x/v1", "", "m").ok
