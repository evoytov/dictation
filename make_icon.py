"""Рисует иконку приложения (dictation.ico) в стиле трея: синий круг + циановый микрофон."""

from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).resolve().parent
SIZE = 256


def make_image() -> Image.Image:
    img = Image.new("RGBA", (SIZE, SIZE), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    # тёмно-синий круг с циановой обводкой
    draw.ellipse((10, 10, SIZE - 10, SIZE - 10), fill=(7, 13, 24, 255), outline=(34, 211, 238, 255), width=10)
    # микрофон: капсула + дужка + ножка
    draw.rounded_rectangle((100, 52, 156, 142), radius=28, fill=(34, 211, 238, 255))
    draw.arc((78, 84, 178, 168), start=0, end=180, fill=(20, 184, 166, 255), width=14)
    draw.rectangle((120, 166, 136, 196), fill=(34, 211, 238, 255))
    draw.rectangle((96, 194, 160, 206), fill=(34, 211, 238, 255))
    return img


def main() -> int:
    img = make_image()
    out = ROOT / "dictation.ico"
    img.save(out, format="ICO", sizes=[(256, 256), (128, 128), (64, 64), (48, 48), (32, 32), (16, 16)])
    png = ROOT / "dictation_icon.png"
    img.save(png, format="PNG")
    print(f"готово: {out} ({out.stat().st_size} байт), {png}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
