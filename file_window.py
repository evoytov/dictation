"""Панель «Расшифровка файлов» для главного окна: drag&drop, очередь, прогресс, результат.

Раньше это было отдельное окно; теперь — вкладка главного окна «Диктовки»
(один экран на программу). Логика та же.
"""

from __future__ import annotations

import queue
import re
import threading
import time
from pathlib import Path

import customtkinter as ctk
import tkinter as tk

import theme
from theme import (
    ACCENT, ACCENT_DIM, ACCENT_HOVER, BG, BG2, BG3, BORDER, DANGER, MUTED, OK, TEXT,
)

try:
    from tkinterdnd2 import DND_FILES
except Exception:  # noqa: BLE001
    DND_FILES = None

MEDIA_EXTENSIONS = (
    ".mp3", ".wav", ".m4a", ".aac", ".ogg", ".opus", ".flac", ".wma",
    ".mp4", ".mkv", ".mov", ".avi", ".webm", ".m4v",
)
LANGUAGES = {"русский": "ru", "авто (определить)": "auto", "английский": "en"}
DARK_TEXT = "#04202a"


# --------------------------------------------------------------------------- #
#  SRT и имена файлов
# --------------------------------------------------------------------------- #
def srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(seconds * 1000)))
    hours, rest = divmod(total_ms, 3_600_000)
    minutes, rest = divmod(rest, 60_000)
    secs, ms = divmod(rest, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def _split_cue(start: float, end: float, text: str, max_chars: int = 90) -> list[tuple[float, float, str]]:
    """Длинный сегмент whisper режет на короткие титры по предложениям."""
    text = text.strip()
    if not text:
        return []
    if len(text) <= max_chars or end <= start:
        return [(start, end, text)]
    sentences = [s.strip() for s in re.split(r"(?<=[.!?…])\s+", text) if s.strip()]
    if len(sentences) < 2:
        return [(start, end, text)]
    groups: list[str] = []
    current = ""
    for sentence in sentences:
        if current and len(current) + 1 + len(sentence) > max_chars:
            groups.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        groups.append(current)
    total_chars = sum(len(g) for g in groups) or 1
    span = end - start
    cues: list[tuple[float, float, str]] = []
    cursor = start
    for group in groups:
        share = span * len(group) / total_chars
        cues.append((cursor, cursor + share, group))
        cursor += share
    return cues


def build_srt(pieces) -> str:
    """pieces — список dict/Piece с полем segments: [(start, end, text), …]."""
    lines: list[str] = []
    index = 1
    for piece in pieces:
        segments = piece["segments"] if isinstance(piece, dict) else piece.segments
        for start, end, text in segments:
            for cue_start, cue_end, cue_text in _split_cue(start, end, text):
                lines.append(str(index))
                lines.append(f"{srt_time(cue_start)} --> {srt_time(cue_end)}")
                lines.append(cue_text)
                lines.append("")
                index += 1
    return "\n".join(lines)


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    counter = 2
    while True:
        candidate = path.with_name(f"{path.stem} ({counter}){path.suffix}")
        if not candidate.exists():
            return candidate
        counter += 1


# --------------------------------------------------------------------------- #
#  Панель (вкладка главного окна)
# --------------------------------------------------------------------------- #
class FilePanel:
    def __init__(self, parent, app):
        self.parent = parent
        self.app = app
        self.root = app.tk_root
        self.dnd = bool(getattr(self.root, "TkdndVersion", None)) and DND_FILES is not None
        self.files: list[Path] = []
        self.cancel_event = threading.Event()
        self.ui: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.last_folder: Path | None = None
        self.busy = False
        self._build()

    # --- сборка интерфейса ------------------------------------------------ #
    def _build(self) -> None:
        self.parent.grid_columnconfigure(0, weight=1)
        self.parent.grid_rowconfigure(3, weight=1)

        # 1) зона перетаскивания
        self.drop = ctk.CTkFrame(
            self.parent, fg_color=BG, border_color=ACCENT_DIM, border_width=2, corner_radius=16, height=104
        )
        self.drop.grid(row=0, column=0, sticky="ew", padx=10, pady=(10, 6))
        self.drop.grid_propagate(False)
        self.drop.grid_columnconfigure(0, weight=1)

        icon = ctk.CTkLabel(self.drop, text="⬇", font=theme.font(26, True), text_color=ACCENT)
        icon.grid(row=0, column=0, pady=(8, 0))
        if self.dnd:
            hint = "Перетащи сюда аудио или видео · mp3, wav, m4a, ogg, flac, mp4, mkv"
            sub = "или нажми, чтобы выбрать файлы"
        else:
            hint = "Нажми, чтобы выбрать аудио или видео файлы"
            sub = "mp3, wav, m4a, ogg, flac, mp4, mkv"
        title = ctk.CTkLabel(self.drop, text=hint, font=theme.font(14, True), text_color=TEXT)
        title.grid(row=1, column=0, pady=(2, 0))
        subtitle = ctk.CTkLabel(self.drop, text=sub, font=theme.font(theme.FONT_SMALL), text_color=MUTED)
        subtitle.grid(row=2, column=0, pady=(0, 8))

        for widget in (self.drop, icon, title, subtitle):
            widget.bind("<Button-1>", lambda _e: self.pick_files())
            widget.configure(cursor="hand2")
        if self.dnd:
            for widget in (self.drop, title):
                try:
                    widget.drop_target_register(DND_FILES)
                    widget.dnd_bind("<<Drop>>", self._on_drop)
                except Exception as exc:  # noqa: BLE001
                    self.app.log.debug("drag&drop на %s: %s", widget, exc)

        # 2) очередь
        queue_head = ctk.CTkFrame(self.parent, fg_color="transparent")
        queue_head.grid(row=1, column=0, sticky="ew", padx=10)
        queue_head.grid_columnconfigure(0, weight=1)
        self.queue_count = ctk.CTkLabel(
            queue_head, text="Очередь пуста", font=theme.font(theme.FONT_SMALL), text_color=MUTED, anchor="w"
        )
        self.queue_count.grid(row=0, column=0, sticky="w")
        ctk.CTkButton(
            queue_head, text="Добавить файлы", width=120, height=28, corner_radius=8,
            fg_color=BG3, hover_color=BORDER, text_color=TEXT, font=theme.font(theme.FONT_SMALL),
            command=self.pick_files,
        ).grid(row=0, column=1, padx=(8, 0))
        ctk.CTkButton(
            queue_head, text="Очистить", width=90, height=28, corner_radius=8,
            fg_color="transparent", border_width=1, border_color=BORDER, hover_color=BG2,
            text_color=MUTED, font=theme.font(theme.FONT_SMALL), command=self.clear_files,
        ).grid(row=0, column=2, padx=(6, 0))

        self.queue_frame = ctk.CTkScrollableFrame(self.parent, height=88, fg_color=BG, corner_radius=12)
        self.queue_frame.grid(row=2, column=0, sticky="ew", padx=10, pady=(4, 6))

        # 3) параметры этой вкладки
        opts = ctk.CTkFrame(self.parent, fg_color=BG, corner_radius=12)
        opts.grid(row=3, column=0, sticky="ew", padx=10, pady=(0, 6))
        opts.grid_columnconfigure(5, weight=1)

        ctk.CTkLabel(opts, text="Модель", font=theme.font(theme.FONT_SMALL), text_color=MUTED).grid(
            row=0, column=0, padx=(12, 6), pady=8, sticky="w"
        )
        self.model_var = tk.StringVar(value=self.app.transcriber.model_name)
        names = self.app.model_names() or ["—"]
        self.model_box = ctk.CTkOptionMenu(
            opts, values=names, variable=self.model_var,
            width=120, height=30, corner_radius=8, fg_color=BG3, button_color=ACCENT_DIM,
            button_hover_color=ACCENT, text_color=TEXT, font=theme.font(theme.FONT_SMALL),
            dropdown_fg_color=BG3, dropdown_text_color=TEXT, dropdown_hover_color=BORDER,
        )
        self.model_box.grid(row=0, column=1, pady=8, sticky="w")

        ctk.CTkLabel(opts, text="Язык", font=theme.font(theme.FONT_SMALL), text_color=MUTED).grid(
            row=0, column=2, padx=(14, 6), pady=8, sticky="w"
        )
        cfg = self.app.cfg
        lang_code = str(cfg.get("file_language") or "ru")
        lang_label = next((k for k, v in LANGUAGES.items() if v == lang_code), "русский")
        self.lang_var = tk.StringVar(value=lang_label)
        ctk.CTkOptionMenu(
            opts, values=list(LANGUAGES), variable=self.lang_var, width=170, height=30, corner_radius=8,
            fg_color=BG3, button_color=ACCENT_DIM, button_hover_color=ACCENT, text_color=TEXT,
            font=theme.font(theme.FONT_SMALL), dropdown_fg_color=BG3, dropdown_text_color=TEXT,
            dropdown_hover_color=BORDER,
        ).grid(row=0, column=3, pady=8, sticky="w")

        self.var_txt = tk.BooleanVar(value=bool(cfg.get("file_save_txt", True)))
        ctk.CTkCheckBox(
            opts, text=".txt", variable=self.var_txt, width=20, checkbox_width=18, checkbox_height=18,
            border_color=ACCENT_DIM, fg_color=ACCENT, hover_color=ACCENT_HOVER, checkmark_color=DARK_TEXT,
            text_color=TEXT, font=theme.font(theme.FONT_SMALL),
        ).grid(row=0, column=4, padx=(16, 4), pady=8, sticky="w")
        self.var_srt = tk.BooleanVar(value=bool(cfg.get("file_save_srt", True)))
        ctk.CTkCheckBox(
            opts, text="SRT с таймкодами", variable=self.var_srt, width=20, checkbox_width=18, checkbox_height=18,
            border_color=ACCENT_DIM, fg_color=ACCENT, hover_color=ACCENT_HOVER, checkmark_color=DARK_TEXT,
            text_color=TEXT, font=theme.font(theme.FONT_SMALL),
        ).grid(row=0, column=5, padx=(4, 12), pady=8, sticky="w")

        # 4) кнопки, статус, прогресс
        actions = ctk.CTkFrame(self.parent, fg_color="transparent")
        actions.grid(row=4, column=0, sticky="ew", padx=10, pady=(0, 4))
        actions.grid_columnconfigure(2, weight=1)
        self.start_button = ctk.CTkButton(
            actions, text="Расшифровать", width=150, height=34, corner_radius=10,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color=DARK_TEXT,
            font=theme.font(14, True), command=self.start,
        )
        self.start_button.grid(row=0, column=0, sticky="w")
        self.cancel_button = ctk.CTkButton(
            actions, text="Отмена", width=100, height=34, corner_radius=10,
            fg_color=BG3, hover_color=BORDER, border_width=1, border_color=BORDER,
            text_color=TEXT, font=theme.font(), command=self.cancel, state="disabled",
        )
        self.cancel_button.grid(row=0, column=1, sticky="w", padx=(8, 0))
        self.status = ctk.CTkLabel(
            actions, text="Файлы не выбраны", font=theme.font(theme.FONT_SMALL), text_color=MUTED, anchor="w"
        )
        self.status.grid(row=0, column=2, sticky="w", padx=(8, 0))

        self.progress = ctk.CTkProgressBar(
            self.parent, height=8, corner_radius=4, fg_color=BG3, progress_color=ACCENT
        )
        self.progress.grid(row=5, column=0, sticky="ew", padx=10, pady=(0, 6))
        self.progress.set(0)

        # 5) результат
        self.result = ctk.CTkTextbox(
            self.parent, font=theme.font(13), fg_color=BG, text_color=TEXT,
            border_color=BORDER, border_width=1, corner_radius=12, wrap="word",
        )
        self.result.grid(row=6, column=0, sticky="nsew", padx=10, pady=(0, 6))
        self.parent.grid_rowconfigure(6, weight=1)

        # 6) нижние кнопки
        bottom = ctk.CTkFrame(self.parent, fg_color="transparent")
        bottom.grid(row=7, column=0, sticky="ew", padx=10, pady=(0, 6))
        ctk.CTkButton(
            bottom, text="Копировать всё", width=150, height=30, corner_radius=8,
            fg_color=BG3, hover_color=BORDER, text_color=TEXT, font=theme.font(theme.FONT_SMALL),
            command=self.copy_result,
        ).pack(side="left")
        ctk.CTkButton(
            bottom, text="Открыть папку с файлом", width=180, height=30, corner_radius=8,
            fg_color=BG3, hover_color=BORDER, text_color=TEXT, font=theme.font(theme.FONT_SMALL),
            command=self.open_folder,
        ).pack(side="left", padx=8)
        ctk.CTkButton(
            bottom, text="Очистить текст", width=140, height=30, corner_radius=8,
            fg_color="transparent", border_width=1, border_color=BORDER, hover_color=BG2,
            text_color=MUTED, font=theme.font(theme.FONT_SMALL), command=self.clear_result,
        ).pack(side="left")

        self.parent.after(100, self._poll)

    # --- модели ------------------------------------------------------------ #
    def refresh_model_menu(self) -> None:
        names = self.app.model_names() or ["—"]
        try:
            self.model_box.configure(values=names)
            current = self.app.transcriber.model_name
            self.model_var.set(current if current in names else names[0])
        except Exception:  # noqa: BLE001
            pass

    # --- файлы ------------------------------------------------------------- #
    def _on_drop(self, event) -> None:  # noqa: ANN001
        try:
            items = self.parent.tk.splitlist(event.data)
        except Exception:  # noqa: BLE001
            items = [event.data]
        self.add_files([str(i) for i in items])

    def pick_files(self) -> None:
        patterns = " ".join(f"*{ext}" for ext in MEDIA_EXTENSIONS)
        chosen = tk.filedialog.askopenfilenames(
            parent=self.parent, title="Выбери аудио или видео",
            filetypes=[("Аудио и видео", patterns), ("Все файлы", "*.*")],
        )
        if chosen:
            self.add_files(list(chosen))

    def add_files(self, items: list[str]) -> None:
        added = 0
        for item in items:
            path = Path(item.strip().strip('"'))
            if not path.is_file() or path in self.files:
                continue
            self.files.append(path)
            added += 1
        if added:
            self._refresh_queue()
            if not self.busy:
                self.start()  # файл пришёл — работаем сразу

    def _refresh_queue(self) -> None:
        for child in self.queue_frame.winfo_children():
            child.destroy()
        total = len(self.files)
        self.queue_count.configure(text=f"В очереди: {total}" if total else "Очередь пуста")
        for index, path in enumerate(self.files):
            row = ctk.CTkFrame(self.queue_frame, fg_color=BG3, corner_radius=10, height=30)
            row.pack(fill="x", pady=2, padx=2)
            row.pack_propagate(False)
            ctk.CTkLabel(
                row, text=f"{index + 1}.  {path.name}", anchor="w",
                font=theme.font(theme.FONT_SMALL), text_color=TEXT,
            ).pack(side="left", padx=(10, 4))
            try:
                size_text = f"{path.stat().st_size / 1024 / 1024:.1f} МБ"
            except OSError:
                size_text = ""
            ctk.CTkLabel(row, text=size_text, font=theme.font(theme.FONT_SMALL), text_color=MUTED).pack(
                side="right", padx=(0, 6)
            )
            ctk.CTkButton(
                row, text="✕", width=28, height=22, corner_radius=6, fg_color="transparent",
                hover_color=BORDER, text_color=MUTED, font=theme.font(theme.FONT_SMALL),
                command=lambda i=index: self._remove_index(i),
            ).pack(side="right", padx=(0, 2))

    def _remove_index(self, index: int) -> None:
        if self.busy:
            self._set_status("Идёт расшифровка — список менять нельзя")
            return
        if 0 <= index < len(self.files):
            self.files.pop(index)
            self._refresh_queue()

    def clear_files(self) -> None:
        if self.busy:
            self._set_status("Идёт расшифровка — сначала «Отмена»")
            return
        self.files.clear()
        self._refresh_queue()

    # --- расшифровка ------------------------------------------------------- #
    def start(self) -> None:
        if self.busy or not self.files:
            return
        if not self.app.model_names():
            self._set_status("Нет моделей — открой вкладку «Модель» и скачай или укажи папку")
            return
        model_name = self.model_var.get()
        if model_name and model_name != self.app.transcriber.model_name and model_name in self.app.model_names():
            self.app.transcriber.switch_model(model_name)
            self.app.persist_config()
            self.app._update_icon()
        self.cancel_event.clear()
        self.busy = True
        self.start_button.configure(state="disabled")
        self.cancel_button.configure(state="normal")
        self.progress.set(0)
        files = list(self.files)
        language = LANGUAGES.get(self.lang_var.get(), "ru")
        save_txt = bool(self.var_txt.get())
        save_srt = bool(self.var_srt.get())
        self.app.cfg["file_save_txt"] = save_txt
        self.app.cfg["file_save_srt"] = save_srt
        self.app.cfg["file_language"] = language
        self.app.persist_config()
        self.worker = threading.Thread(
            target=self._run, args=(files, language, save_txt, save_srt), name="file-transcribe", daemon=True
        )
        self.worker.start()

    def cancel(self) -> None:
        if self.busy:
            self.cancel_event.set()
            self._set_status("Останавливаюсь после текущего куска…")

    def _run(self, files: list[Path], language: str, save_txt: bool, save_srt: bool) -> None:
        from faster_whisper.audio import decode_audio

        transcriber = self.app.transcriber
        total_files = len(files)
        try:
            for index, path in enumerate(files, start=1):
                if self.cancel_event.is_set():
                    break
                prefix = f"[{index}/{total_files}] {path.name}"
                self._post("status", f"{prefix}: читаю файл…")
                started = time.time()
                try:
                    audio = decode_audio(str(path), sampling_rate=16000)
                except Exception as exc:  # noqa: BLE001
                    self._post("error", f"{prefix}: не удалось прочитать файл — {exc}")
                    continue
                duration = len(audio) / 16000
                if duration < 0.2:
                    self._post("error", f"{prefix}: слишком короткий файл")
                    continue
                self._post("status", f"{prefix}: {duration:.0f} с звука, расшифровываю…")

                def progress(frac: float, index: int = index, total: int = total_files) -> None:
                    self._post("progress", ((index - 1) + frac) / total)

                try:
                    pieces = transcriber.transcribe_detailed(
                        audio, progress=progress, cancel=self.cancel_event, language=language
                    )
                except Exception as exc:  # noqa: BLE001
                    self._post("error", f"{prefix}: ошибка распознавания — {exc}")
                    continue

                text = "\n\n".join(p.text for p in pieces if p.text).strip()
                srt = build_srt(pieces) if pieces else ""
                saved: list[Path] = []
                if text:
                    saved = self._save_outputs(path, text, srt, save_txt, save_srt)
                self._post(
                    "done",
                    {
                        "path": path,
                        "text": text,
                        "saved": saved,
                        "duration": duration,
                        "elapsed": time.time() - started,
                        "cancelled": self.cancel_event.is_set(),
                    },
                )
        finally:
            self._post("finished", None)

    def _save_outputs(self, src: Path, text: str, srt: str, save_txt: bool, save_srt: bool) -> list[Path]:
        saved: list[Path] = []
        try:
            if save_txt:
                out = unique_path(src.with_name(src.stem + ".txt"))
                out.write_text(text + "\n", encoding="utf-8")
                saved.append(out)
            if save_srt and srt:
                out = unique_path(src.with_name(src.stem + ".srt"))
                out.write_text(srt, encoding="utf-8-sig")
                saved.append(out)
        except Exception as exc:  # noqa: BLE001
            self._post("error", f"не удалось сохранить файл рядом с {src.name}: {exc}")
        return saved

    # --- обмен с рабочим потоком ------------------------------------------ #
    def _post(self, kind: str, payload) -> None:
        self.ui.put((kind, payload))

    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.ui.get_nowait()
                if kind == "progress":
                    self.progress.set(max(0.0, min(1.0, float(payload))))
                elif kind == "status":
                    self._set_status(str(payload))
                elif kind == "error":
                    self._set_status(str(payload))
                    self._append_text(f"\n[!] {payload}\n")
                elif kind == "done":
                    self._show_done(payload)
                elif kind == "finished":
                    self._finish()
        except queue.Empty:
            pass
        try:
            self.parent.after(100, self._poll)
        except Exception:  # noqa: BLE001
            pass

    def _show_done(self, data: dict) -> None:
        path: Path = data["path"]
        self.last_folder = path.parent
        saved = data.get("saved") or []
        saved_names = ", ".join(p.name for p in saved) if saved else "ничего не сохранено"
        head = (
            f"▎ {path.name} · {data['duration']:.0f} с звука · "
            f"{data['elapsed']:.1f} с работы · {saved_names}"
        )
        self._append_text(head + "\n" + (data.get("text") or "(пусто)") + "\n\n")
        if data.get("cancelled"):
            self._set_status("Остановлено по кнопке «Отмена»")
        else:
            self._set_status(f"Готово: {path.name}")

    def _finish(self) -> None:
        self.busy = False
        try:
            self.start_button.configure(state="normal")
            self.cancel_button.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass
        if self.progress.get() >= 0.995:
            self.progress.set(1.0)

    # --- текст и мелочи ---------------------------------------------------- #
    def _set_status(self, text: str) -> None:
        try:
            self.status.configure(text=text)
        except Exception:  # noqa: BLE001
            pass

    def _append_text(self, text: str) -> None:
        try:
            self.result.insert("end", text)
            self.result.see("end")
        except Exception:  # noqa: BLE001
            pass

    def copy_result(self) -> None:
        try:
            text = self.result.get("1.0", "end").strip()
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self._set_status("Текст скопирован в буфер")
        except Exception:  # noqa: BLE001
            pass

    def clear_result(self) -> None:
        try:
            self.result.delete("1.0", "end")
        except Exception:  # noqa: BLE001
            pass

    def open_folder(self) -> None:
        if self.last_folder and self.last_folder.is_dir():
            try:
                import os

                os.startfile(self.last_folder)
            except Exception as exc:  # noqa: BLE001
                self._set_status(f"папка не открылась: {exc}")
        else:
            self._set_status("Пока нечего открывать")
