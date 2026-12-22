"""Shared zero-bloat pytest fixtures and fast pure-Python PDF 1.4 test helper."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path

import pytest

# Custom single-byte slots (unused in WinAnsiEncoding) mapped via /Differences + /ToUnicode
# so Turkish UTF-8 text renders real Helvetica ink AND extracts identically in pypdfium2/pdfplumber.
_TURKISH_CUSTOM_MAP: dict[str, tuple[int, str]] = {
    "\u0130": (0x81, "I"),  # İ
    "\u0131": (0x8D, "dotlessi"),  # ı
    "\u011e": (0x8F, "G"),  # Ğ
    "\u011f": (0x90, "g"),  # ğ
    "\u015e": (0x9D, "S"),  # Ş
    "\u015f": (0x9E, "s"),  # ş
}

_TOUNICODE_CMAP = (
    "/CIDInit /ProcSet findresource begin\n"
    "12 dict begin\n"
    "begincmap\n"
    "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def\n"
    "/CMapName /RI-WinAnsiTR-UCS def\n"
    "/CMapType 2 def\n"
    "1 begincodespacerange\n"
    "<00> <FF>\n"
    "endcodespacerange\n"
    "1 beginbfrange\n"
    "<20> <7E> <0020>\n"
    "endbfrange\n"
    "16 beginbfchar\n"
    "<81> <0130>\n"
    "<8D> <0131>\n"
    "<8F> <011E>\n"
    "<90> <011F>\n"
    "<92> <2019>\n"
    "<93> <201C>\n"
    "<94> <201D>\n"
    "<96> <2013>\n"
    "<97> <2014>\n"
    "<9D> <015E>\n"
    "<9E> <015F>\n"
    "<C7> <00C7>\n"
    "<D6> <00D6>\n"
    "<DC> <00DC>\n"
    "<E7> <00E7>\n"
    "<F6> <00F6>\n"
    "endbfchar\n"
    "1 beginbfchar\n"
    "<FC> <00FC>\n"
    "endbfchar\n"
    "endcmap\n"
    "CMapName currentdict /CMap defineresource pop\n"
    "end\n"
    "end\n"
).encode("ascii")


def _encode_pdf_hex_line(text: str) -> str:
    """Encode a Unicode line into PDF hex bytes compatible with our WinAnsiTR font."""
    out = bytearray()
    for ch in text:
        custom = _TURKISH_CUSTOM_MAP.get(ch)
        if custom is not None:
            out.append(custom[0])
            continue
        code = ord(ch)
        if 0x20 <= code <= 0x7E:
            out.append(code)
            continue
        try:
            encoded = ch.encode("cp1252")
            out.extend(encoded)
        except UnicodeEncodeError:
            out.append(0x3F)  # '?' fallback for unsupported glyphs
    return out.hex().upper()


def make_text_pdf(
    path: Path,
    pages_lines: Sequence[Sequence[str]],
    *,
    a4: bool = True,
    font_size: int = 11,
) -> Path:
    """Write a valid multi-page PDF 1.4 file in pure Python (<1 ms, zero matplotlib).

    Supports ASCII + Turkish UTF-8 characters (``İıĞğŞşÖöÜüÇç``) via embedded
    ``/Encoding /Differences`` and ``/ToUnicode`` CMap, accurate A4/non-A4 MediaBox,
    and clean xref offsets compatible with ``pypdfium2``, ``pdfplumber``, and ``pypdf``.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    width_pt, height_pt = (595.28, 841.89) if a4 else (432.0, 432.0)

    # Object layout:
    # 1: Catalog, 2: Pages, 3: Font (Helvetica + Encoding + ToUnicode),
    # 4: Encoding, 5: ToUnicode CMap, then pairs (Page, Content) per page.
    pages = list(pages_lines) if pages_lines else [[]]
    first_page_obj = 6
    page_refs = " ".join(f"{first_page_obj + i * 2} 0 R" for i in range(len(pages)))

    diff_parts = " ".join(f"{code} /{glyph}" for code, glyph in _TURKISH_CUSTOM_MAP.values())
    objects: list[bytes] = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        f"<< /Type /Pages /Kids [{page_refs}] /Count {len(pages)} >>".encode("ascii"),
        (
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica "
            b"/Encoding 4 0 R /ToUnicode 5 0 R >>"
        ),
        (
            f"<< /Type /Encoding /BaseEncoding /WinAnsiEncoding /Differences [{diff_parts}] >>"
        ).encode("ascii"),
        (
            f"<< /Length {len(_TOUNICODE_CMAP)} >>\nstream\n".encode("ascii")
            + _TOUNICODE_CMAP
            + b"endstream"
        ),
    ]

    for idx, lines in enumerate(pages):
        content_obj_id = first_page_obj + idx * 2 + 1
        stream_ops: list[str] = []
        y = height_pt - 72.0
        step = max(font_size + 6, 16)
        for line in lines:
            if line:
                hex_str = _encode_pdf_hex_line(line)
                stream_ops.append(f"BT /F1 {font_size} Tf 54 {y:.2f} Td <{hex_str}> Tj ET")
            y -= step
        content_bytes = ("\n".join(stream_ops) + ("\n" if stream_ops else "")).encode("ascii")

        page_dict = (
            f"<< /Type /Page /Parent 2 0 R "
            f"/MediaBox [0 0 {width_pt:.2f} {height_pt:.2f}] "
            f"/Resources << /Font << /F1 3 0 R >> >> "
            f"/Contents {content_obj_id} 0 R >>"
        ).encode("ascii")
        content_stream = (
            f"<< /Length {len(content_bytes)} >>\nstream\n".encode("ascii")
            + content_bytes
            + b"endstream"
        )
        objects.append(page_dict)
        objects.append(content_stream)

    buf = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets: list[int] = [0]
    for obj_num, body in enumerate(objects, start=1):
        offsets.append(len(buf))
        buf.extend(f"{obj_num} 0 obj\n".encode("ascii"))
        buf.extend(body)
        buf.extend(b"\nendobj\n")

    xref_pos = len(buf)
    buf.extend(f"xref\n0 {len(objects) + 1}\n".encode("ascii"))
    buf.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        buf.extend(f"{off:010d} 00000 n \n".encode("ascii"))

    buf.extend(
        (
            f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\n"
            f"startxref\n{xref_pos}\n%%EOF\n"
        ).encode("ascii")
    )
    path.write_bytes(bytes(buf))
    return path


