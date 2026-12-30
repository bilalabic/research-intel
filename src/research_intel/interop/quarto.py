"""Quarto Manuscript Bundle exporter (``ri interop quarto-bundle``).

Generates a ready-to-render Quarto 1.5+ manuscript project directory containing:
- ``_quarto.yml`` (``project: type: manuscript``, ``manuscript: article: index.qmd``)
- ``index.qmd`` (Quarto Markdown manuscript grounded in verified workspace claims,
  synthesis contradictions/gaps, critical appraisal summaries, and provenance chain)
- ``references.csl.json`` (canonical CSL-JSON bibliography strictly excluding blocked
  ``RETRACTED_BLOCKED`` / ``UNVERIFIED_BLOCKED`` sources unless ``include_blocked=True``)
- ``figures/`` (workspace figures + auto-rendered ``prisma-flow.svg`` when screening counts exist)
"""

from __future__ import annotations

import hashlib
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from research_intel.core.io_utils import read_jsonl, write_json, write_text_utf8
from research_intel.core.provenance import record_event, verify_provenance_chain
from research_intel.core.security import PathEscapeError, redact_secrets, resolve_safe_path
from research_intel.core.workspace import Workspace
from research_intel.export.bib_csl import export_csl_json, is_source_blocked
from research_intel.knowledge.store import load_claims, load_evidence
from research_intel.schemas.common import CliMessage, EvidenceTier, utc_now_iso

SUPPORTED_QUARTO_STYLES: tuple[str, ...] = ("apa", "ieee", "vancouver", "tubitak")
_FIGURE_SUFFIXES: frozenset[str] = frozenset({".svg", ".png", ".jpg", ".jpeg", ".pdf"})
_SAFE_FIG_LABEL_RE = re.compile(r"[^a-z0-9-]+")


@dataclass
class QuartoBundle:
    """Structured result of ``export_quarto_bundle``."""

    out_dir: Path
    quarto_yml_path: Path
    index_qmd_path: Path
    bibliography_path: Path
    figures_dir: Path
    title: str
    locale: str
    csl_style: str
    bibliography_entries_count: int
    excluded_blocked_count: int
    claims_count: int
    evidence_count: int
    figures_copied: list[str] = field(default_factory=list)
    manifest_sha256: str = ""
    warnings: list[CliMessage] = field(default_factory=list)
    provenance_event_id: str | None = None


def _guard_no_symlink(path: Path) -> None:
    if path.is_symlink():
        raise PathEscapeError(f"Refusing to traverse symlink inside Quarto bundle: {path}")


def _safe_fig_id(filename: str) -> str:
    stem = Path(filename).stem.lower()
    slug = _SAFE_FIG_LABEL_RE.sub("-", stem).strip("-")
    return slug or "figure"


def _copy_workspace_figures(ws: Workspace, figures_dir: Path, locale: str) -> list[str]:
    """Collect safe figure assets from workspace outputs into ``figures/``."""
    copied: list[str] = []
    seen_names: set[str] = set()
    candidate_dirs = [
        ws.outputs_dir / "figures",
        ws.outputs_dir / "prisma",
        ws.outputs_dir / "appraisal",
        ws.outputs_dir,
    ]
    ws_out_resolved = ws.outputs_dir.resolve()
    for cdir in candidate_dirs:
        if not cdir.is_dir() or cdir.is_symlink():
            continue
        for item in sorted(cdir.iterdir()):
            if item.is_symlink() or not item.is_file():
                continue
            if item.suffix.lower() not in _FIGURE_SUFFIXES:
                continue
            try:
                resolved = item.resolve()
            except OSError:
                continue
            if not resolved.is_relative_to(ws_out_resolved):
                continue
            dest_name = item.name
            if dest_name.lower() in seen_names:
                continue
            seen_names.add(dest_name.lower())
            _guard_no_symlink(figures_dir / dest_name)
            dest = resolve_safe_path(figures_dir, dest_name)
            shutil.copy2(resolved, dest)
            copied.append(dest_name)

    # Auto-generate PRISMA 2020 SVG if screening counts exist and none was copied yet.
    if "prisma-flow.svg" not in seen_names:
        svg_to_write: str | None = None
        try:
            from research_intel.export.prisma_flow import export_prisma_flow

            res = export_prisma_flow(ws, fmt="svg", locale=locale, strict=False)
            counts = res.get("counts") or {}
            db = counts.get("database_register") or {}
            om = counts.get("other_methods") or {}
            total_id = int(db.get("records_identified", 0)) + int(om.get("records_identified", 0))
            svg_text = res.get("svg")
            if res.get("ok") and total_id > 0 and isinstance(svg_text, str) and svg_text.strip():
                svg_to_write = svg_text
        except Exception:  # noqa: BLE001
            svg_to_write = None
        if svg_to_write is not None:
            _guard_no_symlink(figures_dir / "prisma-flow.svg")
            dest = resolve_safe_path(figures_dir, "prisma-flow.svg")
            write_text_utf8(dest, svg_to_write)
            copied.append("prisma-flow.svg")
            seen_names.add("prisma-flow.svg")

    return copied


