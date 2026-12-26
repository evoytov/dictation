"""Самопроверка диктовки: модель, распознавание, буфер, вставка, хоткей, микрофон."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import importlib.machinery
import importlib.util
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def load_app():
    spec = importlib.util.spec_from_loader(
        "dictation_app", importlib.machinery.SourceFileLoader("dictation_app", str(ROOT / "dictation.pyw"))
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["dictation_app"] = module
    spec.loader.exec_module(module)
    return module


app = load_app()
user32 = app.user32
kernel32 = app.kernel32

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    results.append((name, ok, detail))
    print(f"[{'OK  ' if ok else 'FAIL'}] {name}{(' — ' + detail) if detail else ''}")


# ---------------------------------------------------------------- 1. модель
cfg = app.load_config()
path = app.resolve_model_path(cfg)
check("модель найдена в кеше", path is not None, str(path))

tr = app.Transcriber(cfg)
t0 = time.time()
tr.ensure_loaded()
load_s = time.time() - t0
dev = tr.effective_device
check("модель загружена", tr.loaded, f"{dev[0]}/{dev[1]} за {load_s:.1f} с")

# ---------------------------------------------------- 2. распознавание файла
wav = ROOT / "test_speech.wav"
if wav.exists():
    from faster_whisper.audio import decode_audio

    audio = decode_audio(str(wav), sampling_rate=app.TARGET_RATE)
    t0 = time.time()
    text = tr.transcribe(audio)
    dt = time.time() - t0
    ok = "диктовк" in text.lower() and "hermes" in text.lower()
    check(
        "распознавание тестовой фразы",
        ok,
        f"{len(audio) / app.TARGET_RATE:.1f} с аудио за {dt:.2f} с -> {text[:110]!r}",
    )

# ------------------------------------------------------- 3. буфер обмена
original = app.clipboard_get_text()
marker = "проверка буфера 123"
ok = app.clipboard_set_text(marker) and app.clipboard_get_text() == marker
check("запись в буфер обмена", ok)
if original is not None:
    app.clipboard_set_text(original)

# ------------------------------------------- 4. вставка в реальное окно
def find_notepad_edit():
    hwnd = user32.FindWindowW("Notepad", None)
    if not hwnd:
        return None, None
    child = []

    @ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    def enum_proc(h, _l):
        buf = ctypes.create_unicode_buffer(64)
        user32.GetClassNameW(h, buf, 64)
        if buf.value == "Edit":
            child.append(h)
            return False
        return True

    user32.EnumChildWindows(hwnd, enum_proc, 0)
    return hwnd, (child[0] if child else None)


def read_edit(hwnd: int) -> str:
    buf = ctypes.create_unicode_buffer(2048)
    user32.SendMessageW(hwnd, 0x000D, 2048, buf)  # WM_GETTEXT
    return buf.value


def force_foreground(hwnd: int) -> None:
    app.focus_window(hwnd)
    time.sleep(0.3)


proc = subprocess.Popen(["notepad.exe"])
time.sleep(1.6)
hwnd, edit = find_notepad_edit()
if hwnd and edit:
    force_foreground(hwnd)
    foreground_ok = user32.GetForegroundWindow() == hwnd
    check("окно Notepad выведено вперёд", foreground_ok)
    payload = "диктовка вставляет текст"
    try:
        app.paste_text_clipboard(payload, 80)
        time.sleep(0.5)
        got = read_edit(edit)
        check("вставка Ctrl+V в Notepad", payload in got, f"в окне: {got[:60]!r}")

        # --- гигиена буфера: после вставки не должно оставаться нашего текста ---
        app.clipboard_clear()
        ok_clip = app.paste_text_clipboard("текст диктовки", 60)
        time.sleep(0.3)
        left = app.clipboard_formats()
        check(
            "после вставки буфер не заполнен нашим текстом",
            ok_clip and not left,
            f"форматы после: {left or 'пусто'}",
        )

        app.clipboard_set_text("прежний текст пользователя")
        app.paste_text_clipboard("текст диктовки", 60)
        time.sleep(0.3)
        restored = app.clipboard_get_text()
        check(
            "прежний текст в буфере восстановлен",
            restored == "прежний текст пользователя",
            f"в буфере: {restored!r}",
        )
    except Exception as exc:  # noqa: BLE001
        check("вставка Ctrl+V в Notepad", False, f"исключение: {exc}")
else:
    check("окно Notepad найдено", False, f"hwnd={hwnd} edit={edit}")
try:
    proc.terminate()
except Exception:  # noqa: BLE001
    pass

# ---------------------------------------------------------- 5. хоткей
hk = app.HotkeyListener(cfg["hotkey"], on_fire=lambda: None)
ok = hk.start()
check(
    "глобальный хоткей регистрируется",
    ok,
    cfg["hotkey"] if ok else "клавиши заняты другой программой",
)
if hk._thread_id:
    user32.PostThreadMessageW(hk._thread_id, 0x0012, 0, 0)  # WM_QUIT

# --------------------------------------------------------- 6. микрофон
try:
    import sounddevice as sd
    import numpy as np

    info = sd.query_devices(kind="input")
    rec = app.Recorder(cfg, on_auto_stop=lambda reason: None)
    rec.start()
    time.sleep(2.0)
    audio = rec.stop()
    if audio is None:
        # 2 с короче min_seconds? нет, но проверим сырые данные напрямую
        check("микрофон пишет звук", False, "recorder.stop() вернул None")
    else:
        rms = float(np.sqrt(np.mean(np.square(audio))))
        check(
            "микрофон пишет звук",
            rms > 1e-5,
            f"{info['name']} @ {rec._rate} Гц, RMS={rms:.5f}, {len(audio) / app.TARGET_RATE:.1f} с",
        )
except Exception as exc:  # noqa: BLE001
    check("микрофон пишет звук", False, f"{type(exc).__name__}: {exc}")

# ------------------------------------- 7. авто-стоп только в режиме «по тишине»
try:
    base = dict(cfg)
    base["min_seconds"] = 0.1
    base["silence_ms"] = 200
    base["no_speech_timeout"] = 1

    fired: list[str] = []
    cfg_toggle = dict(base, mode="toggle")
    rec_t = app.Recorder(cfg_toggle, on_auto_stop=lambda r: fired.append(r))
    rec_t.start()
    time.sleep(3.0)
    rec_t.stop()
    check("режим toggle: тишина не останавливает запись", not fired, f"срабатываний: {fired or 'нет'}")

    fired.clear()
    cfg_auto = dict(base, mode="auto")
    rec_a = app.Recorder(cfg_auto, on_auto_stop=lambda r: fired.append(r))
    rec_a.start()
    deadline = time.time() + 6.0  # устройство иногда отдаёт первые блоки с задержкой
    while not fired and time.time() < deadline:
        time.sleep(0.1)
    rec_a.stop()
    check("режим auto: тишина останавливает запись", bool(fired), f"срабатываний: {fired or 'нет'}")
except Exception as exc:  # noqa: BLE001
    check("проверка режимов", False, f"{type(exc).__name__}: {exc}")

# -------------------------------- возвращаем пользователю его буфер обмена
try:
    if original is not None:
        app.clipboard_set_text(original)
    else:
        app.clipboard_clear()
    print("[    ] буфер обмена возвращён в исходное состояние")
except Exception as exc:  # noqa: BLE001
    print(f"[    ] буфер не восстановлен: {exc}")

# ---------------------------------------------------------------- итог
print("\n--- итог ---")
failed = [r for r in results if not r[1]]
print(f"пройдено {len(results) - len(failed)} из {len(results)}")
sys.exit(1 if failed else 0)
