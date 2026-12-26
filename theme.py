"""Тёмная «неоновая» тема окон «Диктовки»: синий фон, бирюзовые акценты.

Здесь только цвета, шрифты и косметика (тёмная рамка заголовка), логики нет.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as w

import customtkinter as ctk

# --- палитра ---------------------------------------------------------------- #
BG = "#070d18"        # фон окна
BG2 = "#0c1626"       # карточки, поля
BG3 = "#112238"       # чуть светлее — строки списков, неактивные кнопки
BORDER = "#1b3a5c"     # тонкие рамки
ACCENT = "#22d3ee"    # циан, основной акцент
ACCENT_HOVER = "#67e8f9"
TEAL = "#14b8a6"      # бирюза, второй акцент
ACCENT_DIM = "#0e7490"
TEXT = "#e6f1ff"
MUTED = "#7d95b0"
DANGER = "#ff5c7a"
OK = "#34d399"

FONT = "Segoe UI"
FONT_SIZE = 13
FONT_SMALL = 11
FONT_TITLE = 15


def setup() -> None:
    """Базовые настройки приложения: тёмный режим и синяя тема."""
    ctk.set_appearance_mode("dark")
    ctk.set_default_color_theme("dark-blue")


def font(size: int = FONT_SIZE, bold: bool = False) -> ctk.CTkFont:
    return ctk.CTkFont(family=FONT, size=size, weight="bold" if bold else "normal")


def apply_dark_titlebar(window) -> None:
    """Тёмная системная полоса заголовка (Windows 10 1903+ и 11)."""
    try:
        window.update_idletasks()
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwmapi = ctypes.windll.dwmapi
        value = ctypes.c_int(1)
        # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE (на старых сборках — 19)
        for attribute in (20, 19):
            result = dwmapi.DwmSetWindowAttribute(
                hwnd, attribute, ctypes.byref(value), ctypes.sizeof(value)
            )
            if result == 0:
                break
        # на Windows 11 — ещё и цвет заголовка под фон окна (35 = DWMWA_CAPTION_COLOR)
        try:
            color = ctypes.c_uint32(0x00180D07)  # COLORREF = 0x00BBGGRR под #070d18
            dwmapi.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(color), ctypes.sizeof(color))
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass
