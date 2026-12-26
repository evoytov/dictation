"""Сборка «Диктовки» в exe через PyInstaller (папка dist/Dictation).

Запуск: .venv\\Scripts\\python.exe build_exe.py
Результат: dist\\Dictation\\Dictation.exe + служебные папки + cuda\\ (копируется отдельно).
"""

from __future__ import annotations

import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ENTRY = ROOT / "build_entry.py"
DIST = ROOT / "dist"
WORK = ROOT / "build"
NAME = "Dictation"

COLLECT_ALL = ["customtkinter", "ctranslate2", "sounddevice", "av", "pystray", "tkinterdnd2"]
COLLECT_DATA = ["faster_whisper"]
HIDDEN = ["settings_window", "file_window", "theme"]


def main() -> int:
    if ENTRY.exists():
        ENTRY.unlink()
    shutil.copyfile(ROOT / "dictation.pyw", ENTRY)

    args = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--windowed",
        "--name", NAME,
        "--distpath", str(DIST),
        "--workpath", str(WORK),
        "--specpath", str(WORK),
    ]
    icon = ROOT / "dictation.ico"
    if icon.exists():
        args += ["--icon", str(icon)]
    for package in COLLECT_ALL:
        args += ["--collect-all", package]
    for package in COLLECT_DATA:
        args += ["--collect-data", package]
    for module in HIDDEN:
        args += ["--hidden-import", module]
    args.append(str(ENTRY))

    started = time.time()
    print("сборка...")
    result = subprocess.run(args, cwd=str(ROOT))
    ENTRY.unlink(missing_ok=True)
    if result.returncode != 0:
        print("PyInstaller вернул ошибку", result.returncode)
        return result.returncode

    target = DIST / NAME
    # рядом с exe должна лежать папка cuda с cublas (иначе GPU не поднимется, уйдёт на CPU)
    cuda_src = ROOT / "cuda"
    cuda_dst = target / "cuda"
    if cuda_src.is_dir() and not cuda_dst.exists():
        print("копирую cuda\\ (~737 МБ)...")
        shutil.copytree(cuda_src, cuda_dst, ignore=shutil.ignore_patterns("*.off"))

    total = sum(p.stat().st_size for p in target.rglob("*") if p.is_file())
    print(f"готово за {time.time() - started:.0f} с: {target}  ({total / 1024 / 1024:.0f} МБ)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
