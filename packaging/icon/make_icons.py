"""Render the app icon SVGs into packaging/autosample.ico (Windows), packaging/autosample.png (Linux)
and autosample/ui/icons/app.png (window icon). Run after editing the SVGs:  python packaging/icon/make_icons.py"""
import struct
import sys
from pathlib import Path

from PySide6.QtCore import QBuffer, QByteArray, QIODevice, Qt
from PySide6.QtGui import QGuiApplication, QImage, QPainter
from PySide6.QtSvg import QSvgRenderer

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SMALL = (16, 20, 24, 32)          # drawn from the simplified SVG
ICO_SIZES = (16, 20, 24, 32, 40, 48, 64, 128, 256)


def render(svg: Path, size: int) -> QImage:
    img = QImage(size, size, QImage.Format_ARGB32_Premultiplied)
    img.fill(Qt.transparent)
    p = QPainter(img)
    p.setRenderHint(QPainter.Antialiasing)
    QSvgRenderer(str(svg)).render(p)
    p.end()
    return img


def png_bytes(img: QImage) -> bytes:
    ba = QByteArray()
    buf = QBuffer(ba)
    buf.open(QIODevice.WriteOnly)
    img.save(buf, "PNG")
    return bytes(ba)


def write_ico(path: Path, images: list[tuple[int, bytes]]):
    """ICO with PNG-compressed entries (supported since Windows Vista)."""
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, data = b"", b""
    for size, png in images:
        s = 0 if size >= 256 else size
        entries += struct.pack("<BBBBHHII", s, s, 0, 0, 1, 32, len(png), offset + len(data))
        data += png
    path.write_bytes(head + entries + data)


def main():
    QGuiApplication(sys.argv)
    big, small = HERE / "autosample.svg", HERE / "autosample-small.svg"
    imgs = [(s, png_bytes(render(small if s in SMALL else big, s))) for s in ICO_SIZES]
    write_ico(ROOT / "packaging" / "autosample.ico", imgs)
    render(big, 256).save(str(ROOT / "packaging" / "autosample.png"))
    render(big, 256).save(str(ROOT / "autosample" / "ui" / "icons" / "app.png"))
    render(small, 32).save(str(ROOT / "autosample" / "ui" / "icons" / "app-small.png"))
    print("icons written")


if __name__ == "__main__":
    main()