def _render_quarto_yml(title: str, locale: str, csl_style: str) -> str:
    doc: dict[str, Any] = {
        "project": {
            "type": "manuscript",
        },
        "manuscript": {
            "article": "index.qmd",
        },
        "title": redact_secrets(title),
        "lang": locale,
        "bibliography": "references.csl.json",
        "format": {
            "html": {
                "toc": True,
                "comments": {"hypothesis": False},
            },
            "docx": "default",
            "jats": "default",
        },
        "execute": {
            "freeze": "auto",
        },
        "metadata": {
            "research-intel-csl-style": csl_style,
        },
    }
    return yaml.safe_dump(doc, allow_unicode=True, sort_keys=False, default_flow_style=False)


def _render_index_qmd(
    ws: Workspace,
    *,
    title: str,
    locale: str,
    csl_style: str,
    figures_copied: list[str],
    include_blocked: bool,
) -> tuple[str, int, int]:
    """Render grounded ``index.qmd`` from canonical workspace stores."""
    cfg = ws.load_config()
    catalog = ws.load_catalog()
    evidence_list = load_evidence(ws)
    claims_list = load_claims(ws)
    sources_by_id = {s.source_id: s for s in catalog.sources}
    evidence_by_id = {e.evidence_id: e for e in evidence_list}

    has_synthetic = (
        any(e.data_origin == "synthetic_demo" for e in evidence_list)
        or any("synthetic_demo" in (s.tags or []) for s in catalog.sources)
        or "synthetic_demo" in title.lower()
        or "sentetik" in title.lower()
    )

    fm: dict[str, Any] = {
        "title": redact_secrets(title),
        "date": utc_now_iso()[:10],
        "lang": locale,
        "bibliography": "references.csl.json",
        "format": {
            "html": "default",
            "docx": "default",
            "jats": "default",
        },
    }
    fm_yaml = yaml.safe_dump(fm, allow_unicode=True, sort_keys=False, default_flow_style=False)
    is_tr = locale == "tr"

    lines: list[str] = [
        "---",
        fm_yaml.rstrip("\n"),
        "---",
        "",
    ]

    if has_synthetic:
        if is_tr:
            lines.extend(
                [
                    "::: {.callout-warning}",
                    "## SENTETİK / synthetic_demo Uyarısı",
                    "Bu Quarto taslağı sentetik tanıtım verileri içerir; gerçek deneysel "
                    "bulgu yerine kullanılmamalıdır.",
                    ":::",
                    "",
                ]
            )
        else:
            lines.extend(
                [
                    "::: {.callout-warning}",
                    "## SYNTHETIC / synthetic_demo Notice",
                    "This Quarto manuscript bundle contains synthetic demonstration records; "
                    "do not submit as real empirical results.",
                    ":::",
                    "",
                ]
            )

    # Abstract / Summary
    lines.append("## Özet" if is_tr else "## Abstract")
    lines.append("")
    verified_cnt = sum(1 for s in catalog.sources if not is_source_blocked(s))
    if is_tr:
        lines.append(
            f"Bu Quarto elyazması paketi `{cfg.workspace_id}` çalışma alanından "
            f"(`{cfg.active_pack.pack_id}`, stil: `{csl_style}`) deterministik olarak "
            f"üretilmiştir. Katalogda {verified_cnt} doğrulanmış kaynak, "
            f"{len(evidence_list)} kanıt birimi ve {len(claims_list)} iddia bulunmaktadır."
        )
    else:
        lines.append(
            f"This Quarto manuscript bundle was deterministically generated from workspace "
            f"`{cfg.workspace_id}` (`{cfg.active_pack.pack_id}`, style: `{csl_style}`). "
            f"It synthesizes {verified_cnt} verified sources, {len(evidence_list)} anchored "
            f"evidence units, and {len(claims_list)} atomic claims."
        )
    lines.append("")

    # Methods & PRISMA Figure
    lines.append("## Yöntem ve PRISMA 2020 Akışı" if is_tr else "## Methods and PRISMA 2020 Flow")
    lines.append("")
    if "prisma-flow.svg" in figures_copied:
        caption = (
            "PRISMA 2020 çift-dal akış diyagramı."
            if is_tr
            else "PRISMA 2020 dual-branch flow diagram."
        )
        lines.append(f"![{caption}](figures/prisma-flow.svg){{#fig-prisma}}")
        lines.append("")
    else:
        lines.append(
            "Kaynak doğrulama, kanıt çapalama ve eleştirel değerlendirme deterministik "
            "`research-intel` çekirdeği ile yürütülmüştür."
            if is_tr
            else "Source verification, evidence anchoring, and critical appraisal were executed "
            "via the deterministic `research-intel` kernel."
        )
        lines.append("")

    # Results & Grounded Claims
    lines.append(
        "## Bulgular ve Kanıta Dayalı İddialar" if is_tr else "## Results and Grounded Claims"
    )
    lines.append("")
    if claims_list:
        for clm in claims_list:
            cite_tokens: list[str] = []
            seen_ck: set[str] = set()
            for lk in clm.evidence_links:
                ev = evidence_by_id.get(lk.evidence_id)
                if ev is None:
                    continue
                src = sources_by_id.get(ev.source_id)
                if src is None:
                    continue
                if not include_blocked and is_source_blocked(src):
                    continue
                if src.citekey not in seen_ck:
                    seen_ck.add(src.citekey)
                    cite_tokens.append(f"@{src.citekey}")
            cite_str = f" [{'; '.join(cite_tokens)}]" if cite_tokens else ""
            lines.append(
                f"- **{clm.claim_id}** (`{clm.strongest_evidence_tier.value}`, "
                f"`{clm.entailment.status.value}`): {redact_secrets(clm.statement)}{cite_str}"
            )
    else:
        lines.append(
            "_Henüz kayıtlı iddia bulunmuyor._" if is_tr else "_No claims registered yet._"
        )
    lines.append("")

    # Synthesis Contradictions & Gaps if present
    try:
        from research_intel.knowledge.synthesis_graph import load_synthesis_graph

        graph = load_synthesis_graph(ws)
    except Exception:  # noqa: BLE001
        graph = None
    if graph is not None and (graph.edges or graph.gaps):
        lines.append(
            "## Sentez Grafı ve Araştırma Boşlukları"
            if is_tr
            else "## Synthesis Graph and Research Gaps"
        )
        lines.append("")
        for edge in graph.edges:
            axis = f" ({edge.difference_axis})" if edge.difference_axis else ""
            lines.append(
                f"- `{edge.from_id}` **{edge.relation}**{axis} `{edge.to_id}`: "
                f"{redact_secrets(edge.reason)}"
            )
        if graph.gaps:
            lines.append("")
            for gap in graph.gaps:
                lines.append(
                    f"- **Gap `{gap.gap_id}`** (`{gap.priority}`): {redact_secrets(gap.statement)}"
                )
        lines.append("")

    # Critical Appraisal summary if present
    appraisal_path = ws.sources_dir / "appraisal.jsonl"
    if appraisal_path.is_file():
        try:
            rows = read_jsonl(appraisal_path)
        except Exception:  # noqa: BLE001
            rows = []
        if rows:
            lines.append(
                "## Eleştirel Değerlendirme Özeti" if is_tr else "## Critical Appraisal Summary"
            )
            lines.append("")
            lines.append("| Study | Tool | Overall Judgment |")
            lines.append("| :--- | :--- | :--- |")
            for row in rows:
                label = str(row.get("study_label") or row.get("source_id") or "-")
                tool = str(row.get("tool") or "-")
                overall = str(row.get("overall_judgment") or "-")
                lines.append(f"| {redact_secrets(label)} | `{tool}` | `{overall}` |")
            lines.append("")

    # Additional figures
    extra_figs = [f for f in figures_copied if f != "prisma-flow.svg"]
    if extra_figs:
        lines.append("## Şekiller" if is_tr else "## Figures")
        lines.append("")
        for fname in extra_figs:
            fid = _safe_fig_id(fname)
            lines.append(f"![{fname}](figures/{fname}){{#fig-{fid}}}")
            lines.append("")

    # Provenance footer
    prov_chain = verify_provenance_chain(ws)
    lines.append("## Tekrarlanabilirlik ve Köken" if is_tr else "## Reproducibility and Provenance")
    lines.append("")
    head_sha = str(prov_chain.get("head_sha256") or "none")
    lines.append(
        f"- Provenance SHA-256 Chain: `ok={prov_chain.get('ok')}`, "
        f"`events={prov_chain.get('events_total', 0)}`, `head={head_sha}`"
    )
    lines.append("")

    # References section
    lines.append("## Kaynakça" if is_tr else "## References")
    lines.append("")
    lines.append("::: {#refs}")
    lines.append(":::")
    lines.append("")

    return "\n".join(lines), len(claims_list), len(evidence_list)


