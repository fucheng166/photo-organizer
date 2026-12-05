"""V0.1 视觉识别验证命令行工具。

用法示例（在项目根目录执行）：
  python scripts/v01.py scan  D:\\照片\\已分类样本 --name test1
  python scripts/v01.py labels-export --name test1
  python scripts/v01.py labels-import --name test1 data/work/test1_标注.xlsx
  python scripts/v01.py probe D:\\照片\\某张.jpg
  python scripts/v01.py estimate --name test1 --model plus
  python scripts/v01.py run --name test1 --model plus --limit 20
  python scripts/v01.py escalate --name test1 --from plus --to max
  python scripts/v01.py report --name test1 --model plus
  python scripts/v01.py compare --name test1 --split dev
  python scripts/v01.py spend
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from photo_sorter.config import load_categories, load_settings  # noqa: E402
from photo_sorter.dataset import export_label_template, import_labels, scan_dataset  # noqa: E402
from photo_sorter.evaluate import compare, evaluate  # noqa: E402
from photo_sorter.imageprep import prepare_image  # noqa: E402
from photo_sorter.prompt import PROMPT_VERSION, build_messages  # noqa: E402
from photo_sorter.runner import estimate, make_client, run_recognition  # noqa: E402
from photo_sorter.store import Store  # noqa: E402
from photo_sorter.vlm import extract_json, normalize_result  # noqa: E402


def stratified_limit(photos, limit: int | None):
    """按人工分类轮流抽取，避免 --limit 只取到前几个分类。"""
    if not limit or limit >= len(photos):
        return list(photos)
    groups = defaultdict(list)
    for p in photos:
        groups[p["label_category"] or ""].append(p)
    out, i = [], 0
    keys = sorted(groups)
    while len(out) < limit:
        added = False
        for k in keys:
            if i < len(groups[k]) and len(out) < limit:
                out.append(groups[k][i])
                added = True
        if not added:
            break
        i += 1
    return out


def ctx(args):
    settings = load_settings(args.settings)
    if getattr(args, "max_side", None):
        settings.image["max_side"] = args.max_side
    rules = load_categories(args.categories)
    store = Store(settings.work_dir / "v01.db")
    return settings, rules, store


def select(store, args):
    photos = store.photos(args.name, args.split)
    photos = [p for p in photos if not (p["note"] or "").startswith("无法读取")]
    if not photos:
        sys.exit(f"数据集 {args.name!r} 没有照片，请先执行 scan")
    return stratified_limit(photos, args.limit)


def confirm(msg: str, yes: bool) -> bool:
    if yes:
        return True
    return input(msg + " 输入 y 继续：").strip().lower() == "y"


def cmd_scan(args):
    settings, rules, store = ctx(args)
    r = scan_dataset(Path(args.root), args.name, rules, store,
                     settings.raw["dataset"]["holdout_ratio"], args.layout)
    print("扫描完成：", json.dumps(r["stats"], ensure_ascii=False))
    photos = store.photos(args.name)
    from collections import Counter
    c = Counter(p["label_category"] or "(未对齐)" for p in photos)
    print("人工分类分布：")
    for k, v in c.most_common():
        print(f"  {k}: {v}")
    sp = Counter(p["split"] for p in photos)
    print(f"划分：dev {sp['dev']} 张 / holdout {sp['holdout']} 张")
    if r["unknown_folders"]:
        print("以下文件夹名无法对齐到分类规则（请在 categories.yaml 的 aliases 中补充，或在标注表中修改）：")
        for k, v in r["unknown_folders"].items():
            print(f"  {k}: {v} 张")


def cmd_labels_export(args):
    settings, rules, store = ctx(args)
    out = Path(args.out) if args.out else settings.work_dir / f"{args.name}_标注.xlsx"
    export_label_template(store, args.name, out)
    print(f"标注模板已生成：{out}\n请补充线路、塔号、拍摄日期等（可只填部分），然后执行 labels-import。")


def cmd_labels_import(args):
    settings, rules, store = ctx(args)
    r = import_labels(store, args.name, Path(args.xlsx), rules)
    print(json.dumps(r, ensure_ascii=False))


def cmd_estimate(args):
    settings, rules, store = ctx(args)
    model = settings.model(args.model)
    photos = select(store, args)
    e = estimate(photos, model, settings, rules, store)
    print(f"模型 {model.name}，上传最长边 {settings.image['max_side']}px，提示词 {PROMPT_VERSION}")
    print(f"照片 {e.total} 张，已缓存 {e.cached}，需调用 {e.to_call}")
    print(f"预估输入 {e.input_tokens} tokens，输出 {e.output_tokens} tokens，"
          f"预估费用约 {e.cost:.4f} 元（价格以配置为准，请先核实）")
    print(f"本月已用 {store.month_spent():.4f} 元 / 月度上限 {settings.budget['monthly_limit_yuan']} 元")


def _run(args, photos, model, settings, rules, store):
    e = estimate(photos, model, settings, rules, store)
    print(f"需调用 {e.to_call} 张（已缓存 {e.cached}），预估费用约 {e.cost:.4f} 元，"
          f"单次上限 {settings.budget['task_limit_yuan']} 元，"
          f"本月已用 {store.month_spent():.4f}/{settings.budget['monthly_limit_yuan']} 元")
    if e.to_call == 0:
        print("无需调用。")
        return
    if not args.mock:
        if not settings.api_key():
            sys.exit(f"未设置环境变量 {settings.api['api_key_env']}，无法调用 API")
        if not confirm("照片压缩副本（不含 EXIF）将上传到云端模型。", args.yes):
            print("已取消。")
            return
    client = make_client(settings, rules, args.mock)
    if args.mock:
        truth = {p["sha256"]: {"category": p["label_category"], "line": p["label_line"],
                               "tower_no": p["label_tower"], "date": p["label_date"]}
                 for p in store.photos(args.name)}
        client.oracle = truth.get
    try:
        rep = run_recognition(photos, model, settings, rules, store, client, mock=args.mock)
    finally:
        client.close()
    st = store.task_stats(rep.task_id)
    print(f"完成：成功 {rep.done}，失败 {rep.failed}，跳过缓存 {rep.skipped_cached}；"
          f"本次实际 {st['input_tokens']}+{st['output_tokens']} tokens，费用 {st['cost']:.4f} 元"
          + ("（模拟，不计入预算）" if args.mock else ""))
    if rep.stopped_reason:
        print("已停止：", rep.stopped_reason)
    for e in rep.errors[:10]:
        print("  错误：", e)


def cmd_run(args):
    settings, rules, store = ctx(args)
    model = settings.model(args.model)
    _run(args, select(store, args), model, settings, rules, store)


def cmd_escalate(args):
    """把首轮结果中需复核/有冲突/失败的照片交给更强模型复核。"""
    settings, rules, store = ctx(args)
    src = settings.model(args.src)
    dst = settings.model(args.dst or settings.raw.get("review_model"))
    max_side = settings.image["max_side"]
    picked = []
    for p in select(store, args):
        r = store.get_result(p["sha256"], src.name, PROMPT_VERSION, max_side)
        if r is None:
            continue
        if r["status"] != "ok":
            picked.append(p)
            continue
        res = json.loads(r["result_json"])
        if res["need_review"] or res["conflict"]:
            picked.append(p)
    print(f"首轮 {src.name} 中需复核 {len(picked)} 张，交给 {dst.name}")
    if picked:
        _run(args, picked, dst, settings, rules, store)


def cmd_report(args):
    settings, rules, store = ctx(args)
    model = settings.model(args.model)
    out = settings.work_dir / "reports"
    rev = settings.model(args.review_model).name if args.review_model else None
    r = evaluate(store, args.name, model.name, settings.image["max_side"], out, rev)
    print(r["md"].read_text(encoding="utf-8"))
    print(f"Excel 明细：{r['xlsx']}")


def cmd_compare(args):
    settings, rules, store = ctx(args)
    combos = None
    if args.plan:
        combos = []
        for item in args.plan:
            # 格式：模型档案@分辨率[+复核档案]，如 flash@1280+max
            head, _, rv = item.partition("+")
            mk, _, side = head.partition("@")
            combos.append((settings.model(mk).name, int(side or settings.image["max_side"]),
                           settings.model(rv).name if rv else None))
    r = compare(store, args.name, settings.work_dir / "reports", combos, args.split)
    print(r["md"].read_text(encoding="utf-8"))
    print(f"Excel：{r['xlsx']}")


def cmd_probe(args):
    """单张试调用，检查接口连通性和输出格式；会产生一次真实费用（mock 除外）。"""
    settings, rules, store = ctx(args)
    model = settings.model(args.model)
    img = prepare_image(Path(args.image), settings.image["max_side"],
                        settings.image.get("jpeg_quality", 85))
    print(f"EXIF 时间：{img.exif.shoot_time}  设备：{img.exif.device}  "
          f"原图 {img.exif.width}x{img.exif.height} → 上传 {img.upload_size}，"
          f"{len(img.jpeg_bytes) // 1024} KB")
    if not args.mock and not settings.api_key():
        sys.exit(f"未设置环境变量 {settings.api['api_key_env']}")
    if not args.mock and not confirm("将上传 1 张压缩副本调用 API。", args.yes):
        return
    client = make_client(settings, rules, args.mock)
    msgs = build_messages(rules, img.data_url(), img.exif.shoot_time, img.exif.device)
    resp = client.chat_for(img.sha256, model, msgs) if args.mock else client.chat(model, msgs)
    cost = model.cost(resp.input_tokens, resp.output_tokens)
    store.log_call("probe", model.name, img.sha256, resp.input_tokens, resp.output_tokens,
                   cost, True, args.mock)
    print("原始输出：\n", resp.content)
    print(f"tokens {resp.input_tokens}+{resp.output_tokens}，费用 {cost:.5f} 元，"
          f"耗时 {resp.latency_s:.1f}s")
    try:
        print("规范化结果：\n", json.dumps(normalize_result(extract_json(resp.content), rules),
                                      ensure_ascii=False, indent=1))
    except Exception as e:
        print("解析失败：", e)


def cmd_spend(args):
    settings, rules, store = ctx(args)
    print(f"本月已用 {store.month_spent():.4f} 元 / 上限 {settings.budget['monthly_limit_yuan']} 元")
    for r in store.conn.execute(
            "SELECT month, model, COUNT(*), SUM(input_tokens), SUM(output_tokens), SUM(cost) "
            "FROM api_calls WHERE mock=0 GROUP BY month, model ORDER BY month"):
        print(f"  {r[0]} {r[1]}: {r[2]} 次, {r[3]}+{r[4]} tokens, {r[5]:.4f} 元")


def main(argv=None):
    ap = argparse.ArgumentParser(description="施工影像识别 V0.1 验证工具")
    ap.add_argument("--settings", help="配置文件，默认 config/settings.yaml")
    ap.add_argument("--categories", help="分类规则，默认 config/categories.yaml")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def common(p, run=False):
        p.add_argument("--name", required=True, help="数据集名称")
        p.add_argument("--split", choices=["dev", "holdout"], help="只处理调试集或验证集")
        p.add_argument("--limit", type=int, help="最多处理张数（按分类均匀抽取）")
        p.add_argument("--max-side", type=int, help="覆盖上传副本最长边像素")
        if run:
            p.add_argument("--mock", action="store_true", help="离线模拟，不调用 API")
            p.add_argument("--yes", action="store_true", help="跳过确认")

    p = sub.add_parser("scan", help="扫描已人工分类的照片目录")
    p.add_argument("root")
    p.add_argument("--name", required=True)
    p.add_argument("--layout", help='目录层级含义，如 "line/tower/category"；默认上级文件夹=分类')
    p.set_defaults(fn=cmd_scan)

    p = sub.add_parser("labels-export", help="导出标注模板 Excel")
    p.add_argument("--name", required=True)
    p.add_argument("--out")
    p.set_defaults(fn=cmd_labels_export)

    p = sub.add_parser("labels-import", help="导入补充好的标注 Excel")
    p.add_argument("--name", required=True)
    p.add_argument("xlsx")
    p.set_defaults(fn=cmd_labels_import)

    p = sub.add_parser("estimate", help="预估费用")
    common(p)
    p.add_argument("--model")
    p.set_defaults(fn=cmd_estimate)

    p = sub.add_parser("run", help="批量识别")
    common(p, run=True)
    p.add_argument("--model")
    p.set_defaults(fn=cmd_run)

    p = sub.add_parser("escalate", help="需复核照片交给强模型复核")
    common(p, run=True)
    p.add_argument("--from", dest="src", required=True)
    p.add_argument("--to", dest="dst")
    p.set_defaults(fn=cmd_escalate)

    p = sub.add_parser("report", help="生成评估报告")
    p.add_argument("--name", required=True)
    p.add_argument("--model")
    p.add_argument("--max-side", type=int)
    p.add_argument("--review-model", help="合并复核模型结果（评估两级识别策略）")
    p.set_defaults(fn=cmd_report)

    p = sub.add_parser("compare", help="多模型/分辨率方案对比（同一批照片）")
    p.add_argument("--name", required=True)
    p.add_argument("--split", choices=["dev", "holdout"])
    p.add_argument("--plan", nargs="*",
                   help="指定方案，如 flash@1024 plus@1280 flash@1280+max；默认对比全部已有结果")
    p.set_defaults(fn=cmd_compare)

    p = sub.add_parser("probe", help="单张试调用")
    p.add_argument("image")
    p.add_argument("--model")
    p.add_argument("--max-side", type=int)
    p.add_argument("--mock", action="store_true")
    p.add_argument("--yes", action="store_true")
    p.set_defaults(fn=cmd_probe)

    p = sub.add_parser("spend", help="查看 API 费用")
    p.set_defaults(fn=cmd_spend)

    args = ap.parse_args(argv)
    args.fn(args)


if __name__ == "__main__":
    main()
