"""双击或 `python run_app.py` 启动 V0.1 识别测试窗口。加 --mock 为模拟模式（不调用 API）。"""
import sys

from photo_sorter.gui_v01 import main

if __name__ == "__main__":
    sys.exit(main())
