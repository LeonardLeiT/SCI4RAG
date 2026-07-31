"""
Helpers for handling PDFs that exceed MinerU's per-file page limit.

MinerU rejects uploads with more than 200 pages
(``number of pages exceeds limit (200 pages)``). To parse such files we
split the source PDF into <=200-page parts, parse each part independently,
then merge the per-part MinerU outputs back into a single result that looks
identical to a normal single-file parse (``full.md``, ``layout.json``,
``images/`` and a merged ``content_list.json``).
"""
import json
import shutil
from pathlib import Path
from typing import List

from pypdf import PdfReader, PdfWriter


def count_pdf_pages(pdf_path) -> int:
    """Return the number of pages in a PDF file."""
    reader = PdfReader(str(pdf_path))
    return len(reader.pages)


def split_pdf(pdf_path, max_pages: int, out_dir) -> List[Path]:
    """
    Split ``pdf_path`` into parts of at most ``max_pages`` pages each.

    Args:
        pdf_path: Source PDF path.
        max_pages: Maximum pages per output part.
        out_dir: Directory where part PDFs are written (created if missing).

    Returns:
        List of part PDF paths in page order.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    reader = PdfReader(str(pdf_path))
    total = len(reader.pages)
    parts: List[Path] = []

    for part_idx, start in enumerate(range(0, total, max_pages), start=1):
        writer = PdfWriter()
        for page_idx in range(start, min(start + max_pages, total)):
            writer.add_page(reader.pages[page_idx])

        part_path = out_dir / f"part_{part_idx:03d}.pdf"
        with open(part_path, "wb") as f:
            writer.write(f)
        parts.append(part_path)

    return parts


def _find_one(part_dir: Path, suffix: str):
    """Return the first file in ``part_dir`` ending with ``suffix`` or None."""
    matches = sorted(part_dir.glob(f"*{suffix}"))
    return matches[0] if matches else None


def merge_parse_outputs(part_dirs: List[Path], dest_dir) -> None:
    """
    Merge the MinerU outputs of several PDF parts into ``dest_dir``.

    Produces the same file layout as a normal single-file parse so that all
    downstream consumers (``full.md`` for cleaning/citation, ``layout.json``
    for DOI extraction) work unchanged. ``page_idx`` values are re-based so the
    merged output has a single continuous page numbering.

    Args:
        part_dirs: Per-part extraction directories, in page order.
        dest_dir: Destination directory for the merged result.
    """
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    images_dir = dest_dir / "images"
    images_dir.mkdir(parents=True, exist_ok=True)

    md_chunks: List[str] = []
    merged_layout: dict = {}
    merged_pdf_info: list = []
    merged_content_list: list = []
    page_offset = 0

    for part_dir in part_dirs:
        part_dir = Path(part_dir)

        # ---- full.md ----
        md_path = part_dir / "full.md"
        if md_path.exists():
            md_chunks.append(md_path.read_text(encoding="utf-8"))

        # ---- layout.json (pdf_info list, one entry per page) ----
        layout_path = part_dir / "layout.json"
        part_pages = 0
        if layout_path.exists():
            with open(layout_path, "r", encoding="utf-8") as f:
                layout = json.load(f)
            if not merged_layout:
                # Keep backend/version metadata from the first part.
                merged_layout = {k: v for k, v in layout.items() if k != "pdf_info"}
            pages = layout.get("pdf_info", []) or []
            part_pages = len(pages)
            for page in pages:
                if isinstance(page, dict) and isinstance(page.get("page_idx"), int):
                    page["page_idx"] = page["page_idx"] + page_offset
                merged_pdf_info.append(page)

        # ---- content_list.json (optional, kept for completeness) ----
        content_path = _find_one(part_dir, "_content_list.json")
        if content_path is not None:
            with open(content_path, "r", encoding="utf-8") as f:
                items = json.load(f)
            if isinstance(items, list):
                for item in items:
                    if isinstance(item, dict) and isinstance(item.get("page_idx"), int):
                        item["page_idx"] = item["page_idx"] + page_offset
                    merged_content_list.append(item)

        # ---- images ----
        part_images = part_dir / "images"
        if part_images.is_dir():
            for img in part_images.iterdir():
                if img.is_file():
                    target = images_dir / img.name
                    # Image names are content hashes; identical files are safe to skip.
                    if not target.exists():
                        shutil.copy2(img, target)

        # Advance page numbering by this part's real page count. Fall back to
        # content_list max page if layout was missing.
        if part_pages == 0 and merged_content_list:
            part_pages = max(
                (it.get("page_idx", 0) for it in merged_content_list
                 if isinstance(it, dict)),
                default=page_offset - 1,
            ) + 1 - page_offset
        page_offset += part_pages

    # ---- write merged files ----
    (dest_dir / "full.md").write_text("\n\n".join(md_chunks), encoding="utf-8")

    merged_layout["pdf_info"] = merged_pdf_info
    with open(dest_dir / "layout.json", "w", encoding="utf-8") as f:
        json.dump(merged_layout, f, ensure_ascii=False, indent=2)

    with open(dest_dir / "content_list.json", "w", encoding="utf-8") as f:
        json.dump(merged_content_list, f, ensure_ascii=False, indent=2)
