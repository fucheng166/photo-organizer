import hashlib
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from PIL import Image

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from photo_sorter.budget import BudgetExceeded, BudgetGuard  # noqa: E402
from photo_sorter.config import load_categories, load_settings  # noqa: E402
from photo_sorter.dataset import export_label_template, import_labels, scan_dataset  # noqa: E402
from photo_sorter.evaluate import evaluate, norm_date, norm_tower, field_match  # noqa: E402
from photo_sorter.imageprep import estimate_image_tokens, prepare_image, sha256_file  # noqa: E402
from photo_sorter.runner import run_recognition  # noqa: E402
from photo_sorter.store import Store  # noqa: E402
from photo_sorter.vlm import (ApiError, MockClient, OpenAICompatClient, extract_json,  # noqa: E402
                              normalize_result)
from synthetic import make_dataset  # noqa: E402


@pytest.fixture
def env(tmp_path):
    raw = yaml.safe_load((ROOT / "config/settings.example.yaml").read_text(encoding="utf-8"))
    raw["work_dir"] = str(tmp_path / "work")
    raw["api"]["max_retries"] = 1
    sp = tmp_path / "settings.yaml"
    sp.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
    settings = load_settings(sp)
    rules = load_categories()
    store = Store(settings.work_dir / "v01.db")
    photos_dir = make_dataset(tmp_path / "photos")
    yield settings, rules, store, photos_dir
    store.close()


def snapshot(d: Path):
    return {p: (p.stat().st_mtime_ns, sha256_file(p)) for p in d.rglob("*") if p.is_file()}


def test_category_alias(env):
    _, rules, _, _ = env
    assert rules.canonical("养护") == "混凝土养护"
    assert rules.canonical("03-混凝土浇筑") == "混凝土浇筑"
    assert rules.canonical("神秘文件夹") is None


def test_prepare_image_readonly_and_rotation(env):
    _, _, _, d = env
    before = snapshot(d)
    p = next(d.rglob("IMG_*_1.jpg"))   # orientation=6
    with Image.open(p) as im:
        w, h = im.size
    img = prepare_image(p, max_side=1280)
    assert max(img.upload_size) <= 1280
    # 旋转 90° 后宽高互换
    assert (img.upload_size[0] > img.upload_size[1]) == (h > w)
    up = Image.open(__import__("io").BytesIO(img.jpeg_bytes))
    assert not up.getexif()            # 上传副本不含 EXIF
    assert snapshot(d) == before       # 原图未被修改


def test_heic(env):
    _, _, _, d = env
    heic = list(d.rglob("*.heic"))
    if not heic:
        pytest.skip("无 HEIC 支持")
    assert prepare_image(heic[0]).upload_size == (800, 600)


def test_scan_and_labels(env, tmp_path):
    settings, rules, store, d = env
    r = scan_dataset(d, "t", rules, store, 0.3)
    assert r["stats"]["duplicate"] == 1
    assert r["stats"]["unreadable"] == 1
    assert "神秘文件夹" in r["unknown_folders"]
    photos = store.photos("t")
    assert {p["split"] for p in photos} <= {"dev", "holdout"}
    # 无 EXIF 的照片不得填入时间
    assert any(p["exif_time"] is None for p in photos)
    assert any(p["exif_time"] == "2026-11-10 09:00:00" for p in photos)
    xl = export_label_template(store, "t", tmp_path / "l.xlsx")
    from openpyxl import load_workbook
    wb = load_workbook(xl)
    ws = wb.active
    for row in ws.iter_rows(min_row=2):
        if row[2].value == "神秘文件夹":
            row[3].value = "其他施工影像"
        row[4].value = "C线"
        row[5].value = "C001"
    wb.save(xl)
    res = import_labels(store, "t", xl, rules)
    assert res["updated"] == len(photos)
    assert all(p["label_category"] for p in store.photos("t"))