def export_quarto_bundle(
    ws: Workspace,
    out_dir: Path | str | None = None,
    *,
    title: str | None = None,
    csl_style: str = "apa",
    include_blocked: bool = False,
) -> QuartoBundle:
    """Export a reproducible Quarto manuscript bundle (``_quarto.yml``, ``index.qmd``,
    ``references.csl.json``, ``figures/``).
    """
    if csl_style not in SUPPORTED_QUARTO_STYLES:
        raise ValueError(
            f"Unsupported Quarto CSL style {csl_style!r}; expected one of "
            f"{', '.join(SUPPORTED_QUARTO_STYLES)}."
        )

    raw_target = Path(out_dir) if out_dir is not None else (ws.outputs_dir / "quarto-manuscript")
    if raw_target.is_symlink():
        raise PathEscapeError(f"Quarto bundle target must not be a symlink: {raw_target}")
    target_dir = raw_target.resolve()
    target_dir.mkdir(parents=True, exist_ok=True)

    figures_raw = target_dir / "figures"
    _guard_no_symlink(figures_raw)
    figures_dir = resolve_safe_path(target_dir, "figures")
    figures_dir.mkdir(parents=True, exist_ok=True)

    cfg = ws.load_config()
    catalog = ws.load_catalog()
    resolved_title = (title or "").strip() or cfg.title
    resolved_locale = cfg.locale

    blocked_sources = [rec for rec in catalog.sources if is_source_blocked(rec)]
    excluded_blocked_count = 0 if include_blocked else len(blocked_sources)
    csl_items = export_csl_json(catalog, include_blocked=include_blocked)

    _guard_no_symlink(target_dir / "references.csl.json")
    bib_path = resolve_safe_path(target_dir, "references.csl.json")
    write_json(bib_path, csl_items)

    figures_copied = _copy_workspace_figures(ws, figures_dir, resolved_locale)

    _guard_no_symlink(target_dir / "_quarto.yml")
    quarto_yml_path = resolve_safe_path(target_dir, "_quarto.yml")
    yml_text = _render_quarto_yml(resolved_title, resolved_locale, csl_style)
    write_text_utf8(quarto_yml_path, yml_text)

    _guard_no_symlink(target_dir / "index.qmd")
    index_qmd_path = resolve_safe_path(target_dir, "index.qmd")
    qmd_text, claims_cnt, evidence_cnt = _render_index_qmd(
        ws,
        title=resolved_title,
        locale=resolved_locale,
        csl_style=csl_style,
        figures_copied=figures_copied,
        include_blocked=include_blocked,
    )
    write_text_utf8(index_qmd_path, qmd_text)

    warnings: list[CliMessage] = []
    if excluded_blocked_count > 0:
        retracted_n = sum(
            1 for s in blocked_sources if s.evidence_tier == EvidenceTier.RETRACTED_BLOCKED
        )
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_EXCLUDED",
                message=(
                    f"Excluded {excluded_blocked_count} blocked source(s) "
                    f"(retracted={retracted_n}) from references.csl.json."
                ),
            )
        )
    elif include_blocked and blocked_sources:
        warnings.append(
            CliMessage(
                code="BLOCKED_SOURCES_INCLUDED",
                message=(
                    f"Quarto bibliography includes {len(blocked_sources)} blocked source(s) "
                    "via --include-blocked."
                ),
                remediation="Do not cite blocked sources in submission deliverables.",
            )
        )

    hasher = hashlib.sha256()
    for rel_file in sorted(
        [
            "_quarto.yml",
            "index.qmd",
            "references.csl.json",
            *(f"figures/{name}" for name in figures_copied),
        ]
    ):
        file_path = resolve_safe_path(target_dir, rel_file)
        hasher.update(rel_file.encode("utf-8"))
        hasher.update(b"\x00")
        hasher.update(file_path.read_bytes())
        hasher.update(b"\n")
    manifest_sha256 = hasher.hexdigest()

    prov = record_event(
        ws,
        activity_type="export_artifact",
        tool_name="ri interop quarto-bundle",
        output_sha256=manifest_sha256,
        summary_note=redact_secrets(
            f"Exported Quarto manuscript bundle to {target_dir.name} "
            f"(refs={len(csl_items)}, claims={claims_cnt}, figures={len(figures_copied)})."
        )[:480],
    )

    return QuartoBundle(
        out_dir=target_dir,
        quarto_yml_path=quarto_yml_path,
        index_qmd_path=index_qmd_path,
        bibliography_path=bib_path,
        figures_dir=figures_dir,
        title=resolved_title,
        locale=resolved_locale,
        csl_style=csl_style,
        bibliography_entries_count=len(csl_items),
        excluded_blocked_count=excluded_blocked_count,
        claims_count=claims_cnt,
        evidence_count=evidence_cnt,
        figures_copied=figures_copied,
        manifest_sha256=manifest_sha256,
        warnings=warnings,
        provenance_event_id=prov.prov_id,
    )


__all__ = [
    "QuartoBundle",
    "SUPPORTED_QUARTO_STYLES",
    "export_quarto_bundle",
]