@pytest.fixture
def make_pdf() -> Callable[..., Path]:
    """Fixture returning the fast pure-Python PDF 1.4 generator ``make_text_pdf``."""
    return make_text_pdf


def make_truetype_turkish_pdf(
    path: Path,
    pages_items: Sequence[Sequence[tuple[float, float, float, str]]],
    *,
    a4: bool = True,
) -> Path:
    """Write a real Matplotlib Type-42 TrueType (``DejaVu Sans``) PDF with Turkish diacritics.

    Unlike Type-1 Helvetica helpers, embeds genuine TrueType glyph outlines for ``ğ, ı, ş, İ``
    whose tight glyph bounding boxes differ vertically by 0.2-1.8 pt (reproducing PDF-01).
    Coordinates in ``pages_items`` are ``(x_frac, y_frac, font_size, text)`` in ``[0, 1]`` axes
    fractions (top-left ``(0.08, 0.94)`` to bottom-right ``(0.92, 0.04)``).
    """
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    from matplotlib.backends.backend_pdf import PdfPages

    path.parent.mkdir(parents=True, exist_ok=True)
    figsize = (8.27, 11.69) if a4 else (6.0, 6.0)
    with plt.rc_context({"pdf.fonttype": 42, "font.family": "DejaVu Sans"}):
        with PdfPages(path) as pdf:
            for page_items in pages_items:
                fig = plt.figure(figsize=figsize)
                ax = fig.add_axes([0.0, 0.0, 1.0, 1.0])
                ax.set_axis_off()
                ax.set_xlim(0.0, 1.0)
                ax.set_ylim(0.0, 1.0)
                for x_frac, y_frac, size, text in page_items:
                    ax.text(
                        x_frac,
                        y_frac,
                        text,
                        fontsize=size,
                        fontfamily="DejaVu Sans",
                        va="top",
                        ha="left",
                    )
                pdf.savefig(fig)
                plt.close(fig)
    return path


@pytest.fixture
def make_truetype_pdf() -> Callable[..., Path]:
    """Fixture returning the Matplotlib Type-42 DejaVuSans Turkish PDF generator."""
    return make_truetype_turkish_pdf
