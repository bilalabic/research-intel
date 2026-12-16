# Academic Tables, OOXML DOCX Styles, and PDF Rendering Rules

## Editable Academic Table Rules (`research_intel.export.docx_writer`)

- **Caption Placement:** Table captions appear **above** the table (`Tablo 1. ...` / `Table 1. ...`); figure captions appear **below** the figure (`Şekil 1. ...` / `Figure 1. ...`).
- **Dynamic Numbering:** Use Word `SEQ` fields (`SEQ Tablo` / `SEQ Table`, `SEQ Şekil` / `SEQ Figure`) with instance-scoped counters (never hardcoded static numbers that drift on edits).
- **Pagination Hygiene:** Enable repeating table header row (`w:tblHeader`) across page breaks and prevent row splitting (`w:cantSplit`) inside table rows; keep caption bound to the table/figure (`keep_with_next`).
- **Alignment & Formatting:** Left-align text columns, right-align numeric columns (consistent decimal precision per column), apply locale decimal formatting (`tr`: comma, `en`: period), and avoid vertical grid clutter (clean horizontal booktabs-style rules).

## Clean Neutral DOCX Styles (`md_to_docx.py`)

- Use neutral Research Intelligence style names (`RI Body`, `RI Caption`, `RI Reference`, `RI Table Header`) — zero legacy personal style leftovers.
- Always pass institution aliases from `workspace.json` so corporate/institutional citations (e.g., `TÜİK`, `WHO`, `TÜBİTAK`) resolve cleanly in `[[KAYNAKCA]]` / `[[REFERENCES]]` blocks.
- Keep `ri export docx` outputs reproducible and free of raw Markdown syntax artifacts (`**`, `##`, unexpanded placeholders).

## PDF Rendering and Visual Verification (`pdf_render.py` & `pdf_check.py`)

1. **Windows Word COM Primary Backend:** Uses pure-CRLF `docx_to_pdf.ps1` with single Word COM session, `try/finally` guaranteed `$doc.Close()`, and `timeout=120s` (never spawns nested `uv` processes).
2. **Cross-Platform Fallback:** Automatically falls back to LibreOffice `soffice --headless --convert-to pdf` on Linux/macOS or Windows systems without Microsoft Word.
3. **Post-Render Quality Checks (`ri check report`):**
   - Confirm non-zero page count, zero empty required sections, zero `TBD`/`TODO`/`XXX` placeholders, zero broken `SEQ`/cross-reference fields, and clean figure/table caption parity.
   - Visually inspect rendered pages (margins, table overflow, split figures, special Turkish characters `ğüşöçıİ`) before advisor or journal submission.