def test_normalize_result(env):
    _, rules, _, _ = env
    r = normalize_result({"primary": "胡乱分类", "watermark": {"present": False, "line": "无"},
                          "is_construction": True}, rules)
    assert r["primary"] == "其他施工影像" and r["need_review"]
    assert r["watermark"]["line"] is None
    r = normalize_result({"primary": "钢筋安装", "secondary": ["钢筋安装", "模板", "xx"],
                          "watermark": {"present": True, "text": "C线|C012"},
                          "conflict": False, "need_review": False}, rules)
    assert r["primary"] == "钢筋安装" and r["secondary"] == ["模板安装"]
    assert not r["need_review"]          # 缺字段不触发分类复核
    assert r["missing_fields"] == ["线路", "塔号", "拍摄时间"]


def test_extract_json():
    assert extract_json('```json\n{"a": 1}\n```')["a"] == 1
    assert extract_json('结果如下：{"a": {"b": 2}} 完毕')["a"]["b"] == 2


def test_norms():
    assert norm_tower("C012") == norm_tower("c12#") == norm_tower("C12号塔") == "c12"
    assert norm_date("2026年12月3日 10:20") == "2026-12-03"
    assert norm_date("2026:12:03 10:20:00") == "2026-12-03"
    assert field_match("line", "C线", "220kV某某C线路")
    assert not field_match("tower", "C12", None)


def test_budget_guard(env):
    _, _, store, _ = env
    g = BudgetGuard(store, task_limit=0.05, monthly_limit=50, per_call_estimate=0.02)
    g.reserve(); g.settle(0.02)
    g.reserve(); g.settle(0.02)
    with pytest.raises(BudgetExceeded):
        g.reserve()
    store.log_call("x", "m", "s", 1, 1, 49.99, True)
    g2 = BudgetGuard(store, task_limit=10, monthly_limit=50, per_call_estimate=0.02)
    with pytest.raises(BudgetExceeded):
        g2.reserve()


def test_token_estimate():
    assert estimate_image_tokens(4000, 3000, 1280, 32) == 40 * 30 + 2


def test_end_to_end_mock(env):
    settings, rules, store, d = env
    before = snapshot(d)
    scan_dataset(d, "t", rules, store, 0.3)
    photos = [p for p in store.photos("t") if not (p["note"] or "").startswith("无法读取")]
    client = MockClient(rules)
    truth = {p["sha256"]: {"category": p["label_category"]} for p in photos}
    client.oracle = truth.get
    model = settings.model("plus")
    rep = run_recognition(photos, model, settings, rules, store, client, mock=True,
                          progress=lambda *a: None)
    n_unique = len({p["sha256"] for p in photos})
    assert rep.done == n_unique and rep.failed == 0
    # 再次运行全部命中缓存
    rep2 = run_recognition(photos, model, settings, rules, store, client, mock=True,
                           progress=lambda *a: None)
    assert rep2.done == 0 and rep2.skipped_cached == n_unique
    assert store.month_spent() == 0  # 模拟调用不计入真实预算
    from photo_sorter.prompt import prompt_key
    out = evaluate(store, "t", model.name, settings.image["max_side"],
                   settings.work_dir / "reports", pv=prompt_key(rules))
    assert out["xlsx"].exists() and out["md"].exists()
    assert out["summary"]["全部"]["已识别"] == len(photos)
    assert snapshot(d) == before


def test_task_budget_stops(env):
    settings, rules, store, d = env
    scan_dataset(d, "t", rules, store, 0.3)
    photos = [p for p in store.photos("t") if not (p["note"] or "").startswith("无法读取")]
    settings.budget["task_limit_yuan"] = 0.0001
    client = MockClient(rules)
    rep = run_recognition(photos, settings.model("plus"), settings, rules, store, client,
                          mock=True, progress=lambda *a: None)
    assert rep.stopped_reason and "预算" in rep.stopped_reason
    assert rep.done == 0


