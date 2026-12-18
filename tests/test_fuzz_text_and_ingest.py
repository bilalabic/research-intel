"""Deterministic fixed-seed pure-pytest fuzz suite for text & ingest (FUZZ-01..04, FUZZ-12)."""

from __future__ import annotations

import random
import time
import unicodedata
from pathlib import Path

import pytest

from research_intel.core.text import (
    extract_citations,
    fold_tr,
    parse_markdown_sections,
)
from research_intel.ingest.docling_adapter import convert_docling_dict
from research_intel.ingest.draft import convert_draft_to_markdown, extract_markdown_headings
from research_intel.ingest.jats import parse_jats_bytes
from research_intel.ingest.models import CanonicalDocument, DocumentPage
from research_intel.ingest.pdf_light import anchor_quote, normalize_pdf_text

# ---------------------------------------------------------------------------
# FUZZ-01 (seed 220901): fold_tr invariants
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("ascii_fold", [False, True])
@pytest.mark.parametrize(
    "sample",
    [
        "\u0130stanbul",
        "I\u0307stanbul",
        "IĞDIR",
        "ığdır",
        "ŞİŞLİ",
        "ÇÖĞÜŞ",
        "Straße",
        "\ufb01nding x\u00b2 \u00bd",
        "",
        "   ",
        "\u200b\ufeff\u0000\u202eI\u0307",
        "a" + "\u0307" * 50,
    ],
)
def test_fuzz01_fold_tr_adversarial_invariants(sample: str, ascii_fold: bool) -> None:
    out = fold_tr(sample, ascii_fold=ascii_fold)
    assert fold_tr(out, ascii_fold=ascii_fold) == out  # idempotence
    nfc = fold_tr(unicodedata.normalize("NFC", sample), ascii_fold=ascii_fold)
    nfd = fold_tr(unicodedata.normalize("NFD", sample), ascii_fold=ascii_fold)
    assert nfc == nfd  # NFC/NFD equivalence (I + U+0307 == İ)


def test_fuzz01_fold_tr_turkish_exactness_and_seeded_random() -> None:
    assert fold_tr("İ", ascii_fold=False) == "i"
    assert fold_tr("I", ascii_fold=False) == "ı"
    assert fold_tr("I", ascii_fold=True) == "i"
    assert fold_tr("ŞĞÜÖÇ", ascii_fold=False) == "şğüöç"
    assert fold_tr("ŞĞÜÖÇ", ascii_fold=True) == "sguoc"

    rng = random.Random(220901)
    alphabet = list("abcIıİiŞşĞğÜüÖöÇçß \t\n\u0327\ufb01\u200b")
    for _ in range(500):
        s = "".join(rng.choices(alphabet, k=rng.randint(0, 64)))
        for af in (False, True):
            r1 = fold_tr(s, ascii_fold=af)
            assert fold_tr(r1, ascii_fold=af) == r1
            assert fold_tr(unicodedata.normalize("NFC", s), ascii_fold=af) == fold_tr(
                unicodedata.normalize("NFD", s), ascii_fold=af
            )


# ---------------------------------------------------------------------------
# FUZZ-02 (seed 220902): parse_markdown_sections invariants
# ---------------------------------------------------------------------------


def test_fuzz02_parse_markdown_sections_adversarial_and_seeded() -> None:
    with pytest.raises(ValueError):
        parse_markdown_sections("# A\nbody", max_level=0)

    # CommonMark fence rules: headings inside ``` or ~~~ must NEVER leak as keys
    tricky = (
        "# A\n```\n# Fake1\n```python\n# StillInsideFence\n```\n"
        "~~~~\n# Fake2\n~~~\n~~~~\n# B\nok\n"
    )
    secs = parse_markdown_sections(tricky)
    assert list(secs.keys()) == ["A", "B"]

    # Duplicate headings must not silently lose earlier body
    dup = parse_markdown_sections("# A\nfirst\n# A\nsecond\n")
    assert "first" in dup["A"] and "second" in dup["A"]

    # Linear-time pathological '#' flood
    t0 = time.perf_counter()
    flood = "#" * 10_000 + " Heading\nbody\n"
    res = parse_markdown_sections(flood)
    assert time.perf_counter() - t0 < 0.2
    assert isinstance(res, dict)

    rng = random.Random(220902)
    tokens = ["# Real", "## Sub", "```", "```py", "~~~", "~~~~", "body text", "", "# Fake"]
    for _ in range(300):
        lines = rng.choices(tokens, k=rng.randint(1, 25))
        md = "\n".join(lines)
        out = parse_markdown_sections(md, max_level=rng.randint(1, 4))
        assert all(isinstance(k, str) and k == k.strip() and k for k in out)


