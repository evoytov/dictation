"""Главное окно «Диктовки»: одна оболочка на программу.

Вкладки: «Расшифровка» (файлы → текст), «Диктовка», «Модель», «Текст», «Система».
Трей открывает окно сразу на нужной вкладке: «Настройки…» → «Диктовка»,
«Расшифровать файл…» → «Расшифровка», правый клик по файлу в проводнике → «Расшифровка»
с уже добавленным файлом.
"""

from __future__ import annotations

import queue
import threading
import tkinter as tk

import customtkinter as ctk

import theme
from file_window import FilePanel
from theme import (
    ACCENT, ACCENT_DIM, ACCENT_HOVER, BG, BG2, BG3, BORDER, DANGER, MUTED, OK, TEXT,
)

DARK_TEXT = "#04202a"
TAB_TITLES = {
    "transcribe": "Расшифровка",
    "dictation": "Диктовка",
    "models": "Модель",
    "text": "Текст",
    "system": "Система",
}


class MainWindow:
    def __init__(self, app, tab: str = "dictation", paths: list[str] | None = None):
        self.app = app
        self.cfg = app.cfg
        self.root = app.tk_root
        self.vars: dict[str, tk.Variable] = {}
        self.models: list[tuple[str, str, int]] = []
        self._dl_queue: queue.Queue = queue.Queue()
        self._downloading = False
        self._dl_name = ""

        self.top = ctk.CTkToplevel(self.root)
        self.top.title("Диктовка")
        self.top.geometry("980x760")
        self.top.minsize(880, 660)
        self.top.configure(fg_color=BG)
        self.top.protocol("WM_DELETE_WINDOW", self.close)

        self._build()
        theme.apply_dark_titlebar(self.top)
        self.refresh_models(select=str(self.cfg.get("model_hub_name") or ""))
        self.select_tab(tab)
        if paths:
            self.file_panel.add_files([str(p) for p in paths])

    # ------------------------------------------------------------------ UI ---
    def _build(self) -> None:
        header = ctk.CTkFrame(self.top, fg_color="transparent")
        header.pack(fill="x", padx=18, pady=(14, 4))
        ctk.CTkLabel(header, text="Диктовка", font=theme.font(22, True), text_color=TEXT).pack(side="left")
        ctk.CTkLabel(
            header, text="  голос → текст · файлы → текст · всё локально",
            font=theme.font(theme.FONT_SMALL), text_color=MUTED,
        ).pack(side="left", pady=(8, 0))

        self.book = ctk.CTkTabview(
            self.top,
            fg_color=BG2,
            segmented_button_fg_color=BG3,
            segmented_button_selected_color=ACCENT_DIM,
            segmented_button_selected_hover_color=ACCENT,
            segmented_button_unselected_color=BG3,
            segmented_button_unselected_hover_color=BORDER,
            text_color=TEXT,
            corner_radius=14,
            command=self._on_tab_changed,
        )
        self.book.pack(fill="both", expand=True, padx=18, pady=(4, 6))

        self.file_panel = FilePanel(self.book.add(TAB_TITLES["transcribe"]), self.app)
        self._tab_dictation(self.book.add(TAB_TITLES["dictation"]))
        self._tab_model(self.book.add(TAB_TITLES["models"]))
        self._tab_text(self.book.add(TAB_TITLES["text"]))
        self._tab_system(self.book.add(TAB_TITLES["system"]))

        bottom = ctk.CTkFrame(self.top, fg_color="transparent")
        bottom.pack(fill="x", padx=18, pady=(4, 14))
        ctk.CTkButton(
            bottom, text="Сохранить настройки", width=190, height=40, corner_radius=10,
            fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color=DARK_TEXT,
            font=theme.font(14, True), command=self.save,
        ).pack(side="left")
        ctk.CTkButton(
            bottom, text="Закрыть окно", width=130, height=40, corner_radius=10,
            fg_color="transparent", border_width=1, border_color=BORDER, hover_color=BG3,
            text_color=MUTED, font=theme.font(), command=self.close,
        ).pack(side="right")
        self.status = ctk.CTkLabel(bottom, text="", anchor="w", text_color=MUTED, font=theme.font())
        self.status.pack(side="left", padx=14, fill="x", expand=True)

    def select_tab(self, tab: str) -> None:
        title = TAB_TITLES.get(tab, TAB_TITLES["dictation"])
        try:
            self.book.set(title)
        except Exception:  # noqa: BLE001
            pass
        self._on_tab_changed()

    def _on_tab_changed(self, *_args) -> None:
        try:
            current = self.book.get()
        except Exception:  # noqa: BLE001
            return
        if current == TAB_TITLES["models"]:
            self.refresh_models(select=self.model_var.get() or str(self.cfg.get("model_hub_name") or ""))
            self._update_model_status()
        elif current == TAB_TITLES["transcribe"]:
            self.file_panel.refresh_model_menu()

    def _grid(self, tab) -> ctk.CTkScrollableFrame:
        frame = ctk.CTkScrollableFrame(tab, fg_color="transparent")
        frame.pack(fill="both", expand=True, padx=4, pady=4)
        frame.grid_columnconfigure(1, weight=1)
        return frame

    def _label(self, parent, row: int, text: str) -> None:
        ctk.CTkLabel(parent, text=text, anchor="w", text_color=TEXT, font=theme.font()).grid(
            row=row, column=0, sticky="w", pady=7, padx=(6, 14)
        )

    def _hint(self, parent, row: int, text: str) -> None:
        ctk.CTkLabel(
            parent, text=text, text_color=MUTED, font=theme.font(theme.FONT_SMALL),
            justify="left", anchor="w", wraplength=640,
        ).grid(row=row, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 6))

    def _entry(self, parent, var, width: int = 12) -> ctk.CTkEntry:
        return ctk.CTkEntry(
            parent, textvariable=var, width=width, height=34, corner_radius=8,
            fg_color=BG3, border_color=BORDER, border_width=1, text_color=TEXT, font=theme.font(),
        )

    def _option(self, parent, values, var, width: int = 140) -> ctk.CTkOptionMenu:
        return ctk.CTkOptionMenu(
            parent, values=list(values), variable=var, width=width, height=34, corner_radius=8,
            fg_color=BG3, button_color=ACCENT_DIM, button_hover_color=ACCENT, text_color=TEXT,
            font=theme.font(), dropdown_fg_color=BG3, dropdown_text_color=TEXT, dropdown_hover_color=BORDER,
        )

    def _check(self, parent, text: str, var) -> ctk.CTkCheckBox:
        return ctk.CTkCheckBox(
            parent, text=text, variable=var, checkbox_width=20, checkbox_height=20, corner_radius=5,
            border_color=ACCENT_DIM, fg_color=ACCENT, hover_color=ACCENT_HOVER, checkmark_color=DARK_TEXT,
            text_color=TEXT, font=theme.font(),
        )

    # --- вкладка «Диктовка» ------------------------------------------------- #
    def _tab_dictation(self, tab) -> None:
        g = self._grid(tab)

        self._label(g, 0, "Хоткей")
        self.vars["hotkey"] = tk.StringVar(value=str(self.cfg.get("hotkey") or ""))
        self._entry(g, self.vars["hotkey"], 220).grid(row=0, column=1, sticky="w")
        self._hint(g, 1, "Например: ctrl+alt+space · f9 · ctrl+shift+d. Действует везде, пока программа в трее.")

        self._label(g, 2, "Остановка записи")
        mode_frame = ctk.CTkFrame(g, fg_color="transparent")
        mode_frame.grid(row=2, column=1, sticky="w")
        self.vars["mode"] = tk.StringVar(value=str(self.cfg.get("mode") or "auto"))
        ctk.CTkRadioButton(
            mode_frame, text="по тишине", variable=self.vars["mode"], value="auto", radiobutton_width=20,
            radiobutton_height=20, fg_color=ACCENT, hover_color=ACCENT_HOVER, border_color=ACCENT_DIM,
            text_color=TEXT, font=theme.font(), command=self._toggle_silence_state,
        ).pack(side="left")
        ctk.CTkRadioButton(
            mode_frame, text="по второму нажатию", variable=self.vars["mode"], value="toggle",
            radiobutton_width=20, radiobutton_height=20, fg_color=ACCENT, hover_color=ACCENT_HOVER,
            border_color=ACCENT_DIM, text_color=TEXT, font=theme.font(), command=self._toggle_silence_state,
        ).pack(side="left", padx=(16, 0))

        self._label(g, 3, "Тишина до авто-стопа, мс")
        self.vars["silence_ms"] = tk.IntVar(value=int(self.cfg.get("silence_ms") or 900))
        self.silence_entry = self._entry(g, self.vars["silence_ms"], 90)
        self.silence_entry.grid(row=3, column=1, sticky="w")

        self._label(g, 4, "Предел одной записи, с")
        self.vars["max_seconds"] = tk.IntVar(value=int(self.cfg.get("max_seconds") or 120))
        self._entry(g, self.vars["max_seconds"], 90).grid(row=4, column=1, sticky="w")

        self._label(g, 5, "Если речи нет, отмена через, с")
        self.vars["no_speech_timeout"] = tk.IntVar(value=int(self.cfg.get("no_speech_timeout") or 12))
        self._entry(g, self.vars["no_speech_timeout"], 90).grid(row=5, column=1, sticky="w")

        self._label(g, 6, "Микрофон")
        names = ["авто"]
        try:
            import sounddevice as sd

            for dev in sd.query_devices():
                if dev["max_input_channels"] > 0 and dev["name"] not in names:
                    names.append(str(dev["name"]))
        except Exception:  # noqa: BLE001
            pass
        self.vars["input_device"] = tk.StringVar(value=str(self.cfg.get("input_device") or "") or "авто")
        self._option(g, names, self.vars["input_device"], 360).grid(row=6, column=1, sticky="w")
        self._hint(g, 7, "«авто» — первое рабочее устройство ввода. Если их несколько, выбери по имени.")

        self._label(g, 8, "Вставка текста")
        self.vars["paste_method"] = tk.StringVar(value=str(self.cfg.get("paste_method") or "clipboard"))
        self._option(g, ["clipboard", "typing"], self.vars["paste_method"], 160).grid(row=8, column=1, sticky="w")
        self._hint(
            g, 9,
            "clipboard — вставка через буфер (быстро, буфер возвращается как был); "
            "typing — печать посимвольно (не трогает буфер, медленнее).",
        )

        self._label(g, 10, "Пауза перед вставкой, мс")
        self.vars["paste_delay_ms"] = tk.IntVar(value=int(self.cfg.get("paste_delay_ms") or 80))
        self._entry(g, self.vars["paste_delay_ms"], 90).grid(row=10, column=1, sticky="w")

        self.vars["beep"] = tk.BooleanVar(value=bool(self.cfg.get("beep", True)))
        self._check(g, "Звуковые сигналы (старт и стоп записи)", self.vars["beep"]).grid(
            row=11, column=1, sticky="w", pady=(12, 6)
        )

        mic_row = ctk.CTkFrame(g, fg_color="transparent")
        mic_row.grid(row=12, column=1, sticky="w", pady=(4, 0))
        ctk.CTkButton(
            mic_row, text="Проверить микрофон (3 с)", width=210, height=34, corner_radius=9,
            fg_color=BG3, hover_color=BORDER, border_width=1, border_color=BORDER,
            text_color=TEXT, font=theme.font(), command=self.app.check_microphone,
        ).pack(side="left")
        self._hint(g, 13, "Нажми и скажи пару слов: покажет уровень и вердикт — слышит ли программа.")
        self._toggle_silence_state()

    def _toggle_silence_state(self) -> None:
        state = "normal" if str(self.vars.get("mode", tk.StringVar(value="auto")).get()) == "auto" else "disabled"
        try:
            self.silence_entry.configure(state=state, fg_color=BG3 if state == "normal" else BG2)
        except Exception:  # noqa: BLE001
            pass

    # --- вкладка «Модель» ---------------------------------------------------- #
    def _tab_model(self, tab) -> None:
        g = self._grid(tab)

        self._label(g, 0, "Папка с моделями")
        folder = ctk.CTkFrame(g, fg_color="transparent")
        folder.grid(row=0, column=1, sticky="ew")
        self.vars["models_dir"] = tk.StringVar(value=str(self.cfg.get("models_dir") or ""))
        ctk.CTkEntry(
            folder, textvariable=self.vars["models_dir"], height=34, corner_radius=8, fg_color=BG3,
            border_color=BORDER, border_width=1, text_color=TEXT, font=theme.font(),
            placeholder_text="стандартный кеш: .cache\\huggingface",
        ).pack(side="left", fill="x", expand=True)
        ctk.CTkButton(
            folder, text="Обзор…", width=90, height=34, corner_radius=8, fg_color=BG3,
            hover_color=BORDER, border_width=1, border_color=BORDER, text_color=TEXT,
            font=theme.font(theme.FONT_SMALL), command=self._pick_models_dir,
        ).pack(side="left", padx=(6, 0))
        ctk.CTkButton(
            folder, text="Найти", width=80, height=34, corner_radius=8, fg_color=ACCENT_DIM,
            hover_color=ACCENT, text_color=TEXT, font=theme.font(theme.FONT_SMALL),
            command=self._rescan_models,
        ).pack(side="left", padx=(6, 0))
        self._hint(
            g, 1,
            "Пусто — стандартный кеш Hugging Face (C:\\Users\\<имя>\\.cache\\huggingface или HF_HOME). "
            "Можно указать свою папку с подпапками hub\\models--Systran--faster-whisper-*.",
        )

        self._label(g, 2, "Модель")
        self.model_var = tk.StringVar(value=str(self.cfg.get("model_hub_name") or ""))
        self.model_frame = ctk.CTkScrollableFrame(g, height=120, fg_color=BG3, corner_radius=10)
        self.model_frame.grid(row=2, column=1, sticky="ew")
        self._hint(g, 3, "large-v3 — точная; small и base — быстрее, но путают слова.")

        self._label(g, 4, "Устройство")
        self.vars["device"] = tk.StringVar(value=str(self.cfg.get("device") or "cuda"))
        self._option(g, ["cuda", "cpu"], self.vars["device"], 140).grid(row=4, column=1, sticky="w")

        self._label(g, 5, "Точность")
        self.vars["compute_type"] = tk.StringVar(value=str(self.cfg.get("compute_type") or "float16"))
        self._option(g, ["float16", "int8", "float32"], self.vars["compute_type"], 140).grid(
            row=5, column=1, sticky="w"
        )
        self._hint(
            g, 6,
            "GPU: float16 (или int8 для экономии памяти). CPU: int8. Если GPU недоступен — сам уйдёт на CPU.",
        )

        self._label(g, 7, "Нарезка длинных записей, с")
        self.vars["chunk_seconds"] = tk.IntVar(value=int(self.cfg.get("chunk_seconds") or 25))
        self._entry(g, self.vars["chunk_seconds"], 90).grid(row=7, column=1, sticky="w")
        self._hint(g, 8, "0 — выключить. Иначе запись режется по паузам примерно по N секунд: так не теряется пунктуация.")

        self._label(g, 9, "Лучей поиска (beam size)")
        self.vars["beam_size"] = tk.IntVar(value=int(self.cfg.get("beam_size") or 5))
        self._entry(g, self.vars["beam_size"], 90).grid(row=9, column=1, sticky="w")

        self._label(g, 10, "Выгружать модель после простоя, с")
        self.vars["unload_after_idle_seconds"] = tk.IntVar(
            value=int(self.cfg.get("unload_after_idle_seconds") or 600)
        )
        self._entry(g, self.vars["unload_after_idle_seconds"], 90).grid(row=10, column=1, sticky="w")
        self._hint(g, 11, "0 — держать модель в памяти всегда (быстрый старт, занята видеопамять).")

        self.model_status = ctk.CTkLabel(g, text="", text_color=OK, font=theme.font(theme.FONT_SMALL), anchor="w")
        self.model_status.grid(row=12, column=0, columnspan=2, sticky="w", padx=6, pady=(6, 0))
        self._update_model_status()

        dl_row = ctk.CTkFrame(g, fg_color="transparent")
        dl_row.grid(row=13, column=0, columnspan=2, sticky="w", padx=6, pady=(10, 0))
        ctk.CTkLabel(dl_row, text="Скачать модель:", text_color=MUTED, font=theme.font(theme.FONT_SMALL)).pack(side="left")
        self.dl_var = tk.StringVar(value="large-v3")
        self._option(dl_row, ["large-v3", "small", "base", "medium"], self.dl_var, 120).pack(side="left", padx=8)
        self.dl_button = ctk.CTkButton(
            dl_row, text="Скачать", width=130, height=34, corner_radius=9,
            fg_color=ACCENT_DIM, hover_color=ACCENT, text_color=TEXT,
            font=theme.font(theme.FONT_SMALL), command=self._download_selected,
        )
        self.dl_button.pack(side="left")
        self.dl_status = ctk.CTkLabel(
            g, text="", text_color=MUTED, font=theme.font(theme.FONT_SMALL), anchor="w",
            justify="left", wraplength=640,
        )
        self.dl_status.grid(row=14, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 0))
        self.top.after(200, self._poll_download)

    def _pick_models_dir(self) -> None:
        chosen = tk.filedialog.askdirectory(parent=self.top, title="Папка с моделями")
        if chosen:
            self.vars["models_dir"].set(chosen)
            self._rescan_models()

    def _rescan_models(self) -> None:
        self._core().set_models_dir(self.vars["models_dir"].get())
        self.refresh_models(select=self.model_var.get())
        self._update_model_status()

    def _core(self):
        """Модуль dictation (в бою он __main__, в тестах — под своим именем)."""
        import sys

        return sys.modules[self.app.__class__.__module__]

    def _download_selected(self) -> None:
        if self._downloading:
            return
        self._dl_name = str(self.dl_var.get())
        self._downloading = True
        try:
            self.dl_button.configure(state="disabled")
        except Exception:  # noqa: BLE001
            pass
        self.dl_status.configure(
            text=f"Скачиваю {self._dl_name}… (large-v3 ≈ 2,9 ГБ, small ≈ 0,5 ГБ)",
            text_color=MUTED,
        )
        core = self._core()
        name = self._dl_name

        def worker() -> None:
            try:
                path = core.download_model(name)
                self._dl_queue.put(("ok", f"Готово: {name} → {path}"))
            except Exception as exc:  # noqa: BLE001
                self._dl_queue.put(("err", f"Не скачалось: {exc}"))
            finally:
                self._dl_queue.put(("done", ""))

        threading.Thread(target=worker, name="model-download", daemon=True).start()

    def _poll_download(self) -> None:
        try:
            while True:
                kind, text = self._dl_queue.get_nowait()
                if kind == "done":
                    self._downloading = False
                    try:
                        self.dl_button.configure(state="normal")
                    except Exception:  # noqa: BLE001
                        pass
                elif kind == "ok":
                    self.dl_status.configure(text=text, text_color=OK)
                    self.refresh_models(select=self._dl_name)
                    self._update_model_status()
                    try:  # сразу делаем скачанную модель активной
                        self.app.transcriber.switch_model(self._dl_name)
                        self.app.persist_config()
                        self.file_panel.refresh_model_menu()
                    except Exception:  # noqa: BLE001
                        pass
                elif kind == "err":
                    self.dl_status.configure(text=text, text_color=DANGER)
        except queue.Empty:
            pass
        try:
            self.top.after(200, self._poll_download)
        except Exception:  # noqa: BLE001
            pass

    def _on_model_select(self) -> None:
        value = self.model_var.get()
        if value:
            self.status.configure(text=f"Выбрана модель: {value}")

    def refresh_models(self, select: str = "") -> None:
        for child in self.model_frame.winfo_children():
            child.destroy()
        self.models = [(name, str(path), size) for name, path, size in self._core().available_models()]
        if select:
            self.model_var.set(select)
        if not self.models:
            ctk.CTkLabel(
                self.model_frame,
                text="Моделей не найдено. Скачай ниже или укажи папку, где они уже лежат.",
                text_color=MUTED, font=theme.font(theme.FONT_SMALL),
            ).pack(anchor="w", padx=10, pady=10)
            return
        for name, _path, size in self.models:
            ctk.CTkRadioButton(
                self.model_frame, text=f"{name}   ·   {size / 1024 / 1024:.0f} МБ",
                variable=self.model_var, value=name, radiobutton_width=18, radiobutton_height=18,
                fg_color=ACCENT, hover_color=ACCENT_HOVER, border_color=ACCENT_DIM,
                text_color=TEXT, font=theme.font(), command=self._on_model_select,
            ).pack(anchor="w", padx=10, pady=4)

    def _update_model_status(self) -> None:
        try:
            tr = self.app.transcriber
            device = tr.effective_device
            state = "загружена" if tr.loaded else "загрузится при первом использовании"
            where = f"{device[0]}/{device[1]}" if device else "—"
            self.model_status.configure(text=f"Сейчас: {tr.model_name} · {where} · {state}")
        except Exception:  # noqa: BLE001
            pass

    # --- вкладка «Текст» ----------------------------------------------------- #
    def _tab_text(self, tab) -> None:
        g = self._grid(tab)

        self._label(g, 0, "Язык распознавания")
        self.vars["language"] = tk.StringVar(value=str(self.cfg.get("language") or "ru"))
        self._option(g, ["ru", "en", "auto"], self.vars["language"], 140).grid(row=0, column=1, sticky="w")
        self._hint(g, 1, "auto — определять язык самому (иногда ошибается на коротких фразах).")

        self._label(g, 2, "Словарь терминов")
        self.prompt_text = ctk.CTkTextbox(
            g, height=190, corner_radius=10, fg_color=BG3, text_color=TEXT,
            border_color=BORDER, border_width=1, font=theme.font(),
        )
        self.prompt_text.grid(row=2, column=1, sticky="ew")
        self.prompt_text.insert("1.0", str(self.cfg.get("initial_prompt") or ""))
        self._hint(
            g, 3,
            "Имена, термины, названия программ: влияет на написание слов. "
            "Не пиши сюда просьбы вроде «ставь запятые» — от этого слова начинают обрываться.",
        )

    # --- вкладка «Система» --------------------------------------------------- #
    def _tab_system(self, tab) -> None:
        g = self._grid(tab)

        self.vars["autostart"] = tk.BooleanVar(value=bool(self.cfg.get("autostart")))
        self._check(g, "Запускать вместе с Windows (автозагрузка)", self.vars["autostart"]).grid(
            row=0, column=0, columnspan=2, sticky="w", padx=6, pady=8
        )
        self.vars["context_menu"] = tk.BooleanVar(value=bool(self.cfg.get("context_menu")))
        self._check(
            g, "Пункт «Расшифровать в текст (Диктовка)» в правом клике проводника", self.vars["context_menu"]
        ).grid(row=1, column=0, columnspan=2, sticky="w", padx=6, pady=8)

        buttons = ctk.CTkFrame(g, fg_color="transparent")
        buttons.grid(row=2, column=0, columnspan=2, sticky="w", padx=6, pady=(18, 0))
        ctk.CTkButton(
            buttons, text="Открыть лог", width=140, height=36, corner_radius=9, fg_color=BG3,
            hover_color=BORDER, border_width=1, border_color=BORDER, text_color=TEXT,
            font=theme.font(), command=self._open_log,
        ).pack(side="left")
        ctk.CTkButton(
            buttons, text="Открыть папку программы", width=220, height=36, corner_radius=9, fg_color=BG3,
            hover_color=BORDER, border_width=1, border_color=BORDER, text_color=TEXT,
            font=theme.font(), command=self._open_folder,
        ).pack(side="left", padx=10)
        self._hint(g, 3, "dictation.log лежит рядом с программой: там все расшифровки, уровни микрофона и ошибки.")

    def _open_log(self) -> None:
        try:
            import os

            os.startfile(self.app.log_path)
        except Exception as exc:  # noqa: BLE001
            self.status.configure(text=f"лог не открылся: {exc}", text_color=DANGER)

    def _open_folder(self) -> None:
        try:
            import os

            os.startfile(self.app.root)
        except Exception as exc:  # noqa: BLE001
            self.status.configure(text=f"папка не открылась: {exc}", text_color=DANGER)

    # ------------------------------------------------------------- сохранение ---
    def _collect(self) -> dict | None:
        v = self.vars
        try:
            data = {
                "hotkey": str(v["hotkey"].get()).strip().lower(),
                "mode": str(v["mode"].get()),
                "silence_ms": int(float(v["silence_ms"].get())),
                "max_seconds": int(float(v["max_seconds"].get())),
                "no_speech_timeout": int(float(v["no_speech_timeout"].get())),
                "paste_method": str(v["paste_method"].get()),
                "paste_delay_ms": int(float(v["paste_delay_ms"].get())),
                "beep": bool(v["beep"].get()),
                "models_dir": str(v["models_dir"].get()).strip(),
                "device": str(v["device"].get()),
                "compute_type": str(v["compute_type"].get()),
                "chunk_seconds": int(float(v["chunk_seconds"].get())),
                "beam_size": int(float(v["beam_size"].get())),
                "unload_after_idle_seconds": int(float(v["unload_after_idle_seconds"].get())),
                "language": str(v["language"].get()),
                "initial_prompt": self.prompt_text.get("1.0", "end").strip(),
                "file_save_txt": bool(self.file_panel.var_txt.get()),
                "file_save_srt": bool(self.file_panel.var_srt.get()),
                "autostart": bool(v["autostart"].get()),
                "context_menu": bool(v["context_menu"].get()),
            }
        except Exception as exc:  # noqa: BLE001
            self.status.configure(text=f"Ошибка в числах: {exc}", text_color=DANGER)
            return None

        from file_window import LANGUAGES

        data["file_language"] = LANGUAGES.get(str(self.file_panel.lang_var.get()), "ru")
        device_name = str(v["input_device"].get()).strip()
        data["input_device"] = "" if device_name == "авто" else device_name
        data["model_hub_name"] = self.model_var.get() or str(self.cfg.get("model_hub_name") or "large-v3")

        ok, error = self.app.validate_hotkey(data["hotkey"])
        if not ok:
            self.status.configure(text=f"Хоткей не подходит: {error}", text_color=DANGER)
            return None
        return data

    def save(self) -> None:
        data = self._collect()
        if data is None:
            return
        old_hotkey = str(self.cfg.get("hotkey"))
        old_dir = str(self.cfg.get("models_dir") or "")
        self.app.apply_settings(data)
        self.status.configure(text="Сохранено и применено", text_color=OK)
        self._update_model_status()
        self.file_panel.refresh_model_menu()
        if str(self.cfg.get("hotkey")) != old_hotkey and not self.app.hotkey.ok:
            self.status.configure(
                text="Сохранено, но хоткей не зарегистрировался — клавиши заняты другой программой",
                text_color=DANGER,
            )
        if str(self.cfg.get("models_dir") or "") != old_dir:
            self.refresh_models(select=str(self.cfg.get("model_hub_name") or ""))
            self._update_model_status()
            threading.Thread(target=self.app._preload, name="preload", daemon=True).start()

    def focus(self) -> None:
        try:
            self.top.deiconify()
            self.top.lift()
            self.top.focus_force()
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        try:
            if self.file_panel.busy:
                self.file_panel.cancel_event.set()
        except Exception:  # noqa: BLE001
            pass
        try:
            self.top.destroy()
        except Exception:  # noqa: BLE001
            pass
        if getattr(self.app, "window", None) is self:
            self.app.window = None
