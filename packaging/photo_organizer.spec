# PyInstaller 打包配置：pyinstaller packaging/photo_organizer.spec
# 生成 dist/PhotoOrganizer/ 文件夹（双击 PhotoOrganizer.exe 运行）
from pathlib import Path
from PyInstaller.utils.hooks import collect_submodules

ROOT = Path(SPECPATH).parent

a = Analysis(
    [str(ROOT / "run_app.py")],
    pathex=[str(ROOT)],
    datas=[(str(ROOT / "config" / "settings.example.yaml"), "config"),
           (str(ROOT / "config" / "categories.example.yaml"), "config")],
    hiddenimports=collect_submodules("keyring.backends") + ["pillow_heif"],
    excludes=["tkinter", "matplotlib", "pytest", "IPython", "numpy", "lxml"],
)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="PhotoOrganizer",
          console=False, upx=False)
coll = COLLECT(exe, a.binaries, a.datas, name="PhotoOrganizer", upx=False)