# ---------------------------------------------------------------------------
# FUZZ-03 (seed 220903): extract_citations invariants & zero ReDoS
# ---------------------------------------------------------------------------


def test_fuzz03_extract_citations_adversarial_and_seeded() -> None:
    # No prose false positives
    prose = "Windows 2025 ve Python 2024 kurulumu Ankara 2023 toplantısında tanıtıldı."
    assert extract_citations(prose) == set()

    # Multi-year, semicolon groups, Turkish ve/vd., hyphenated surnames
    rich = (
        "(Yılmaz, 2020, 2021) ve (Çelik & Öztürk, 2023a; Şahin vd., 2024b) "
        "ile (Al-Mansoor, 2022) çalışmaları incelendi."
    )
    cites = extract_citations(rich)
    assert ("yılmaz", "2020") in cites
    assert ("yılmaz", "2021") in cites
    assert ("çelik", "2023a") in cites
    assert ("şahin", "2024b") in cites
    assert ("al-mansoor", "2022") in cites

    # Zero ReDoS on 100KB adversarial repeated parens/commas
    evil = "(" + "Author, " * 4000 + "2024) " + "Word " * 4000
    t0 = time.perf_counter()
    out = extract_citations(evil)
    assert time.perf_counter() - t0 < 0.2
    assert isinstance(out, set)

    rng = random.Random(220903)
    surnames = ["Yılmaz", "Çelik", "Öztürk", "Al-Mansoor", "Smith", "Müller", "Şahin"]
    years = ["2019", "2020", "2021a", "2022b", "2024", "2025"]
    for _ in range(300):
        parts = []
        for _ in range(rng.randint(1, 6)):
            kind = rng.randint(0, 3)
            s = rng.choice(surnames)
            y = rng.choice(years)
            if kind == 0:
                parts.append(f"({s}, {y})")
            elif kind == 1:
                parts.append(f"{s} ({y})")
            elif kind == 2:
                parts.append(f"({s} vd., {y}; {rng.choice(surnames)}, {rng.choice(years)})")
            else:
                parts.append(f"metin {rng.choice(['Windows', 'Python', 'Ankara'])} {y}")
        res = extract_citations(" ".join(parts))
        for author, yr in res:
            assert author == author.lower() and author
            assert yr[:4].isdigit() or yr in {"t.y.", "n.d."}


# ---------------------------------------------------------------------------
# FUZZ-04 (seed 220904): pdf_light.py normalize_pdf_text & anchor_quote
# ---------------------------------------------------------------------------


def _mk_fuzz_doc(pages_text: list[str]) -> CanonicalDocument:
    pages: list[DocumentPage] = []
    offset = 0
    for idx, txt in enumerate(pages_text, start=1):
        if pages:
            offset += 2
        pages.append(
            DocumentPage(
                page_no=idx,
                text=txt,
                char_count=len(txt),
                char_start=offset,
                char_end=offset + len(txt),
            )
        )
        offset += len(txt)
    return CanonicalDocument(
        doc_id="doc-fuzz-04",
        source_id="src-fuzz-04",
        doc_sha256="b" * 64,
        parser_backend="pypdfium2",
        page_count=len(pages),
        pages=pages,
        full_text="\n\n".join(pages_text),
    )


def test_fuzz04_anchor_quote_and_normalize_invariants() -> None:
    # Adversarial boundary inputs
    doc_tricky = _mk_fuzz_doc(
        [
            "self-\nreported fi\u00adnding \ufb01nding \ufb02ow I\u0307stanbul "
            "micro\ufffearchitecture alpha",
            "beta 2209-\nA 10\u00b2 p<0.05 sonuç",
        ]
    )
    for q in (
        "self-reported",
        "finding",
        "finding flow",
        "\u0130stanbul",
        "microarchitecture",
        "alpha beta",
        "2209-A",
    ):
        sp = anchor_quote(doc_tricky, q)
        assert sp.anchor_status in {"exact_match", "normalized_match"}
        assert sp.anchor_verified is True

    # Empty/whitespace quotes -> mismatch
    for empty_q in ("", "   ", "\n\t  "):
        sp = anchor_quote(doc_tricky, empty_q)
        assert sp.anchor_status == "mismatch" and sp.anchor_verified is False

    # Seeded random substring completeness & span_map soundness
    rng = random.Random(220904)
    words = [
        "İstanbul",
        "örneklem",
        "p<0.05",
        "sonuç",
        "self-reported",
        "12.4%",
        "yöntem",
        "\ufb01nding",
        "2209-A",
        "micro\ufffearchitecture",
    ]
    for _ in range(100):
        txt = " ".join(rng.choices(words, k=rng.randint(8, 28)))
        norm, smap = normalize_pdf_text(txt)
        assert len(norm) == len(smap)
        for lo, hi in smap:
            assert 0 <= lo < hi <= len(txt)

        doc = _mk_fuzz_doc([txt])
        i = rng.randint(0, len(txt) - 4)
        j = rng.randint(i + 2, len(txt))
        q = txt[i:j].strip()
        if not q:
            continue
        span = anchor_quote(doc, q)
        assert span.anchor_status in {"exact_match", "normalized_match"}
        assert span.char_start is not None and span.char_end is not None
        assert 0 <= span.char_start < span.char_end <= len(txt)