def test_real_client_with_fake_server(env, monkeypatch):
    """用 httpx MockTransport 模拟百炼接口：验证请求格式、usage 解析、401 不重试、500 重试。"""
    settings, rules, _, d = env
    calls = []

    def handler(req: httpx.Request):
        calls.append(req)
        body = json.loads(req.content)
        assert req.headers["authorization"] == "Bearer sk-test"
        assert body["messages"][1]["content"][0]["image_url"]["url"].startswith("data:image/jpeg")
        if len(calls) == 1:
            return httpx.Response(500, json={"error": {"message": "busy"}})
        return httpx.Response(200, json={
            "id": "req1", "choices": [{"message": {"content": '{"primary": "基坑开挖"}'}}],
            "usage": {"prompt_tokens": 1234, "completion_tokens": 56}})

    c = OpenAICompatClient("https://x/v1", "sk-test", max_retries=2)
    c._http = httpx.Client(transport=httpx.MockTransport(handler),
                           headers={"Authorization": "Bearer sk-test"})
    monkeypatch.setattr("time.sleep", lambda s: None)
    from photo_sorter.prompt import build_messages
    img = prepare_image(next(d.rglob("*.jpg")))
    r = c.chat(settings.model("plus"), build_messages(rules, img.data_url(), None, None))
    assert (r.input_tokens, r.output_tokens) == (1234, 56) and len(calls) == 2

    c._http = httpx.Client(transport=httpx.MockTransport(
        lambda req: httpx.Response(401, json={"error": {"message": "bad key"}})))
    with pytest.raises(ApiError) as ei:
        c.chat(settings.model("plus"), [])
    assert "401" in str(ei.value) and not ei.value.retryable


def test_compare_common_subset(env):
    from photo_sorter.evaluate import compare
    settings, rules, store, d = env
    scan_dataset(d, "t", rules, store, 0.3)
    photos = [p for p in store.photos("t") if not (p["note"] or "").startswith("无法读取")]
    client = MockClient(rules)
    client.oracle = {p["sha256"]: {"category": p["label_category"]} for p in photos}.get
    q = lambda *a: None
    run_recognition(photos, settings.model("flash"), settings, rules, store, client, True, q)
    run_recognition(photos[:8], settings.model("plus"), settings, rules, store, client, True, q)
    from photo_sorter.prompt import prompt_key
    r = compare(store, "t", settings.work_dir / "reports", pv=prompt_key(rules))
    assert len(r["rows"]) == 2
    labeled8 = {p["rel_path"] for p in photos[:8] if p["label_category"]}
    assert r["n_common"] == len(labeled8)      # 只在两方案共同识别的照片上对比
    assert r["md"].exists() and r["xlsx"].exists()


# ---------- 用户实测（v0.2.2 结果包）暴露的问题 ----------

def test_extract_json_array_and_non_object():
    """模型偶尔输出 [ {...} ]：取第一个对象；完全不是对象时报错（记为解析失败）。"""
    assert extract_json('[{"primary": "钢筋绑扎"}]') == {"primary": "钢筋绑扎"}
    assert extract_json('```json\n[{"a": 1}, {"a": 2}]\n```') == {"a": 1}
    with pytest.raises(ValueError):
        extract_json("[1, 2]")


def test_primary_with_hint_appended(env):
    """模型把“名称：判断要点”整行抄为 primary，应对齐到该分类，而不是落入兜底分类。"""
    from photo_sorter.config import Category, CategoryRules
    from photo_sorter.vlm import normalize_result
    rules = CategoryRules(project_name="", categories=[
        Category("基坑开挖", "挖掘机作业、人工掏挖", []), Category("箱变基础基坑开挖", "", []),
        Category("钢筋绑扎", "坑内绑扎钢筋笼", []), Category("其他施工影像", "", [])],
        fallback_category="其他施工影像", non_construction_category="")
    for raw, want in (("钢筋绑扎：坑内绑扎钢筋笼、主筋箍筋、钢筋间距检查", "钢筋绑扎"),
                      ("'基坑开挖：挖掘机作业'", "基坑开挖"),
                      ("【钢筋绑扎】", "钢筋绑扎"),
                      ("风机基础钢筋绑扎", "钢筋绑扎"),
                      ("箱变基础基坑开挖（人工清底）", "箱变基础基坑开挖")):
        r = normalize_result({"primary": raw, "secondary": [raw]}, rules)
        assert r["primary"] == want, raw
        assert not any("不在规则中" in x for x in r["review_reasons"])
    r = normalize_result({"primary": "塔筒运输"}, rules)
    assert r["primary"] == "其他施工影像" and r["need_review"]


