# Build with scripts/build.ps1; outputs and caches belong under local-only/.
from pathlib import Path
import sys

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
    copy_metadata,
)

ROOT = Path(SPECPATH).parent
sys.path.insert(0, str(ROOT))

ocr_data = collect_data_files("rapidocr_onnxruntime")
if len([source for source, _ in ocr_data if source.lower().endswith(".onnx")]) < 3:
    raise SystemExit("RapidOCR's detector, classifier and recognizer models are required.")

ort_binaries = collect_dynamic_libs("onnxruntime")
if not any(Path(source).name.lower() == "onnxruntime.dll" for source, _ in ort_binaries):
    raise SystemExit("The Windows onnxruntime native DLL is missing; reinstall requirements.")

a = Analysis(
    [str(ROOT / "main.py")],
    pathex=[str(ROOT)],
    binaries=ort_binaries,
    datas=[
        (str(ROOT / "assets" / "icon.ico"), "assets"),
        (str(ROOT / "assets" / "fonts"), "assets/fonts"),
    ]
    + ocr_data
    + copy_metadata("rapidocr_onnxruntime")
    + copy_metadata("onnxruntime"),
    hiddenimports=collect_submodules("paperloom")
    + collect_submodules("rapidocr_onnxruntime")
    # TTFont.getTableModule() imports tables by tag at runtime. This environment
    # has no fontTools hook, so collect only that dynamic family, not all tools.
    + collect_submodules("fontTools.ttLib.tables")
    + ["fontTools.subset", "onnxruntime.capi.onnxruntime_pybind11_state"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["PyQt5", "PyQt6", "PySide2", "tkinter", "pytest"],
    noarchive=False,
    optimize=1,
)

# PyInstaller Qt hooks initially gather all plugins for imported Qt modules.
# The desktop reader needs only Windows widgets and common image decoding.
QT_PLUGINS = {
    "platforms/qwindows.dll",
    "styles/qmodernwindowsstyle.dll",
    "styles/qwindowsvistastyle.dll",
    "imageformats/qjpeg.dll",
    "imageformats/qico.dll",
    "imageformats/qsvg.dll",
}


def required_qt_file(entry):
    name = entry[0].replace("\\", "/").lower()
    # OCR only consumes still images. OpenCV loads its optional FFmpeg video
    # backend dynamically; cv2.pyd has no import dependency on this DLL.
    if name.startswith("cv2/") and Path(name).name.startswith("opencv_videoio_ffmpeg"):
        return False
    if name.startswith("pyside6/"):
        if "/translations/" in name:
            return False
        if "/plugins/" in name:
            return name.split("/plugins/", 1)[1] in QT_PLUGINS
    return True


a.binaries = [entry for entry in a.binaries if required_qt_file(entry)]
a.datas = [entry for entry in a.datas if required_qt_file(entry)]
pyz = PYZ(a.pure)
exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PaperLoom",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=str(ROOT / "assets" / "icon.ico"),
    version=str(ROOT / "scripts" / "version-info.txt"),
    contents_directory="_internal",
)
coll = COLLECT(exe, a.binaries, a.datas, strip=False, upx=False, name="PaperLoom")