# ---------------------------------------------------------------------------
# FUZZ-12 (seed 220912): jats.py, draft.py, docling_adapter.py
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "xml_bytes",
    [
        b'<!DOCTYPE a [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b"<article><body><p>&xxe;</p></body></article>",
        b'<!DOCTYPE a [<!ENTITY a "xxxxxxxxxx"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;&a;&a;">]>'
        b"<article><body><p>&b;</p></body></article>",
        b"<article><body>" + b"<sec>" * 300 + b"<p>x</p>" + b"</sec>" * 300 + b"</body></article>",
        b"\xff\xfe<article/>",
        b"<article><body><p>\x00\x01\x02</p></body></article>",
        b"",
        b"<article><body><sec><title></title><p></p></sec></body></article>",
    ],
)
def test_fuzz12_jats_blocks_xxe_and_hostile_xml(xml_bytes: bytes) -> None:
    try:
        doc = parse_jats_bytes(xml_bytes)
        assert "root:" not in doc.full_text
    except ValueError:
        pass


def test_fuzz12_jats_draft_and_docling_seeded(tmp_path: Path) -> None:
    rng = random.Random(220912)
    words = ["yöntem", "bulgular", "İstanbul", "0.89", "örneklem", "sonuç", "p=0.05"]

    # Seeded valid JATS trees: section offsets always monotonic and within bounds
    for idx in range(100):
        n_secs = rng.randint(1, 5)
        sec_xml = []
        for s_i in range(n_secs):
            title = f"{s_i + 1}. " + rng.choice(words)
            body = " ".join(rng.choices(words, k=rng.randint(3, 15)))
            sec_xml.append(f"<sec id='s{s_i}'><title>{title}</title><p>{body}</p></sec>")
        payload = (
            f"<article><front><article-meta><title-group>"
            f"<article-title>Doc {idx}</article-title></title-group></article-meta></front>"
            f"<body>{''.join(sec_xml)}</body></article>"
        ).encode()
        doc = parse_jats_bytes(payload)
        prev_start = 0
        for sec in doc.sections:
            assert sec.char_start is not None and sec.char_end is not None
            assert prev_start <= sec.char_start <= sec.char_end <= len(doc.full_text)
            prev_start = sec.char_start

    # Seeded draft.py markdown heading extraction + unsupported format check
    for _ in range(100):
        md_lines = [
            rng.choice(["# Giriş", "## Yöntem", "```", "~~~", "Metin satırı", "### Alt"])
            for _ in range(rng.randint(1, 20))
        ]
        headings = extract_markdown_headings("\n".join(md_lines))
        assert all(1 <= h.level <= 6 and h.chars >= 0 and h.words >= 0 for h in headings)

    bad_ext = tmp_path / "draft.xyz"
    bad_ext.write_text("hello", encoding="utf-8")
    with pytest.raises(ValueError, match="Unsupported draft format"):
        convert_draft_to_markdown(bad_ext)

    # Seeded docling_adapter.py robustness + oversized sparse table guardrail
    for _ in range(50):
        n_items = rng.randint(1, 8)
        texts = [
            {
                "text": " ".join(rng.choices(words, k=rng.randint(1, 10))),
                "label": rng.choice(["section_header", "text", "caption"]),
                "prov": [
                    {
                        "page_no": rng.randint(1, 3),
                        "bbox": [10.0, 20.0, 200.0, 40.0],
                        "charspan": [0, 10],
                    }
                ],
            }
            for _ in range(n_items)
        ]
        doc = convert_docling_dict({"texts": texts, "tables": []}, doc_sha256="c" * 64)
        assert doc.parser_backend == "docling"

    # Oversized sparse table rejected with ValueError
    with pytest.raises(ValueError):
        convert_docling_dict(
            {
                "texts": [],
                "tables": [
                    {
                        "data": {
                            "table_cells": [
                                {
                                    "start_row_offset_idx": 5000,
                                    "start_col_offset_idx": 0,
                                    "text": "x",
                                }
                            ]
                        }
                    }
                ],
            },
            doc_sha256="c" * 64,
        )
