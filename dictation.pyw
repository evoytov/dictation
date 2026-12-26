"""Диктовка в любое окно Windows — faster-whisper + глобальный хоткей.

Хоткей стартует запись, запись останавливается по тишине или повторным хоткеем,
распознанный текст вставляется в активное окно. Настройки — config.json рядом.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as w
import json
import logging
import os
import queue
import sys
import threading
import time
from dataclasses import dataclass
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

import numpy as np

FROZEN = bool(getattr(sys, "frozen", False))  # запущено как собранный exe (PyInstaller)
ROOT = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
CONFIG_PATH = ROOT / "config.json"
LOG_PATH = ROOT / "dictation.log"

TARGET_RATE = 16000
DEFAULTS: dict[str, Any] = {
    "model_path": "",          # пусто -> автопоиск в кеше Hugging Face
    "model_hub_name": "large-v3",
    "device": "cuda",          # cuda | cpu
    "compute_type": "float16",  # float16 для GPU, int8 для CPU
    "language": "ru",
    "initial_prompt": (
        "Диктовка для работы с рекламой и моушен-дизайном. "
        "Термины: Hermes, Nous Research, After Effects, кейфрейм, композиция, "
        "слой, маска, wiggle, таймлайн, рендер, превью, кроп, альфа-канал."
    ),
    "hotkey": "ctrl+alt+space",
    "mode": "auto",            # auto = стоп по тишине | toggle = повторное нажатие
    "silence_ms": 900,         # сколько тишины считать концом фразы (режим auto)
    "min_seconds": 0.4,        # короче — отбрасываем как случайное нажатие
    "max_seconds": 120,
    "no_speech_timeout": 12,   # если за это время не заговорил — отмена
    "vad": True,
    "beam_size": 5,
    "chunk_seconds": 25,       # длинные записи режем на куски — иначе пунктуация «рассыпается»
    "paste_method": "clipboard",  # clipboard | typing
    "paste_delay_ms": 80,
    "beep": True,
    "input_device": "",        # часть имени микрофона; пусто = автовыбор
    "models_dir": "",          # своя папка с моделями (HF_HOME); пусто = стандартный кеш
    "file_language": "",       # язык для файлов; пусто = как language
    "file_save_txt": True,
    "file_save_srt": True,
    "context_menu": True,     # пункт «Расшифровать в текст» в правом клике проводника
    "unload_after_idle_seconds": 600,
    "autostart": False,
}

log = logging.getLogger("dictation")
_EXTRA_MODEL_ROOT: Path | None = None


@dataclass
class Piece:
    """Кусок расшифровки с таймкодами (для SRT и для склейки абзацев)."""

    start: float
    end: float
    text: str
    segments: list[tuple[float, float, str]]

# ctranslate2 грузит cublas64_12.dll лениво, уже во время распознавания. Если DLL нет
# в PATH (а он есть только у Hermes), падает «Library cublas64_12.dll is not found».
# Поэтому держим их рядом с программой и добавляем в путь поиска процесса.
_CUDA_DIR = ROOT / "cuda"


def _setup_cuda_dlls() -> bool:
    if not _CUDA_DIR.is_dir():
        return False
    added = False
    try:
        os.add_dll_directory(str(_CUDA_DIR))
        added = True
    except Exception as exc:  # noqa: BLE001
        log.warning("каталог cuda не добавлен в поиск DLL: %s", exc)
    path_parts = os.environ.get("PATH", "").split(os.pathsep)
    if str(_CUDA_DIR) not in path_parts:
        os.environ["PATH"] = str(_CUDA_DIR) + os.pathsep + os.environ.get("PATH", "")
        added = True
    return added


# --------------------------------------------------------------------------- #
#  Конфиг
# --------------------------------------------------------------------------- #
def load_config() -> dict[str, Any]:
    cfg = dict(DEFAULTS)
    need_save = not CONFIG_PATH.exists()
    if CONFIG_PATH.exists():
        try:
            raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg.update({k: v for k, v in raw.items() if k in DEFAULTS})
                if set(raw) != set(DEFAULTS):  # появились/пропали ключи — допишем файл
                    need_save = True
        except Exception as exc:  # noqa: BLE001
            log.error("config.json не прочитан (%s), беру настройки по умолчанию", exc)
            need_save = True
    if need_save:
        save_config(cfg)
    set_models_dir(str(cfg.get("models_dir") or ""))
    return cfg


def save_config(cfg: dict[str, Any]) -> None:
    try:
        CONFIG_PATH.write_text(
            json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
        )
    except Exception as exc:  # noqa: BLE001
        log.error("config.json не записан: %s", exc)


# --------------------------------------------------------------------------- #
#  Поиск модели в кеше Hugging Face
# --------------------------------------------------------------------------- #
def _cache_roots() -> list[Path]:
    roots: list[Path] = []
    if _EXTRA_MODEL_ROOT is not None:
        roots.append(_EXTRA_MODEL_ROOT)
    for key in ("HF_HOME", "HUGGINGFACE_HUB_CACHE", "TRANSFORMERS_CACHE"):
        val = os.environ.get(key)
        if val:
            roots.append(Path(val))
    roots.append(Path.home() / ".cache" / "huggingface")
    roots.append(Path.home() / ".cache" / "huggingface" / "hub")
    return roots


def set_models_dir(path_str: str) -> None:
    """Своя папка с моделями из настроек (пустая строка — стандартный кеш)."""
    global _EXTRA_MODEL_ROOT
    text = (path_str or "").strip().strip('"')
    _EXTRA_MODEL_ROOT = Path(text) if text else None
    try:
        is_dir = _EXTRA_MODEL_ROOT is not None and _EXTRA_MODEL_ROOT.is_dir()
    except OSError as exc:
        log.warning("папка моделей %s недоступна: %s", _EXTRA_MODEL_ROOT, exc)
        return
    if is_dir:
        os.environ["HF_HOME"] = str(_EXTRA_MODEL_ROOT)
        log.info("папка моделей: %s", _EXTRA_MODEL_ROOT)


DOWNLOADABLE_MODELS = ("large-v3", "small", "base", "medium")


def download_model(name: str) -> Path:
    """Скачивает модель faster-whisper из Hugging Face в папку моделей (или стандартный кеш)."""
    from huggingface_hub import snapshot_download

    repo = f"Systran/faster-whisper-{name}"
    cache_dir = str(_EXTRA_MODEL_ROOT) if _EXTRA_MODEL_ROOT is not None else None
    log.info("скачиваю модель %s (cache_dir=%s)", repo, cache_dir or "по умолчанию")
    path = snapshot_download(repo_id=repo, cache_dir=cache_dir, allow_patterns=["*.json", "*.txt", "*.bin"])
    log.info("модель скачана: %s", path)
    return Path(path)


def available_models() -> list[tuple[str, Path, int]]:
    """Модели faster-whisper в кеше HF: (имя, папка снапшота, размер model.bin).

    Любой сбой доступа к папке (WinError 448 на чужом junction, нет прав и т.п.)
    пропускается — программа не должна падать из-за одного недоступного пути кеша.
    """
    found: dict[str, Path] = {}
    for root in _cache_roots():
        for hub in (root, root / "hub"):
            try:
                if not hub.is_dir():
                    continue
                dirs = list(hub.glob("models--Systran--faster-whisper-*"))
            except OSError as exc:  # noqa: PERF203
                log.debug("кеш моделей %s пропущен: %s", hub, exc)
                continue
            for d in dirs:
                name = d.name.replace("models--Systran--faster-whisper-", "")
                snaps = d / "snapshots"
                try:
                    if not snaps.is_dir():
                        continue
                    snap_iter = list(snaps.iterdir())
                except OSError as exc:
                    log.debug("снапшоты %s пропущены: %s", snaps, exc)
                    continue
                for snap in snap_iter:
                    blob = snap / "model.bin"
                    try:
                        if not blob.is_file():
                            continue
                        prev = found.get(name)
                        if prev is None or blob.stat().st_mtime > (prev / "model.bin").stat().st_mtime:
                            found[name] = snap
                    except OSError as exc:
                        log.debug("файл модели %s пропущен: %s", blob, exc)
                        continue
    out: list[tuple[str, Path, int]] = []
    for name, path in found.items():
        try:
            size = (path / "model.bin").stat().st_size
        except OSError:
            continue
        out.append((name, path, size))
    return sorted(out, key=lambda item: item[2])


def resolve_model_path(cfg: dict[str, Any]) -> Path | None:
    """Ищет папку модели: сначала model_path из конфига, потом кеш HF по имени."""
    configured = cfg.get("model_path") or ""
    if configured:
        p = Path(configured)
        try:
            has_model = (p / "model.bin").is_file()
        except OSError:
            has_model = False
        if has_model:
            return p
        log.warning("model_path в конфиге не найден: %s — ищу в кеше", configured)

    models = {name: path for name, path, _size in available_models()}
    name = str(cfg.get("model_hub_name") or "large-v3")
    if name in models:
        return models[name]
    for key, path in models.items():  # «large-v3-1017» → large-v3 и подобное
        if key in name or name in key:
            log.info("модель '%s' заменена на найденную '%s'", name, key)
            return path
    return None


# --------------------------------------------------------------------------- #
#  Win32: буфер обмена, SendInput, хоткей
# --------------------------------------------------------------------------- #
user32 = ctypes.WinDLL("user32", use_last_error=True)
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004
INPUT_KEYBOARD = 1
VK_CONTROL = 0x11
VK_RETURN = 0x0D
WM_HOTKEY = 0x0312
MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_WIN, MOD_NOREPEAT = 0x1, 0x2, 0x4, 0x8, 0x4000

user32.OpenClipboard.argtypes = [w.HWND]
user32.OpenClipboard.restype = w.BOOL
user32.CloseClipboard.restype = w.BOOL
user32.EmptyClipboard.restype = w.BOOL
user32.GetClipboardData.argtypes = [w.UINT]
user32.GetClipboardData.restype = w.HANDLE
user32.SetClipboardData.argtypes = [w.UINT, w.HANDLE]
user32.SetClipboardData.restype = w.HANDLE
kernel32.GlobalAlloc.argtypes = [w.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = w.HGLOBAL
kernel32.GlobalLock.argtypes = [w.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [w.HGLOBAL]
kernel32.GlobalFree.argtypes = [w.HGLOBAL]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", w.WORD),
        ("wScan", w.WORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", w.LONG),
        ("dy", w.LONG),
        ("mouseData", w.DWORD),
        ("dwFlags", w.DWORD),
        ("time", w.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", w.DWORD), ("wParamL", w.WORD), ("wParamH", w.WORD)]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("ki", KEYBDINPUT), ("mi", MOUSEINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", w.DWORD), ("u", _INPUTUNION)]


def _send_inputs(inputs: list[INPUT]) -> None:
    arr = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise OSError(f"SendInput: отправлено {sent} из {len(inputs)}")


def _key_event(vk: int = 0, scan: int = 0, flags: int = 0) -> INPUT:
    item = INPUT()
    item.type = INPUT_KEYBOARD
    item.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags, time=0, dwExtraInfo=None)
    return item


def clipboard_get_text() -> str | None:
    for _ in range(5):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.02)
    else:
        return None
    try:
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return None
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return None
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def clipboard_set_text(text: str) -> bool:
    data = text.encode("utf-16-le") + b"\x00\x00"
    for _ in range(10):
        if user32.OpenClipboard(None):
            break
        time.sleep(0.05)
    else:
        log.error("не удалось открыть буфер обмена")
        return False
    handle = None
    try:
        user32.EmptyClipboard()
        handle = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not handle:
            return False
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return False
        try:
            ctypes.memmove(ptr, data, len(data))
        finally:
            kernel32.GlobalUnlock(handle)
        if not user32.SetClipboardData(CF_UNICODETEXT, handle):
            return False
        return True
    finally:
        if handle and not user32.GetClipboardData(CF_UNICODETEXT):
            kernel32.GlobalFree(handle)
        user32.CloseClipboard()


def clipboard_formats() -> list[int]:
    """Список форматов, которые сейчас есть в буфере обмена."""
    if not user32.OpenClipboard(None):
        return []
    try:
        out: list[int] = []
        fmt = 0
        while True:
            fmt = user32.EnumClipboardFormats(fmt)
            if not fmt:
                break
            out.append(fmt)
        return out
    finally:
        user32.CloseClipboard()


def clipboard_clear() -> bool:
    if not user32.OpenClipboard(None):
        return False
    try:
        return bool(user32.EmptyClipboard())
    finally:
        user32.CloseClipboard()


def paste_text_clipboard(text: str, delay_ms: int = 80) -> bool:
    """Вставляет текст через буфер и возвращает буфер в прежнее состояние.

    Возвращает False, если в буфере лежит что-то кроме текста (картинка, файлы):
    такой буфер мы не трогаем — вызывающий код должен вставить текст посимвольно.
    """
    formats = clipboard_formats()
    if formats and CF_UNICODETEXT not in formats:
        return False

    previous = clipboard_get_text()
    if not clipboard_set_text(text):
        raise RuntimeError("текст не попал в буфер обмена")
    time.sleep(delay_ms / 1000.0)
    _send_inputs(
        [
            _key_event(vk=VK_CONTROL),
            _key_event(vk=0x56),  # V
            _key_event(vk=0x56, flags=KEYEVENTF_KEYUP),
            _key_event(vk=VK_CONTROL, flags=KEYEVENTF_KEYUP),
        ]
    )
    time.sleep(0.15)
    # Возвращаем буфер как было. Если текста не было — очищаем, иначе наш текст
    # остался бы висеть в буфере (пользователь видит «откуда это скопировалось?»).
    if previous is not None:
        if not clipboard_set_text(previous):
            log.warning("буфер обмена не удалось вернуть к прежнему тексту")
    elif not clipboard_clear():
        log.warning("буфер обмена не удалось очистить после вставки")
    return True


def type_text_unicode(text: str) -> None:
    """Печатает текст посимвольно, не трогая буфер обмена."""
    for ch in text:
        if ch == "\n":
            _send_inputs([_key_event(vk=VK_RETURN), _key_event(vk=VK_RETURN, flags=KEYEVENTF_KEYUP)])
        else:
            _send_inputs(
                [
                    _key_event(scan=ord(ch), flags=KEYEVENTF_UNICODE),
                    _key_event(scan=ord(ch), flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
                ]
            )


def focus_window(hwnd: int) -> bool:
    """Выводит окно вперёд, обходя блокировку SetForegroundWindow."""
    if not hwnd or not user32.IsWindow(hwnd):
        return False
    if user32.GetForegroundWindow() == hwnd:
        return True

    current_tid = kernel32.GetCurrentThreadId()

    def _attach_and_activate() -> bool:
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        foreground = user32.GetForegroundWindow()
        fg_tid = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        target_tid = user32.GetWindowThreadProcessId(hwnd, None)
        attached: list[int] = []
        for tid in (fg_tid, target_tid):
            if tid and tid != current_tid and tid not in attached:
                if user32.AttachThreadInput(current_tid, tid, True):
                    attached.append(tid)
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SetFocus(hwnd)
        finally:
            for tid in attached:
                user32.AttachThreadInput(current_tid, tid, False)
        time.sleep(0.15)
        return user32.GetForegroundWindow() == hwnd

    for attempt in range(3):
        try:
            if _attach_and_activate():
                return True
            # Alt-тап снимает блокировку фокуса, но включает строку меню — гасим её Esc
            _send_inputs([_key_event(vk=0x12), _key_event(vk=0x12, flags=KEYEVENTF_KEYUP)])
            time.sleep(0.05)
            activated = _attach_and_activate()
            _send_inputs([_key_event(vk=0x1B), _key_event(vk=0x1B, flags=KEYEVENTF_KEYUP)])
            time.sleep(0.1)
            if activated or user32.GetForegroundWindow() == hwnd:
                return True
            user32.SwitchToThisWindow(hwnd, True)
            time.sleep(0.2 + 0.1 * attempt)
            if user32.GetForegroundWindow() == hwnd:
                return True
        except Exception as exc:  # noqa: BLE001
            log.debug("focus_window, попытка %s: %s", attempt + 1, exc)
    return user32.GetForegroundWindow() == hwnd


def _message_box(title: str, text: str, flags: int = 0x40) -> None:
    """Окно сообщения поверх всех окон (0x40 — иконка информации, 0x10000 — на передний план)."""
    log.info("%s: %s", title, text.replace("\n", " "))
    try:
        user32.MessageBoxW(None, text, title, flags | 0x00010000)
    except Exception as exc:  # noqa: BLE001
        log.error("окно сообщения не показано: %s", exc)


HOTKEY_KEYS = {
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "insert": 0x2D,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
    "`": 0xC0, "-": 0xBD, "=": 0xBB, ";": 0xBA,
    "a": 0x41, "b": 0x42, "c": 0x43, "d": 0x44, "e": 0x45, "f": 0x46, "g": 0x47,
    "h": 0x48, "i": 0x49, "j": 0x4A, "k": 0x4B, "l": 0x4C, "m": 0x4D, "n": 0x4E,
    "o": 0x4F, "p": 0x50, "q": 0x51, "r": 0x52, "s": 0x53, "t": 0x54, "u": 0x55,
    "v": 0x56, "w": 0x57, "x": 0x58, "y": 0x59, "z": 0x5A,
    "0": 0x30, "1": 0x31, "2": 0x32, "3": 0x33, "4": 0x34,
    "5": 0x35, "6": 0x36, "7": 0x37, "8": 0x38, "9": 0x39,
}


def parse_hotkey(spec: str) -> tuple[int, int]:
    mods = 0
    vk = 0
    for part in [p.strip().lower() for p in spec.split("+") if p.strip()]:
        if part in ("ctrl", "control"):
            mods |= MOD_CONTROL
        elif part == "alt":
            mods |= MOD_ALT
        elif part == "shift":
            mods |= MOD_SHIFT
        elif part in ("win", "super"):
            mods |= MOD_WIN
        elif part in HOTKEY_KEYS:
            vk = HOTKEY_KEYS[part]
        elif len(part) == 1:
            vk = ord(part.upper())
        else:
            raise ValueError(f"неизвестная клавиша в hotkey: {part}")
    if not vk:
        raise ValueError("в hotkey нет основной клавиши")
    return mods | MOD_NOREPEAT, vk


class HotkeyListener:
    """RegisterHotKey в отдельном потоке с собственным циклом сообщений."""

    def __init__(self, spec: str, on_fire):
        self.spec = spec
        self.on_fire = on_fire
        self.registered = threading.Event()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self.ok = False

    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, name="hotkey", daemon=True)
        self._thread.start()
        self.registered.wait(timeout=3)
        return self.ok

    def _run(self) -> None:
        try:
            mods, vk = parse_hotkey(self.spec)
        except Exception as exc:  # noqa: BLE001
            log.error("хоткей не разобран: %s", exc)
            self.registered.set()
            return
        self._thread_id = kernel32.GetCurrentThreadId()
        if not user32.RegisterHotKey(None, 1, mods, vk):
            err = ctypes.get_last_error()
            log.error("RegisterHotKey не сработал (ошибка %s) — клавиши заняты другой программой", err)
            self.registered.set()
            return
        self.ok = True
        log.info("хоткей %s зарегистрирован", self.spec)
        self.registered.set()
        msg = w.MSG()
        try:
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                if msg.message == WM_HOTKEY:
                    try:
                        self.on_fire()
                    except Exception as exc:  # noqa: BLE001
                        log.exception("ошибка обработчика хоткея: %s", exc)
        finally:
            user32.UnregisterHotKey(None, 1)

    def stop(self, timeout: float = 2.0) -> None:
        """Снимает регистрацию и дожидается завершения потока (для смены хоткея)."""
        tid = self._thread_id
        if tid:
            try:
                user32.PostThreadMessageW(tid, 0x0012, 0, 0)  # WM_QUIT
            except Exception:  # noqa: BLE001
                pass
        if self._thread is not None:
            self._thread.join(timeout)
        self.ok = False


# --------------------------------------------------------------------------- #
#  Запись с микрофона
# --------------------------------------------------------------------------- #
class Recorder:
    def __init__(self, cfg: dict[str, Any], on_auto_stop):
        self.cfg = cfg
        self.on_auto_stop = on_auto_stop
        self._chunks: list[np.ndarray] = []
        self._stream = None
        self._rate = TARGET_RATE
        self._channels = 1
        self._started = 0.0
        self._last_speech = 0.0
        self._speech_seen = False
        self._noise = 0.0
        self._peak = 0.0
        self._calibrated = 0
        self._calib_rms: list[float] = []
        self._lock = threading.Lock()
        self.cancelled = False
        self._stopping = False
        self.device_name = "не выбрано"

    def start(self) -> None:
        import sounddevice as sd

        self._chunks = []
        self.cancelled = False
        self._speech_seen = False
        self._calibrated = 0
        self._calib_rms = []
        self._stopping = False
        self._noise = 0.0
        self._peak = 0.0
        self._started = time.time()
        self._last_speech = self._started
        self._stream = None
        self.device_name = ""

        last_exc: Exception | None = None
        for idx, rate, channels, api, name in self._candidates(sd):
            blocksize = max(160, int(rate * 0.03))
            for extra in (None, sd.WasapiSettings(auto_convert=True) if api == "Windows WASAPI" else None):
                try:
                    stream = sd.InputStream(
                        device=idx,
                        samplerate=rate,
                        channels=channels,
                        dtype="float32",
                        blocksize=blocksize,
                        callback=self._callback,
                        extra_settings=extra,
                    )
                    stream.start()
                    self._stream = stream
                    self._rate = rate
                    self._channels = channels
                    self.device_name = f"{name} [{api}]"
                    log.info("запись: %s, %s Гц, %s кан.", self.device_name, rate, channels)
                    return
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
        raise RuntimeError(f"ни одно устройство ввода не открылось: {last_exc}") from last_exc

    def _candidates(self, sd):  # noqa: ANN001
        """Устройства ввода: сначала совпадение с input_device, затем WASAPI/DS, без MME-маппера."""
        api_names = {i: h["name"] for i, h in enumerate(sd.query_hostapis())}
        priority = {"Windows WASAPI": 0, "Windows DirectSound": 1, "MME": 2, "Windows WDM-KS": 3}
        want = str(self.cfg.get("input_device") or "").strip().lower()
        rows = []
        for idx, dev in enumerate(sd.query_devices()):
            if dev["max_input_channels"] < 1:
                continue
            name = str(dev["name"])
            if "Sound Mapper" in name or name.startswith("Первичный драйвер"):
                continue
            api = api_names.get(dev["hostapi"], "?")
            match = 0 if (want and want in name.lower()) else 1
            rows.append((match, priority.get(api, 9), idx, dev, api, name))
        rows.sort(key=lambda r: (r[0], r[1]))
        if want:
            matched = [r for r in rows if r[0] == 0]
            if matched:
                rows = matched
            else:
                log.warning("input_device '%s' не найдено среди устройств ввода — беру автовыбор", want)

        out, seen = [], set()
        for _, _, idx, dev, api, name in rows:
            base = int(dev["default_samplerate"] or 48000)
            for rate in (base, 48000, 44100, 16000):
                for ch in (1, 2):
                    if ch > int(dev["max_input_channels"]):
                        continue
                    key = (idx, rate, ch)
                    if key in seen:
                        continue
                    seen.add(key)
                    out.append((idx, rate, ch, api, name))
                    if len(out) >= 12:
                        return out
        return out

    def _callback(self, indata, frames, time_info, status) -> None:  # noqa: ANN001, ARG002
        if status:
            log.debug("статус аудио: %s", status)
        block = indata.copy()
        rms = float(np.sqrt(np.mean(np.square(block))) if block.size else 0.0)
        now = time.time()
        with self._lock:
            self._chunks.append(block)
        cfg = self.cfg

        if self._calibrated < 16:  # ~0.5 с калибровки фона
            # первые блоки после открытия устройства часто содержат щелчок — их не учитываем
            if self._calibrated >= 3:
                self._calib_rms.append(rms)
            self._calibrated += 1
            if self._calibrated >= 16:
                self._noise = float(np.median(self._calib_rms)) if self._calib_rms else rms
                log.info("фон микрофона: %.5f (медиана %s блоков)", self._noise, len(self._calib_rms))
            return

        # фон медленно подтягивается вниз на тихих блоках, чтобы не «залипнуть» на шуме
        if rms < self._noise:
            self._noise = 0.8 * self._noise + 0.2 * rms

        # потолок 0.06 нужен для «горячих» микрофонов: без него шум 0.45 даёт порог 1.35
        threshold = min(max(self._noise * 3.0, 0.002), 0.06)
        if rms > threshold:
            self._speech_seen = True
            self._last_speech = now
            self._peak = max(self._peak, rms)

        if self._stopping:
            return

        elapsed = now - self._started
        mode = str(cfg.get("mode") or "auto")
        reason = None
        if elapsed > float(cfg["max_seconds"]):
            reason, note = "max", f"предел {cfg['max_seconds']} с"
        elif mode == "auto" and self._speech_seen and (
            now - self._last_speech
        ) * 1000 >= float(cfg["silence_ms"]):
            reason, note = "silence", f"тишина {cfg['silence_ms']} мс"
        elif mode == "auto" and not self._speech_seen and elapsed > float(cfg["no_speech_timeout"]):
            reason, note = "nospeech", f"речи нет {cfg['no_speech_timeout']} с"
        if reason:
            self._stopping = True
            log.info("стоп: %s (режим %s)", note, mode)
            self.on_auto_stop(reason)

    def stop(self) -> np.ndarray | None:
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            except Exception as exc:  # noqa: BLE001
                log.error("не stop закрытия потока: %s", exc)
            self._stream = None
        with self._lock:
            chunks = self._chunks
            self._chunks = []
        if not chunks:
            return None
        audio = np.concatenate(chunks, axis=0)
        if audio.ndim > 1:
            audio = audio.mean(axis=1)
        log.info(
            "уровни: фон=%.5f, пик=%.5f, речь %s",
            self._noise, self._peak, "была" if self._speech_seen else "НЕ распознана как речь",
        )
        if len(audio) / self._rate < float(self.cfg["min_seconds"]):
            log.info("слишком короткая запись: %.2f с", len(audio) / self._rate)
            return None
        return resample(audio, self._rate, TARGET_RATE)


def resample(audio: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    if src_rate == dst_rate or audio.size == 0:
        return audio.astype(np.float32)
    new_len = int(round(len(audio) * dst_rate / src_rate))
    if new_len <= 1:
        return audio.astype(np.float32)
    x_old = np.linspace(0.0, 1.0, num=len(audio), endpoint=False)
    x_new = np.linspace(0.0, 1.0, num=new_len, endpoint=False)
    return np.interp(x_new, x_old, audio).astype(np.float32)


# --------------------------------------------------------------------------- #
#  Распознавание
# --------------------------------------------------------------------------- #
class Transcriber:
    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self._model = None
        self._effective: tuple[str, str] | None = None
        self._lock = threading.Lock()
        self._run_lock = threading.Lock()  # модель не любит два decode одновременно
        self._last_used = 0.0

    @property
    def loaded(self) -> bool:
        return self._model is not None

    @property
    def effective_device(self) -> tuple[str, str] | None:
        return self._effective

    def _load(self):
        _setup_cuda_dlls()
        from faster_whisper import WhisperModel

        path = resolve_model_path(self.cfg)
        if path is None:
            raise FileNotFoundError(
                "модель faster-whisper не найдена ни в model_path, ни в кеше Hugging Face"
            )
        attempts = [(self.cfg["device"], self.cfg["compute_type"])]
        text = str(self.cfg["compute_type"])
        for dev, ct in (("cuda", "float16"), ("cpu", "int8")):
            if (dev, ct) not in attempts:
                attempts.append((dev, ct))
        last_exc: Exception | None = None
        for dev, ct in attempts:
            try:
                t0 = time.time()
                model = WhisperModel(str(path), device=dev, compute_type=ct, local_files_only=True)
                log.info("модель загружена: %s / %s за %.1f с", dev, ct, time.time() - t0)
                self._model = model
                self._effective = (dev, ct)
                return model
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                log.warning("модель не поднялась на %s/%s: %s", dev, ct, exc)
        raise RuntimeError(f"модель не загрузилась: {last_exc}") from last_exc

    def ensure_loaded(self):
        with self._lock:
            if self._model is None:
                self._load()
            self._last_used = time.time()
            return self._model

    def unload(self) -> None:
        with self._lock:
            if self._model is not None:
                self._model = None
                self._effective = None
                log.info("модель выгружена по простою")

    def switch_model(self, name: str) -> None:
        """Меняет модель на другую из кеша и сбрасывает загруженную."""
        with self._lock:
            self._model = None
            self._effective = None
        self.cfg["model_path"] = ""
        self.cfg["model_hub_name"] = name
        log.info("выбрана модель %s", name)

    @property
    def model_name(self) -> str:
        return str(self.cfg.get("model_hub_name") or "?")

    def in_progress(self) -> bool:
        return self._run_lock.locked()

    def transcribe(self, audio: np.ndarray) -> str:
        pieces = self._run_with_fallback(lambda: self._transcribe_pieces(audio))
        return " ".join(p.text for p in pieces if p.text).strip()

    def transcribe_detailed(
        self,
        audio: np.ndarray,
        progress=None,
        cancel=None,
        language: str | None = None,
    ) -> list[Piece]:
        """Как transcribe(), но возвращает куски с таймкодами и умеет прогресс/отмену."""
        return self._run_with_fallback(
            lambda: self._transcribe_pieces(audio, progress, cancel, language)
        )

    def _run_with_fallback(self, fn):
        try:
            return fn()
        except RuntimeError as exc:
            text = str(exc).lower()
            fallback = ("cublas" in text or "cudnn" in text or "cuda" in text) and (
                self._effective is None or self._effective[0] == "cuda"
            )
            if not fallback:
                raise
            # GPU-библиотеки не поднялись уже во время работы — уходим на CPU и пробуем ещё раз
            log.warning("GPU не работает (%s) — переключаюсь на CPU/int8", exc)
            with self._lock:
                self._model = None
                self._effective = None
            self.cfg["device"] = "cpu"
            self.cfg["compute_type"] = "int8"
            return fn()

    def _cut_points(self, audio: np.ndarray, step_s: float) -> list[int]:
        """Точки разреза: ищем самый длинный участок тишины в окне 0,6–1,35 от шага.

        Разрез посреди слова заставляет модель «додумывать» начало фразы, а разрез
        посреди предложения рвёт текст неправильной точкой. Длинная пауза — это почти
        всегда конец фразы, поэтому берём середину самого длинного тихого участка.
        """
        step = int(step_s * TARGET_RATE)
        win = int(TARGET_RATE * 0.05)  # 50 мс
        cuts: list[int] = []
        pos = 0
        while pos + step < len(audio):
            lo = pos + int(step * 0.6)
            hi = min(pos + int(step * 1.35), len(audio))
            segment = audio[lo:hi]
            blocks = len(segment) // win
            cut = pos + step
            if blocks >= 4:
                rms = (segment[: blocks * win].reshape(blocks, win) ** 2).mean(axis=1)
                floor = float(np.median(rms))
                quiet = rms < floor * 0.35
                best_len, best_end, run = 0, None, 0
                for i, is_quiet in enumerate(quiet):
                    run = run + 1 if is_quiet else 0
                    if run > best_len:
                        best_len, best_end = run, i + 1
                if best_end is not None and best_len >= 3:  # ≥150 мс тишины
                    cut = lo + (best_end - best_len // 2) * win
                else:
                    cut = lo + int(rms.argmin()) * win + win // 2
            cut = max(cut, pos + step // 2)
            cuts.append(cut)
            pos = cut
        cuts.append(len(audio))
        return cuts

    def _transcribe_pieces(
        self,
        audio: np.ndarray,
        progress=None,
        cancel=None,
        language: str | None = None,
    ) -> list[Piece]:
        model = self.ensure_loaded()
        chunk = float(self.cfg.get("chunk_seconds") or 0)
        base_prompt = self.cfg.get("initial_prompt") or None

        def make_piece(segs, offset: float = 0.0) -> Piece | None:
            if not segs:
                return None
            shifted = [(s + offset, e + offset, t) for s, e, t in segs]
            return Piece(
                start=shifted[0][0],
                end=shifted[-1][1],
                text=" ".join(t for _, _, t in shifted).strip(),
                segments=shifted,
            )

        if chunk <= 0 or len(audio) <= int(chunk * TARGET_RATE):
            piece = make_piece(self._decode_piece_segments(model, audio, base_prompt, language))
            if progress:
                progress(1.0)
            return [piece] if piece else []

        # Длинную запись режем по паузам: whisper подаёт initial_prompt только в первое
        # окно, поэтому дальше пунктуация «рассыпается» и текст идёт одной кашей.
        bounds = [0, *self._cut_points(audio, chunk)]
        spans = [(a, b) for a, b in zip(bounds, bounds[1:]) if b - a >= TARGET_RATE // 2]
        pieces: list[Piece] = []
        for index, (a, b) in enumerate(spans):
            if cancel is not None and cancel.is_set():
                log.info("расшифровка отменена на куске %s из %s", index + 1, len(spans))
                break
            piece = make_piece(
                self._decode_piece_segments(model, audio[a:b], base_prompt, language),
                a / TARGET_RATE,
            )
            if piece:
                pieces.append(piece)
            if progress:
                progress((index + 1) / len(spans))
        with self._lock:
            self._last_used = time.time()
        return pieces

    def _decode_piece_segments(
        self,
        model,
        audio: np.ndarray,
        prompt: str | None,
        language: str | None = None,
    ) -> list[tuple[float, float, str]]:
        lang = language if language is not None else self.cfg["language"]
        if lang in ("", "auto"):
            lang = None
        with self._run_lock:
            segments, _info = model.transcribe(
                audio,
                language=lang,
                beam_size=int(self.cfg["beam_size"]),
                vad_filter=bool(self.cfg["vad"]),
                vad_parameters={"min_silence_duration_ms": 300},
                condition_on_previous_text=False,
                initial_prompt=prompt or None,
                no_speech_threshold=0.6,
            )
            out = [(float(seg.start), float(seg.end), seg.text.strip()) for seg in segments]
        with self._lock:
            self._last_used = time.time()
        return [(s, e, t) for s, e, t in out if t]


# --------------------------------------------------------------------------- #
#  Приложение
# --------------------------------------------------------------------------- #
class DictationApp:
    IDLE, RECORDING, BUSY = "idle", "recording", "busy"

    def __init__(self, cfg: dict[str, Any]):
        self.cfg = cfg
        self.state = self.IDLE
        self.transcriber = Transcriber(cfg)
        self.recorder = Recorder(cfg, on_auto_stop=self._auto_stop)
        self.hotkey = HotkeyListener(cfg["hotkey"], on_fire=self._on_hotkey)
        self._events: queue.Queue[str] = queue.Queue()
        self._icon = None
        self._threads: list[threading.Thread] = []
        self._target_hwnd: int = 0
        self.log = log
        self.tk_root = None
        self.window = None
        self._ui_queue: queue.Queue[tuple[str, Any]] = queue.Queue()
        self._requests_dir = ROOT / "requests"
        self.pending_files: list[str] = []
        self._context_menu_checked = bool(cfg.get("context_menu"))
        self.root = ROOT
        self.log_path = LOG_PATH

    def validate_hotkey(self, spec: str) -> tuple[bool, str]:
        try:
            parse_hotkey(spec)
            return True, ""
        except Exception as exc:  # noqa: BLE001
            return False, str(exc)

    # --- вспомогательное для окна файлов ---------------------------------- #
    def model_names(self) -> list[str]:
        return [name for name, _path, _size in available_models()]

    def persist_config(self) -> None:
        save_config(self.cfg)

    def open_window(self, tab: str = "dictation", paths: list[str] | None = None) -> None:
        """Открывает главное окно на нужной вкладке (только из главного потока Tk).

        tab: transcribe | dictation | models | text | system. paths — файлы для вкладки «Расшифровка».
        """
        from settings_window import MainWindow

        window = self.window
        if window is not None:
            try:
                window.top.winfo_exists()
            except Exception:  # noqa: BLE001
                self.window = None
                window = None
        if window is None:
            self.window = MainWindow(self, tab=tab, paths=paths)
        else:
            window.focus()
            window.select_tab(tab)
            if paths:
                window.file_panel.add_files(paths)

    def open_settings(self) -> None:
        self.open_window("dictation")

    def open_file_window(self, paths: list[str] | None = None, auto: bool = False) -> None:
        self.open_window("transcribe", paths)

    # --- обратные вызовы -------------------------------------------------- #
    def _on_hotkey(self) -> None:
        self._events.put("hotkey")

    def _auto_stop(self, reason: str) -> None:
        self._events.put("auto_stop:" + reason)

    def _beep(self, freq: int, ms: int = 70) -> None:
        if not self.cfg.get("beep"):
            return
        try:
            import winsound

            winsound.Beep(freq, ms)
        except Exception:  # noqa: BLE001
            pass

    # --- состояния --------------------------------------------------------- #
    def _start_recording(self) -> None:
        if self.state != self.IDLE:
            return
        try:
            if not self.transcriber.loaded:
                threading.Thread(target=self._preload, name="preload", daemon=True).start()
            self._target_hwnd = user32.GetForegroundWindow()
            self.recorder.start()
            self.state = self.RECORDING
            self._beep(880)
            self._update_icon()
            log.info("запись начата (режим %s)", self.cfg["mode"])
        except Exception as exc:  # noqa: BLE001
            log.exception("не удалось начать запись: %s", exc)
            self.state = self.IDLE
            self._update_icon()

    def _stop_recording(self, reason: str = "hotkey") -> None:
        if self.state != self.RECORDING:
            return
        self.state = self.BUSY
        self._beep(560)
        self._update_icon()
        audio = self.recorder.stop()
        if audio is None:
            self.state = self.IDLE
            self._update_icon()
            return
        if reason == "nospeech":
            self._beep(300, 120)
        threading.Thread(
            target=self._finish, args=(audio, reason), name="transcribe", daemon=True
        ).start()

    def _preload(self) -> None:
        try:
            self.transcriber.ensure_loaded()
            self._update_icon()
        except Exception as exc:  # noqa: BLE001
            log.error("предзагрузка модели не удалась: %s", exc)

    def _finish(self, audio: np.ndarray, reason: str) -> None:
        try:
            t0 = time.time()
            text = self.transcriber.transcribe(audio)
            dur = len(audio) / TARGET_RATE
            log.info(
                "распознано за %.2f с (аудио %.1f с, причина стопа: %s): %r",
                time.time() - t0, dur, reason, text[:200],
            )
            if text:
                self._paste_target(text)
            else:
                log.info("пустой результат распознавания")
        except Exception as exc:  # noqa: BLE001
            log.exception("ошибка распознавания: %s", exc)
            self._beep(300, 150)
        finally:
            self.state = self.IDLE
            self._update_icon()

    def _paste_target(self, text: str) -> None:
        """Возвращает фокус окну, где нажали хоткей, и вставляет текст."""
        if self._target_hwnd:
            if focus_window(self._target_hwnd):
                log.info("фокус возвращён в окно %s", self._target_hwnd)
            else:
                log.warning("фокус в окно %s не вернулся — вставляю в активное", self._target_hwnd)
        self._paste(text)

    def _paste(self, text: str) -> None:
        method = self.cfg.get("paste_method", "clipboard")
        try:
            if method == "typing":
                type_text_unicode(text)
                used = "typing"
            else:
                used = "clipboard"
                if not paste_text_clipboard(text, int(self.cfg["paste_delay_ms"])):
                    log.info("в буфере лежит не текст — вставляю печатью, буфер не трогаю")
                    type_text_unicode(text)
                    used = "typing (буфер занят)"
            log.info("вставлено через %s: %r", used, text[:120])
        except Exception as exc:  # noqa: BLE001
            log.error("вставка не удалась (%s): %s", method, exc)
            # вторая попытка другим способом
            try:
                if method == "typing":
                    paste_text_clipboard(text, int(self.cfg["paste_delay_ms"]))
                else:
                    type_text_unicode(text)
                log.info("вставка удалась со второй попытки")
            except Exception as exc2:  # noqa: BLE001
                log.exception("вставка не удалась вообще: %s", exc2)
                self._beep(300, 200)

    # --- цикл событий ------------------------------------------------------ #
    def pump(self) -> None:
        while True:
            try:
                event = self._events.get_nowait()
            except queue.Empty:
                return
            if event == "hotkey":
                if self.state == self.IDLE:
                    self._start_recording()
                elif self.state == self.RECORDING:
                    if self.cfg["mode"] == "toggle":
                        self._stop_recording("hotkey")
                elif self.state == self.BUSY:
                    log.info("ещё распознаю предыдущую фразу — нажатие пропущено")
            elif event.startswith("auto_stop:"):
                if self.state == self.RECORDING:
                    self._stop_recording(event.split(":", 1)[1])

    # --- трей -------------------------------------------------------------- #
    def check_microphone(self) -> None:
        """Записывает 3 секунды и показывает уровень микрофона в окне сообщения."""

        def worker() -> None:
            import numpy as np

            try:
                cfg = dict(self.cfg)
                cfg["min_seconds"] = 0.1
                rec = Recorder(cfg, on_auto_stop=lambda reason: None)
                self._beep(880, 60)
                rec.start()
                time.sleep(3.0)
                audio = rec.stop()
                self._beep(560, 60)
            except Exception as exc:  # noqa: BLE001
                log.error("проверка микрофона не удалась: %s", exc)
                _message_box("Микрофон", f"Не удалось открыть микрофон:\n\n{exc}", 0x30)
                return
            if audio is None:
                _message_box("Микрофон", "Запись не получилась — данных нет.", 0x30)
                return
            peak = float(np.abs(audio).max())
            rms = float(np.sqrt(np.mean(audio**2)))
            db = 20 * np.log10(max(peak, 1e-9))
            if peak < 0.002:
                verdict = (
                    "Уровень очень низкий — программа тебя не услышит.\n\n"
                    "Проверь:\n"
                    "• выбран ли нужный микрофон как устройство ввода в Windows\n"
                    "• не стоит ли он на «Выкл.» и не на нуле ли громкость\n"
                    "• не отсоединён ли разъём"
                )
            elif peak < 0.02:
                verdict = "Уровень тихий, но рабочий. Если фразы теряются — прибавь громкость микрофона."
            else:
                verdict = "Уровень в норме."
            log.info("проверка микрофона: %s, пик %.5f (%.1f дБ), rms %.5f", rec.device_name, peak, db, rms)
            _message_box(
                "Проверка микрофона",
                f"Устройство: {rec.device_name}\nПик: {peak:.4f} ({db:.0f} дБ)\nСредний: {rms:.4f}\n\n{verdict}",
                0x40,
            )

        threading.Thread(target=worker, name="miccheck", daemon=True).start()

    def list_input_devices(self) -> None:
        """Показывает все устройства ввода — чтобы знать, что вписать в input_device."""
        try:
            import sounddevice as sd

            api_names = {i: h["name"] for i, h in enumerate(sd.query_hostapis())}
            lines = []
            for idx, dev in enumerate(sd.query_devices()):
                if dev["max_input_channels"] < 1:
                    continue
                lines.append(
                    f"{idx}: {dev['name']} [{api_names.get(dev['hostapi'], '?')}] "
                    f"{int(dev['default_samplerate'])} Гц"
                )
            active = self.recorder.device_name or "ещё не записывали"
            _message_box(
                "Устройства ввода",
                "Доступные микрофоны:\n\n"
                + "\n".join(lines)
                + f"\n\nСейчас используется: {active}\n\n"
                + "Чтобы закрепить нужное устройство, впиши часть его имени\n"
                + 'в config.json в поле "input_device" и перезапусти программу.',
            )
        except Exception as exc:  # noqa: BLE001
            log.error("список устройств не получен: %s", exc)

    def _icon_image(self, color: str):
        from PIL import Image, ImageDraw

        size = 64
        img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
        draw = ImageDraw.Draw(img)
        draw.ellipse((6, 6, size - 6, size - 6), fill=color, outline=(20, 20, 20), width=3)
        draw.ellipse((24, 14, 40, 34), fill=(255, 255, 255))
        draw.rectangle((29, 32, 35, 42), fill=(255, 255, 255))
        draw.line((20, 46, 44, 46), fill=(255, 255, 255), width=3)
        return img

    def _update_icon(self) -> None:
        if self._icon is None:
            return
        colors = {self.IDLE: "#3ba55d", self.RECORDING: "#e5484d", self.BUSY: "#f5a623"}
        try:
            self._icon.icon = self._icon_image(colors.get(self.state, "#888888"))
            dev = self.transcriber.effective_device
            model = self.transcriber.model_name
            state_ru = {self.IDLE: "готова", self.RECORDING: "запись", self.BUSY: "распознаю"}[self.state]
            self._icon.title = (
                f"Диктовка — {state_ru}"
                + (f" ({dev[0]}/{dev[1]}, {model[:14]})" if dev else f" ({model[:14]})")
            )
        except Exception as exc:  # noqa: BLE001
            log.debug("иконка не обновилась: %s", exc)

    def set_mode(self, mode: str) -> None:
        self.cfg["mode"] = mode
        save_config(self.cfg)
        log.info("режим переключён: %s", mode)
        self._update_icon()

    def set_model(self, name: str):
        """Готовит действие «переключить модель» для меню трея."""

        def _apply() -> None:
            if self.state != self.IDLE:
                log.info("переключение модели отложено: идёт запись или распознавание")
                self._beep(300, 120)
                return
            if name == self.cfg.get("model_hub_name"):
                return
            log.info("переключаю модель: %s → %s", self.cfg.get("model_hub_name"), name)
            self.transcriber.switch_model(name)
            save_config(self.cfg)
            self._update_icon()
            threading.Thread(target=self._preload, name="preload", daemon=True).start()

        return _apply

    def model_menu_items(self):
        import pystray

        items = []
        for name, _path, size in available_models():
            label = f"{name} — {size / 1024 / 1024:.0f} МБ"
            items.append(
                pystray.MenuItem(
                    label,
                    self.set_model(name),
                    checked=lambda item, n=name: self.cfg.get("model_hub_name") == n,
                    radio=True,
                )
            )
        if not items:
            items.append(pystray.MenuItem("модели не найдены", None, enabled=False))
        return items

    def toggle_autostart(self) -> None:
        self.cfg["autostart"] = not self.cfg.get("autostart")
        apply_autostart(self.cfg["autostart"])
        save_config(self.cfg)

    def quit(self) -> None:
        log.info("выход")
        try:
            if self.state == self.RECORDING:
                self.recorder.stop()
        finally:
            if self.window is not None:
                try:
                    self.window.close()
                except Exception:  # noqa: BLE001
                    pass
            if self._icon is not None:
                try:
                    self._icon.stop()
                except Exception:  # noqa: BLE001
                    pass
            if self.tk_root is not None:
                try:
                    self.tk_root.after(0, self.tk_root.destroy)
                except Exception:  # noqa: BLE001
                    pass

    def build_menu(self):
        import pystray

        mode_auto = pystray.MenuItem(
            "Стоп по тишине",
            lambda: self.set_mode("auto"),
            checked=lambda item: self.cfg["mode"] == "auto",
            radio=True,
        )
        mode_toggle = pystray.MenuItem(
            "Стоп по второму нажатию",
            lambda: self.set_mode("toggle"),
            checked=lambda item: self.cfg["mode"] == "toggle",
            radio=True,
        )
        return pystray.Menu(
            pystray.MenuItem(
                "Настройки…",
                lambda: self._ui_queue.put(("open_settings", None)),
                default=True,
            ),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem(f"Хоткей: {self.cfg['hotkey']}", None, enabled=False),
            pystray.MenuItem("Модель распознавания", pystray.Menu(*self.model_menu_items())),
            pystray.MenuItem("Расшифровать файл…", lambda: self._ui_queue.put(("open_files", None))),
            pystray.Menu.SEPARATOR,
            mode_auto,
            mode_toggle,
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Проверить микрофон (3 с)", lambda: self.check_microphone()),
            pystray.MenuItem("Список устройств ввода", lambda: self.list_input_devices()),
            pystray.MenuItem(
                "Автозапуск с Windows",
                lambda: self.toggle_autostart(),
                checked=lambda item: bool(self.cfg.get("autostart")),
            ),
            pystray.MenuItem(
                "Пункт в меню проводника",
                lambda: self.toggle_context_menu(),
                checked=lambda item: bool(self.cfg.get("context_menu")),
            ),
            pystray.MenuItem("Открыть папку программы", lambda: os.startfile(ROOT)),
            pystray.MenuItem("Открыть лог", lambda: os.startfile(LOG_PATH)),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Выход", lambda: self.quit()),
        )

    def run(self) -> None:
        import pystray

        self.tk_root = _make_tk_root()
        self.tk_root.withdraw()
        self.tk_root.title("Диктовка")

        self._icon = pystray.Icon(
            "dictation", self._icon_image("#3ba55d"), "Диктовка", menu=self.build_menu()
        )
        threading.Thread(target=self._pump_loop, name="pump", daemon=True).start()

        ready = threading.Event()

        def setup(icon):
            icon.visible = True
            log.info("иконка в трее показана: %s", icon.visible)
            if self.hotkey.start():
                self._events.put("hotkey_ready")
                self._beep(1000, 60)
            else:
                self._beep(300, 300)
            self._update_icon()
            threading.Thread(target=self._idle_watch, name="idle", daemon=True).start()
            ready.set()

        def tray_main() -> None:
            try:
                self._icon.run(setup=setup)
            except Exception as exc:  # noqa: BLE001
                log.exception("трей упал: %s", exc)
                ready.set()

        threading.Thread(target=tray_main, name="tray", daemon=True).start()
        if not ready.wait(15):
            log.warning("трей не поднялся за 15 с — продолжаю без иконки")

        if self.pending_files:
            files = list(self.pending_files)
            self.pending_files.clear()
            self._ui_queue.put(("open_files", files))
        elif not available_models():
            # чистый компьютер: моделей нет — сразу показываем вкладку «Модель» с кнопкой «Скачать»
            log.warning("модели не найдены — открываю вкладку «Модель»")
            self._ui_queue.put(("open_models", None))

        self.tk_root.after(120, self._drain_ui)
        self.tk_root.mainloop()

    def _drain_ui(self) -> None:
        """Главный поток Tk: открывает окно файлов по командам из других потоков."""
        try:
            while True:
                action, payload = self._ui_queue.get_nowait()
                if action == "open_files":
                    paths = list(payload) if payload else None
                    self.open_window("transcribe", paths)
                elif action == "open_settings":
                    self.open_window("dictation")
                elif action == "open_models":
                    self.open_window("models")
        except queue.Empty:
            pass
        self._check_requests()
        try:
            self.tk_root.after(150, self._drain_ui)
        except Exception:  # noqa: BLE001
            pass

    def _check_requests(self) -> None:
        """Заявки от второго экземпляра (правый клик в проводнике) — файлы в requests\\req_*.txt."""
        if not self._requests_dir.is_dir():
            return
        for request in sorted(self._requests_dir.glob("req_*.txt")):
            try:
                target = request.read_text(encoding="utf-8").strip()
                request.unlink(missing_ok=True)
            except Exception:  # noqa: BLE001
                continue
            if target:
                log.info("заявка из проводника: %s", target)
                self.open_file_window([target], auto=True)

    def toggle_context_menu(self) -> None:
        enabled = not bool(self.cfg.get("context_menu"))
        self.cfg["context_menu"] = enabled
        count = install_context_menu(enabled)
        save_config(self.cfg)
        log.info("пункт в меню проводника: %s (%s расширений)", "вкл" if enabled else "выкл", count)

    def restart_hotkey(self) -> bool:
        """Перерегистрирует хоткей с новыми клавишами."""
        try:
            self.hotkey.stop()
        except Exception as exc:  # noqa: BLE001
            log.warning("старый хоткей не остановился: %s", exc)
        time.sleep(0.25)
        self.hotkey = HotkeyListener(self.cfg["hotkey"], on_fire=self._on_hotkey)
        ok = self.hotkey.start()
        log.info("хоткей %s: %s", self.cfg["hotkey"], "работает" if ok else "не зарегистрирован")
        return ok

    def apply_settings(self, values: dict[str, Any]) -> dict[str, Any]:
        """Применяет настройки из окна: пишет конфиг и перестраивает то, что требует."""
        old = dict(self.cfg)
        self.cfg.update(values)

        dir_changed = str(old.get("models_dir") or "") != str(self.cfg.get("models_dir") or "")
        if dir_changed:
            set_models_dir(str(self.cfg.get("models_dir") or ""))
        if dir_changed or str(old.get("model_hub_name")) != str(self.cfg.get("model_hub_name")):
            self.transcriber.switch_model(str(self.cfg.get("model_hub_name") or "large-v3"))
        if (str(old.get("device")) != str(self.cfg.get("device")) or
                str(old.get("compute_type")) != str(self.cfg.get("compute_type"))):
            self.transcriber.unload()

        if str(old.get("hotkey")) != str(self.cfg.get("hotkey")):
            self.restart_hotkey()

        if bool(old.get("autostart")) != bool(self.cfg.get("autostart")):
            apply_autostart(bool(self.cfg.get("autostart")))
        if bool(old.get("context_menu")) != bool(self.cfg.get("context_menu")):
            install_context_menu(bool(self.cfg.get("context_menu")))

        save_config(self.cfg)
        self._update_icon()
        log.info("настройки сохранены")
        return self.cfg

    def _pump_loop(self) -> None:
        while True:
            time.sleep(0.05)
            try:
                self.pump()
            except Exception as exc:  # noqa: BLE001
                log.exception("сбой в цикле событий: %s", exc)

    def _idle_watch(self) -> None:
        while True:
            time.sleep(30)
            limit = float(self.cfg.get("unload_after_idle_seconds") or 0)
            last = getattr(self.transcriber, "_last_used", 0.0)
            if limit > 0 and self.transcriber.loaded and time.time() - last > limit:
                if self.state == self.IDLE:
                    self.transcriber.unload()
                    self._update_icon()


# --------------------------------------------------------------------------- #
#  Автозапуск
# --------------------------------------------------------------------------- #
STARTUP_DIR = (
    Path(os.environ.get("APPDATA", ""))
    / "Microsoft"
    / "Windows"
    / "Start Menu"
    / "Programs"
    / "Startup"
)
SHORTCUT_NAME = "Диктовка.lnk"
PYTHONW = Path(sys.executable) if FROZEN else ROOT / ".venv" / "Scripts" / "pythonw.exe"
_SCRIPT_ARG = "" if FROZEN else f'"{ROOT / "dictation.pyw"}"'


def apply_autostart(enabled: bool) -> None:
    link = STARTUP_DIR / SHORTCUT_NAME
    try:
        if enabled:
            import pythoncom  # noqa: F401
            from win32com.client import Dispatch

            shell = Dispatch("WScript.Shell")
            shortcut = shell.CreateShortCut(str(link))
            shortcut.Targetpath = str(PYTHONW)
            shortcut.Arguments = _SCRIPT_ARG
            shortcut.WorkingDirectory = str(ROOT)
            shortcut.IconLocation = str(PYTHONW)
            shortcut.save()
            log.info("автозапуск включён: %s", link)
        else:
            if link.exists():
                link.unlink()
            log.info("автозапуск выключен")
    except Exception as exc:  # noqa: BLE001
        log.error("автозапуск не изменился (%s). Установите pywin32: pip install pywin32", exc)


# --------------------------------------------------------------------------- #
#  Запуск
# --------------------------------------------------------------------------- #
def setup_logging() -> None:
    handler = RotatingFileHandler(LOG_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(handler)
    if sys.stderr is not None:
        stream = logging.StreamHandler()
        stream.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
        root.addHandler(stream)


def single_instance() -> bool:
    handle = kernel32.CreateMutexW(None, False, "Local\\DictationHotkeyMutex")
    if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return False
    globals()["_MUTEX"] = handle
    return True


def _make_tk_root():
    """Tk-корень: CustomTkinter + drag&drop (если tkinterdnd2 установлен)."""
    import customtkinter as ctk

    try:
        import theme

        theme.setup()
    except Exception as exc:  # noqa: BLE001
        log.info("тема не применена: %s", exc)

    try:
        from tkinterdnd2 import TkinterDnD

        class _Root(ctk.CTk, TkinterDnD.DnDWrapper):
            def __init__(self):  # noqa: D107
                super().__init__()
                self.TkdndVersion = TkinterDnD._require(self)

        return _Root()
    except Exception as exc:  # noqa: BLE001
        log.info("drag&drop недоступен (%s) — окно откроется без перетаскивания", exc)
        return ctk.CTk()


CONTEXT_EXTENSIONS = (
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v",
)
CONTEXT_KEY = "HermesDictation"
CONTEXT_TITLE = "Расшифровать в текст (Диктовка)"


def install_context_menu(enable: bool) -> int:
    """Ставит или снимает пункт в правом клике проводника (HKCU, без админа)."""
    import winreg

    count = 0
    command = f'"{PYTHONW}" ' + (f'{_SCRIPT_ARG} ' if _SCRIPT_ARG else "") + '--transcribe "%1"'
    for ext in CONTEXT_EXTENSIONS:
        base = rf"Software\Classes\SystemFileAssociations\{ext}\shell\{CONTEXT_KEY}"
        try:
            if enable:
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base) as key:
                    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, CONTEXT_TITLE)
                    winreg.SetValueEx(key, "Icon", 0, winreg.REG_SZ, str(PYTHONW))
                with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base + r"\command") as key:
                    winreg.SetValueEx(key, "", 0, winreg.REG_SZ, command)
                count += 1
            else:
                for path in (base + r"\command", base):
                    try:
                        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, path)
                    except FileNotFoundError:
                        pass
                count += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("пункт проводника для %s: %s", ext, exc)
    return count


def _fatal_message(text: str) -> None:
    """Понятное окно вместо трейсбека PyInstaller, если что-то упало на старте."""
    try:
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, text, "Диктовка — ошибка", 0x10)
    except Exception:  # noqa: BLE001
        pass


def main(argv: list[str] | None = None) -> int:
    """Любая необработанная ошибка пишется в лог и показывается сообщением, а не трейсбеком."""
    try:
        return _main_impl(argv)
    except Exception as exc:  # noqa: BLE001
        try:
            log.exception("необработанная ошибка")
        except Exception:  # noqa: BLE001
            pass
        _fatal_message(
            f"Диктовка не смогла запуститься:\n{type(exc).__name__}: {exc}\n\n"
            f"Подробности в файле {LOG_PATH}"
        )
        return 1


def _main_impl(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    files: list[str] = []
    if "--transcribe" in args:
        index = args.index("--transcribe")
        files = [a for a in args[index + 1 :] if a and not a.startswith("--")]
    setup_logging()
    if not single_instance():
        if files:
            try:
                requests = ROOT / "requests"
                requests.mkdir(exist_ok=True)
                for path in files:
                    target = requests / f"req_{int(time.time() * 1000)}_{os.getpid()}.txt"
                    target.write_text(path, encoding="utf-8")
                log.info("файлы переданы работающему экземпляру: %s", files)
            except Exception as exc:  # noqa: BLE001
                log.error("не удалось передать файлы работающему экземпляру: %s", exc)
        log.warning("программа уже запущена")
        return 0
    cfg = load_config()
    log.info("=== старт, режим %s, хоткей %s ===", cfg["mode"], cfg["hotkey"])
    # синхронизируем пункт в правом клике проводника с настройкой (и с путём к ЭТОМУ exe):
    # после установки/переноса он должен указывать на установленную копию
    if cfg.get("context_menu"):
        try:
            install_context_menu(True)
        except Exception as exc:  # noqa: BLE001
            log.warning("пункт проводника не обновлён: %s", exc)
    app = DictationApp(cfg)
    app.pending_files = files
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
