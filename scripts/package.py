"""Collect original license notices, verify frozen assets and create a portable ZIP."""

from __future__ import annotations

import argparse
from importlib import metadata
from pathlib import Path
import json
import os
import re
import shutil
import tempfile
import zipfile


QT_PLUGIN_ALLOWLIST = {
    "platforms/qwindows.dll",
    "styles/qmodernwindowsstyle.dll",
    "styles/qwindowsvistastyle.dll",
    "imageformats/qjpeg.dll",
    "imageformats/qico.dll",
    "imageformats/qsvg.dll",
}


def add_notices(bundle: Path, project: Path) -> None:
    """Preserve upstream license text, not a project-level license decision."""
    for name in ("README.md", "CHANGELOG.md", "THIRD_PARTY_NOTICES.md"):
        source = project / name
        if not source.is_file():
            raise ValueError(f"Missing release document: {source}")
        shutil.copyfile(source, bundle / name)
    destination = bundle / "_internal" / "licenses"
    destination.mkdir(parents=True, exist_ok=True)
    # Build tools and pytest are not shipped; PyInstaller's bootloader is shipped.
    excluded = {"pip", "pytest", "iniconfig", "pluggy", "altgraph", "pefile", "pywin32-ctypes", "pyinstaller-hooks-contrib"}
    records = []
    for distribution in sorted(metadata.distributions(), key=lambda d: d.metadata["Name"].lower()):
        name = distribution.metadata["Name"]
        normalized = re.sub(r"[-_.]+", "-", name.lower())
        if normalized in excluded:
            continue
        component = destination / normalized
        component.mkdir(exist_ok=True)
        files = []
        for entry in distribution.files or []:
            if not any(term in entry.name.lower() for term in ("license", "copying", "notice")):
                continue
            source = Path(distribution.locate_file(entry))
            if not source.is_file() or source.suffix.lower() in {".py", ".pyc", ".pyd", ".dll", ".exe"}:
                continue
            # Keep package/dist-info paths to avoid collisions between distinct notices.
            relative = Path(*[part for part in entry.parts if part not in {"..", "."}])
            target = component / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            files.append(relative.as_posix())
        original_metadata = distribution.read_text("METADATA") or distribution.read_text("PKG-INFO")
        if original_metadata:
            (component / "METADATA.txt").write_text(original_metadata, encoding="utf-8")
        records.append({"name": name, "version": distribution.version, "license": distribution.metadata.get("License-Expression") or distribution.metadata.get("License", ""), "original_notice_files": files})
    supplemental = project / "scripts" / "licenses"
    if supplemental.is_dir():
        shutil.copytree(supplemental, destination / "supplemental", dirs_exist_ok=True)
    font_notices = destination / "noto-serif-cjk-sc"
    font_notices.mkdir(exist_ok=True)
    for name in ("OFL.txt", "README.md"):
        source = project / "assets" / "fonts" / name
        if not source.is_file():
            raise ValueError(f"Missing bundled font notice: {source}")
        shutil.copyfile(source, font_notices / name)
    records.append({"name": "Noto Serif CJK SC", "version": "bundled upstream font", "license": "SIL Open Font License 1.1", "original_notice_files": ["OFL.txt", "README.md"]})
    (destination / "components.json").write_text(json.dumps(records, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Preserved original notices/metadata for {len(records)} installed runtime components, font and bootloader.")


def verify(bundle: Path) -> list[Path]:
    if not bundle.is_dir():
        raise ValueError(f"Bundle directory does not exist: {bundle}")
    files = sorted((path for path in bundle.rglob("*") if path.is_file()), key=lambda p: p.as_posix())
    for path in files:
        if path.is_relative_to(bundle / "data"):
            raise ValueError(f"Portable user data must not ship: {path}")
    names = {path.relative_to(bundle).as_posix().lower(): path for path in files}
    for required in (
        "paperloom.exe", "_internal/assets/icon.ico",
        "_internal/assets/fonts/notoserifcjksc-regular.otf", "_internal/assets/fonts/ofl.txt",
        "readme.md", "changelog.md", "third_party_notices.md", "_internal/licenses/components.json",
    ):
        if required not in names:
            raise ValueError(f"Missing bundle file: {required}")
    models = [name for name in names if name.startswith("_internal/rapidocr_onnxruntime/") and name.endswith(".onnx")]
    for model_kind in ("det", "cls", "rec"):
        if not any(model_kind in Path(name).name for name in models):
            raise ValueError(f"Missing RapidOCR {model_kind} model")
    if not any(name.startswith("_internal/rapidocr_onnxruntime/") and name.endswith("config.yaml") for name in names):
        raise ValueError("Missing RapidOCR config.yaml")
    for required in ("onnxruntime.dll", "onnxruntime_providers_shared.dll"):
        if f"_internal/onnxruntime/capi/{required}" not in names:
            raise ValueError(f"Missing ONNX Runtime native DLL: {required}")
    if not any(name.startswith("_internal/onnxruntime/capi/") and name.endswith(".pyd") for name in names):
        raise ValueError("Missing ONNX Runtime Python native extension")
    plugins = {name.split("/plugins/", 1)[1] for name in names if name.startswith("_internal/pyside6/") and "/plugins/" in name}
    if "platforms/qwindows.dll" not in plugins:
        raise ValueError("Missing Windows Qt platform plugin")
    unexpected = plugins - QT_PLUGIN_ALLOWLIST
    if unexpected:
        raise ValueError(f"Unexpected Qt plugins: {sorted(unexpected)}")
    for name in names:
        parts = Path(name).parts
        if any(part in {"__pycache__", ".pytest_cache", "user-data", "local-only", ".agent-artifacts"} for part in parts):
            raise ValueError(f"Unwanted generated or user data in bundle: {name}")
        if name.endswith((".log", ".pyc")):
            raise ValueError(f"Unwanted temporary file in bundle: {name}")
    print(f"Verified {len(files)} bundle files, {len(models)} OCR models, {len(plugins)} Qt plugins.")
    return files


def archive(bundle: Path, output: Path) -> None:
    files = verify(bundle)
    if not (bundle / "portable.flag").is_file():
        raise ValueError("portable.flag must be next to PaperLoom.exe")
    output.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=output.name + ".", suffix=".tmp", dir=output.parent)
    os.close(descriptor)
    temporary = Path(temporary_name)
    try:
        with zipfile.ZipFile(temporary, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as package:
            for path in files:
                name = f"PaperLoom/{path.relative_to(bundle).as_posix()}"
                info = zipfile.ZipInfo(name, date_time=(2024, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o100644 << 16
                with path.open("rb") as source, package.open(info, "w", force_zip64=True) as target:
                    while block := source.read(1024 * 1024):
                        target.write(block)
        with zipfile.ZipFile(temporary) as package:
            bad_file = package.testzip()
            if bad_file:
                raise ValueError(f"Corrupt archive member: {bad_file}")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)
    print(f"Portable archive: {output}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("verify", "zip", "notices"))
    parser.add_argument("bundle", type=Path)
    parser.add_argument("output", type=Path, nargs="?")
    args = parser.parse_args()
    if args.action == "zip":
        if args.output is None:
            parser.error("zip requires an output path")
        archive(args.bundle, args.output)
    elif args.action == "notices":
        if args.output is None:
            parser.error("notices requires the project root")
        add_notices(args.bundle, args.output)
    else:
        verify(args.bundle)


if __name__ == "__main__":
    main()
