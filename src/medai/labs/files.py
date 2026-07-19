"""Подготовка файлов к распознаванию.

Vision-модель принимает изображения, а анализы приходят и PDF, и фото.
PDF рендерим через PyMuPDF — он ставится колесом и не требует poppler,
в отличие от pdf2image.
"""

from __future__ import annotations

import logging
from pathlib import Path

log = logging.getLogger(__name__)

# Больше этого числа страниц за раз не отправляем: и модель захлебнётся,
# и человеку такое не подтвердить. Многостраничные бланки — редкость.
MAX_PAGES = 8

# Масштаб рендера. 200 dpi достаточно, чтобы читались мелкие подписи
# референсных диапазонов под графическими шкалами.
RENDER_DPI = 200

IMAGE_SUFFIXES = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def is_pdf(path: Path) -> bool:
    return path.suffix.lower() == ".pdf"


def render_pdf(path: Path, out_dir: Path | None = None) -> list[Path]:
    """PDF → PNG постранично."""
    try:
        import pymupdf
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Для разбора PDF нужен pymupdf: pip install pymupdf"
        ) from exc

    out_dir = out_dir or path.parent / f"{path.stem}_pages"
    out_dir.mkdir(parents=True, exist_ok=True)

    pages: list[Path] = []
    with pymupdf.open(path) as doc:
        total = len(doc)
        if total > MAX_PAGES:
            log.warning("В PDF %d страниц, беру первые %d", total, MAX_PAGES)
        for number in range(min(total, MAX_PAGES)):
            target = out_dir / f"page_{number + 1:02d}.png"
            if not target.exists():
                pixmap = doc[number].get_pixmap(dpi=RENDER_DPI)
                pixmap.save(target)
            pages.append(target)

    if not pages:
        raise RuntimeError("PDF не содержит страниц")
    return pages


def to_images(path: Path) -> list[Path]:
    """Привести любой поддерживаемый файл к списку изображений."""
    if is_pdf(path):
        return render_pdf(path)
    if path.suffix.lower() in IMAGE_SUFFIXES:
        return [path]
    raise RuntimeError(f"Не умею разбирать файлы {path.suffix}")