def test_reparse_cached_results(tmp_path):
    """修复解析后，已缓存的原始输出可重新解析生效，不重新调用 API。"""
    st = Store(tmp_path / "x.db")
    st.save_result("s1", "m", "pv", 1280, "parse_error", '[{"primary": "A"}]', None,
                   "AttributeError", 10, 10, 0.01, 1.0)
    st.save_result("s2", "m", "pv", 1280, "ok", '{"primary": "B"}', {"primary": "B"},
                   None, 10, 10, 0.01, 1.0)
    n = st.reparse("pv", lambda raw: extract_json(raw))
    assert n == 1
    r = st.get_result("s1", "m", "pv", 1280)
    assert r["status"] == "ok" and json.loads(r["result_json"]) == {"primary": "A"}
    assert st.reparse("pv", lambda raw: extract_json(raw)) == 0
    st.close()


def test_keyword_hints_and_prompt_v2():
    from photo_sorter.config import Category, CategoryRules
    from photo_sorter.domain_hints import fill_empty_hints
    from photo_sorter.prompt import PROMPT_VERSION, build_user_prompt
    rules = CategoryRules(project_name="", categories=[
        Category("箱变垫层浇筑", "", []), Category("基础垫层浇筑", "", []),
        Category("基础二次灌浆", "", []), Category("钢筋绑扎", "用户自己写的", []),
        Category("奇怪分类", "", [])], fallback_category="奇怪分类", non_construction_category="")
    filled = fill_empty_hints(rules)
    assert set(filled) == {"箱变垫层浇筑", "基础垫层浇筑", "基础二次灌浆"}
    h = {c.name: c.hint for c in rules.categories}
    assert "箱变" in h["箱变垫层浇筑"] and "灌浆料" in h["基础二次灌浆"]
    assert h["钢筋绑扎"] == "用户自己写的" and h["奇怪分类"] == ""
    text = build_user_prompt(rules, None, None)
    assert PROMPT_VERSION == "v2" and "【箱变垫层浇筑】" in text and "易混工序区分要点" in text


# ---------- 用户实测（v0.2.3 结果包）：qwen3.8-flash 返回字符串数组 ----------

def test_extract_json_string_arrays():
    obj = {"primary": "基础验槽", "watermark": {"text": "施工内容：验槽"}}
    js = json.dumps(obj, ensure_ascii=False)
    # 对象被包成字符串放进数组
    assert extract_json(json.dumps([js], ensure_ascii=False)) == obj
    # 第一个元素是说明文字，第二个才是对象字符串
    assert extract_json(json.dumps(["识别结果如下", js], ensure_ascii=False)) == obj
    # JSON 被拆成多段字符串
    parts = [js[:10], js[10:30], js[30:]]
    assert extract_json(json.dumps(parts, ensure_ascii=False)) == obj
    # 二次转义：数组里是带转义的 JSON 字符串
    assert extract_json(json.dumps([json.dumps(js)], ensure_ascii=False)) == obj
    # 字符串里带 ```json 包裹
    assert extract_json(json.dumps(["```json\n" + js + "\n```"], ensure_ascii=False)) == obj
    # 纯文字数组仍报解析失败（不编造结果）
    with pytest.raises(ValueError):
        extract_json('["基础验槽", "风机基础"]')


def test_json_mode_400_falls_back_once():
    """百炼 JSON 模式生成中止（HTTP 400 …response_format）：去掉 JSON 模式重试一次。"""
    bodies = []

    def handler(req):
        b = json.loads(req.content)
        bodies.append(b)
        if "response_format" in b:
            return httpx.Response(400, json={"error": {"message":
                "Model output became abnormal while generating a JSON response for response_format."}})
        return httpx.Response(200, json={"id": "r1", "choices": [{"message": {"content": '{"a": 1}'}}],
                                         "usage": {"prompt_tokens": 5, "completion_tokens": 3}})

    c = OpenAICompatClient("https://x/v1", "sk-test", max_retries=0)
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    from photo_sorter.config import ModelProfile
    import inspect
    params = inspect.signature(ModelProfile).parameters
    m = ModelProfile(**{k: (0 if k != "name" else "qwen-test") for k, p in params.items()
                        if p.default is inspect._empty})
    r = c.chat(m, [{"role": "user", "content": "x"}])
    assert r.content == '{"a": 1}' and len(bodies) == 2
    assert "response_format" in bodies[0] and "response_format" not in bodies[1]

    # 其他 400 仍然直接报错、不重试
    bodies.clear()
    c._http = httpx.Client(transport=httpx.MockTransport(
        lambda req: (bodies.append(1), httpx.Response(400, json={"error": {"message": "bad image"}}))[1]))
    with pytest.raises(ApiError):
        c.chat(m, [{"role": "user", "content": "x"}])
    assert len(bodies) == 1


