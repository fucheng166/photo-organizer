# 施工影像智能整理工具

当前版本：**V0.1 视觉识别验证**（命令行）。目标是用已人工分类的照片测试云端视觉模型的识别准确率与费用。

## 安装（Windows）
1. 安装 Python 3.10 及以上（安装时勾选 “Add python.exe to PATH”）。
2. 在项目目录打开 PowerShell：
```bash
pip install -r requirements.txt
```
3. 复制配置并按需修改（价格务必核实）：
```bash
copy config\settings.example.yaml config\settings.yaml
```
```bash
copy config\categories.example.yaml config\categories.yaml
```
4. 设置 API 密钥（只存在本机环境变量里，不要写进任何文件）：
```bash
setx DASHSCOPE_API_KEY "你的密钥"
```
设置后需重新打开 PowerShell。

## V0.1 测试步骤
```bash
python scripts/v01.py scan D:\样本照片 --name test1
```
扫描后会显示各分类张数、dev/holdout 划分，以及无法对齐到分类规则的文件夹名（在 categories.yaml 的 aliases 中补充后重新 scan）。

```bash
python scripts/v01.py labels-export --name test1
```
（可选）在生成的 `data/work/test1_标注.xlsx` 中补充线路、塔号、拍摄日期，再导入：
```bash
python scripts/v01.py labels-import --name test1 data/work/test1_标注.xlsx
```

单张试调用，确认接口正常：
```bash
python scripts/v01.py probe D:\样本照片\钢筋安装\IMG_001.jpg --model plus
```

预估费用、小批量试跑、生成报告：
```bash
python scripts/v01.py estimate --name test1 --model plus --split dev
```
```bash
python scripts/v01.py run --name test1 --model plus --split dev --limit 30
```
```bash
python scripts/v01.py report --name test1 --model plus
```

两级策略（低成本模型首轮，疑难照片交强模型）：
```bash
python scripts/v01.py run --name test1 --model flash
```
```bash
python scripts/v01.py escalate --name test1 --from flash --to max
```
```bash
python scripts/v01.py report --name test1 --model flash --review-model max
```

对比分辨率：任意命令加 `--max-side 1024`。查看累计费用：`python scripts/v01.py spend`。

不花钱试运行流程：`run`/`escalate`/`probe` 加 `--mock`（模拟结果，不代表真实准确率）。

## 安全说明
- 原始照片只读，不会被修改、移动或删除；所有生成文件在 `data/work/`。
- 上传的是去除 EXIF/GPS 的压缩副本。
- 中断（Ctrl+C）后重新执行同一命令，已完成的照片自动跳过，不重复计费。

文档：`docs/需求文档.md`、`docs/技术设计.md`、`docs/开发进度.md`。
