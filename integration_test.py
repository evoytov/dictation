"""Интеграционный тест: хоткей -> (запись) -> распознавание -> вставка в чужое окно.

Микрофон подменяется готовым WAV, чтобы проверить весь код программы целиком
без участия реального железа.
"""

from __future__ import annotations

import ctypes
import importlib.machinery
import importlib.util
import re
import subprocess
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent

spec = importlib.util.spec_from_loader(
    "dictation_app", importlib.machinery.SourceFileLoader("dictation_app", str(ROOT / "dictation.pyw"))
)
app_mod = importlib.util.module_from_spec(spec)
sys.modules["dictation_app"] = app_mod
spec.loader.exec_module(app_mod)

user32 = app_mod.user32


def find_edit(parent_class: str = "Notepad"):
    hwnd = user32.FindWindowW(parent_class, None)
    if not hwnd:
        return None, None
    children: list[int] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)
    def enum_proc(h, _l):
        buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(h, buf, 64)
        if buf.value == "Edit":
            children.append(h)
            return False
        return True

    user32.EnumChildWindows(hwnd, enum_proc, 0)
    return hwnd, (children[0] if children else None)


def read_edit(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(4096)
    user32.SendMessageW(hwnd, 0x000D, 4096, buf)
    return buf.value


def main() -> int:
    app_mod.setup_logging()
    from faster_whisper.audio import decode_audio

    audio = decode_audio(str(ROOT / "test_speech.wav"), sampling_rate=app_mod.TARGET_RATE)
    cfg = app_mod.load_config()
    app = app_mod.DictationApp(cfg)

    # подменяем микрофон готовой записью
    class FakeRecorder:
        device_name = "тестовая запись"

        def start(self):
            return None

        def stop(self):
            return audio

    app.recorder = FakeRecorder()

    proc = subprocess.Popen(["notepad.exe"])
    time.sleep(1.6)
    hwnd, edit = find_edit()
    if not (hwnd and edit):
        print("FAIL: окно Notepad не найдено")
        proc.terminate()
        return 1

    app_mod.focus_window(hwnd)
    time.sleep(0.3)
    for _ in range(6):  # фокус иногда не отдаётся с первого раза
        if user32.GetForegroundWindow() == hwnd:
            break
        app_mod.focus_window(hwnd)
        time.sleep(0.4)
    assert user32.GetForegroundWindow() == hwnd, "Notepad не вышел вперёд"

    # хоткей -> запись
    app._on_hotkey()
    app.pump()
    assert app.state == app.RECORDING, f"после хоткея состояние {app.state}"

    # стоп (как будто сработала тишина) и ожидание распознавания + вставки
    app._stop_recording("silence")
    deadline = time.time() + 60
    while app.state != app.IDLE and time.time() < deadline:
        time.sleep(0.1)

    got = read_edit(edit)
    proc.terminate()
    ok = "проверка диктовки" in got.lower()
    print(f"{'OK  ' if ok else 'FAIL'} текст в Notepad: {got[:100]!r}")

    # --- режим toggle: второе нажатие обязано останавливать запись ---
    cfg2 = dict(cfg, mode="toggle")
    app2 = app_mod.DictationApp(cfg2)
    app2.recorder = FakeRecorder()
    pasted: list[str] = []
    app2._paste = lambda text: pasted.append(text)  # без вставки в чужое окно

    app2._on_hotkey()
    app2.pump()
    started = app2.state == app2.RECORDING
    app2._on_hotkey()
    app2.pump()
    stopped = app2.state != app2.RECORDING
    deadline = time.time() + 60
    while app2.state != app2.IDLE and time.time() < deadline:
        time.sleep(0.1)
    print(f"{'OK  ' if started and stopped else 'FAIL'} toggle: старт по хоткею={started}, стоп по второму нажатию={stopped}")

    # --- длинная запись: пунктуация не должна рассыпаться, повторов быть не должно ---
    long_wav = ROOT / "test_speech_long.wav"
    if not long_wav.exists():
        subprocess.run([sys.executable, str(ROOT / "gen_test_voice.py")], cwd=str(ROOT), check=False)
    ok_long = False
    ok_srt = False
    if long_wav.exists():
        from faster_whisper.audio import decode_audio

        long_audio = decode_audio(str(long_wav), sampling_rate=app_mod.TARGET_RATE)
        tr2 = app_mod.Transcriber(dict(cfg))
        t0 = time.time()
        pieces = tr2.transcribe_detailed(long_audio)
        dt = time.time() - t0
        text = "\n\n".join(p.text for p in pieces if p.text)
        words = re.findall(r"\w+", text.lower())
        marks = re.findall(r"[.,!?;:—-]", text)
        per100 = len(marks) / len(words) * 100 if words else 0.0
        grams: dict[str, int] = {}
        for i in range(max(0, len(words) - 4)):
            grams[" ".join(words[i : i + 5])] = grams.get(" ".join(words[i : i + 5]), 0) + 1
        repeated = [g for g, c in grams.items() if c > 1]
        ok_long = per100 >= 20 and not repeated and len(pieces) > 1
        print(
            f"{'OK  ' if ok_long else 'FAIL'} длинная запись: {len(words)} слов, "
            f"{per100:.1f} знака/100 слов, кусков {len(pieces)}, повторов {len(repeated)}, {dt:.1f} с"
        )
        if repeated:
            print(f"     повтор: {repeated[0][:80]!r}")

        from file_window import build_srt

        srt = build_srt(pieces)
        cues = srt.count("-->")
        has_first = srt.startswith("1\n") and "00:00:00,000 -->" in srt
        has_last = f"\n{len([b for b in srt.split(chr(10) + chr(10)) if b.strip()])}\n" in srt
        ok_srt = cues >= 5 and has_first and has_last
        print(f"{'OK  ' if ok_srt else 'FAIL'} SRT: титров {cues}, нумерация с 1 и до конца: {has_first and has_last}")
        print(f"     первый титр: {srt.splitlines()[:3]}")
    else:
        print("FAIL длинная запись: нет тестового wav")

    return 0 if (ok and started and stopped and ok_long and ok_srt) else 1


if __name__ == "__main__":
    sys.exit(main())