# ---------- 用户实测（v0.2.7 结果包）：照片全部在“默认(不归类)”文件夹 ----------

def test_unlabeled_folder_and_calibration(tmp_path):
    from photo_sorter.catgen import count_label_folders, is_unlabeled_folder
    assert is_unlabeled_folder("默认(不归类)") and is_unlabeled_folder("未分类")
    assert not is_unlabeled_folder("基坑开挖") and not is_unlabeled_folder("")
    for i, d in enumerate(["默认(不归类)", "默认(不归类)", "基坑开挖"]):
        p = tmp_path / "照片" / d / f"{i}.jpg"
        p.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 48), (i * 40, 90, 90)).save(p)
    c = count_label_folders(tmp_path / "照片")
    assert c[""] == 2 and c["基坑开挖"] == 1 and "默认(不归类)" not in c

    st = Store(tmp_path / "s.db")
    assert st.avg_output_tokens("m") is None
    for _ in range(6):
        st.log_call("t", "m", "x", 1000, 4000, 0.01, True)
    assert st.avg_output_tokens("m") == 4000
    # 解析失败的错误信息带上模型原始输出开头，便于下次结果包分析
    st.save_result("s1", "m", "pv", 1280, "parse_error", '["吊装施工", "其他"]', None, "旧", 1, 1, 0, 1)
    assert st.reparse("pv", lambda raw: extract_json(raw)) == 1
    err = st.get_result("s1", "m", "pv", 1280)["error"]
    assert "吊装施工" in err and "原始输出" in err


# ---------- 用户实测：deepseek-v4.1-flash / 千问 max 大量“识别失败：Expecting value” ----------

def test_empty_reply_thinking_model(monkeypatch):
    """思考型模型把输出额度耗在思考上、content 为空：自动加大额度重试一次，费用累计；
    仍为空时给出原因说明；深度思考开关写入请求，并单独缓存。"""
    from photo_sorter.config import ModelProfile
    from photo_sorter.vlm import empty_reply_reason
    calls = []

    def handler(req):
        b = json.loads(req.content)
        calls.append(b)
        if b["max_tokens"] < 10000:
            return httpx.Response(200, json={"choices": [{"finish_reason": "length", "message": {
                "content": "", "reasoning_content": "思考" * 500}}],
                "usage": {"prompt_tokens": 1000, "completion_tokens": b["max_tokens"]}})
        return httpx.Response(200, json={"choices": [{"finish_reason": "stop", "message": {
            "content": '{"primary": "基坑开挖"}'}}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 6000}})

    c = OpenAICompatClient("https://x/v1", "sk-test", max_retries=0, max_tokens=4096)
    c._http = httpx.Client(transport=httpx.MockTransport(handler))
    m = ModelProfile(key="f", name="deepseek-v4.1-flash", price_input=1, price_output=1)
    r = c.chat(m, [{"role": "user", "content": "x"}])
    assert r.content and len(calls) == 2 and calls[1]["max_tokens"] == 16384
    assert r.input_tokens == 2000 and r.output_tokens == 4096 + 6000
    assert "enable_thinking" not in calls[0]

    calls.clear()
    m2 = ModelProfile(key="f", name="deepseek-v4.1-flash", price_input=1, price_output=1,
                      thinking=False)
    c.chat(m2, [{"role": "user", "content": "x"}])
    assert calls[0]["enable_thinking"] is False
    assert m2.cache_id == "deepseek-v4.1-flash-nothink" and m.cache_id == m.name

    from photo_sorter.vlm import ApiResponse
    msg = empty_reply_reason(ApiResponse("", 1, 1, 0.1, finish_reason="length", reasoning_chars=900))
    assert "深度思考" in msg and "关闭" in msg
    with pytest.raises(ValueError, match="为空"):
        extract_json("")
    assert extract_json('<think>先看水印{"x":1}</think>{"primary": "回填"}') == {"primary": "回填"}
