# PyInstaller 打包配置：pyinstaller packaging/photo_organizer.spec
# 生成 dist/PhotoOrganizer/ 文件夹（双击 PhotoOrganizer.exe 运行）
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent

a = Analysis(
    [str(ROOT / "run_app.py")],
    pathex=[str(ROOT)],
    # config 目录下的所有资源（设置样例、业主工序要求、标准目录树）都要打包进去
    datas=[(str(f), "config") for f in sorted((ROOT / "config").iterdir())
           if f.suffix in (".yaml", ".txt")],
    hiddenimports=collect_submodules("keyring.backends") + collect_submodules("qdarktheme")
    + ["pillow_heif", "darkdetect"],
    excludes=["tkinter", "matplotlib", "pytest", "IPython", "numpy", "lxml"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="PhotoOrganizer",
          console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="PhotoOrganizer", upx=False)
