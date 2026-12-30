"""Guided non-interactive onboarding & next-steps engine powering ``ri quickstart``."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def _format_ws_flag(workspace_dir: str | None) -> str:
    if not workspace_dir:
        return ""
    token = f'"{workspace_dir}"' if any(ch.isspace() for ch in workspace_dir) else workspace_dir
    return f" --workspace {token}"


def build_next_steps(
    pack_id: str,
    *,
    locale: str = "tr",
    first_stage: str | None = None,
    workspace_dir: str | None = None,
) -> list[str]:
    """Build compact pack-aware next-step ``ri`` CLI commands after ``ri init``."""
    ws_flag = _format_ws_flag(workspace_dir)
    stage_flag = f" --stage {first_stage}" if first_stage else ""
    query_ph = "<konu>" if locale == "tr" else "<topic>"

    if pack_id == "literature-review":
        return [
            f"ri status{ws_flag}",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri screen init-rubric --input <rubric.json>{ws_flag} --json",
            f"ri screen prepare --stage title_abstract --slot a --prioritize{ws_flag} --json",
            f"ri appraisal list{ws_flag} --json",
            f"ri export prisma-flow --format both --locale {locale}{ws_flag} --json",
            f"ri check all --strict{ws_flag} --json",
        ]
    if pack_id == "tubitak-2209a":
        return [
            f"ri status{ws_flag}",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
            f'ri tr-discover trdizin "{query_ph}" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
            f"ri check all --strict{ws_flag} --json",
        ]
    if pack_id == "journal-article":
        return [
            f"ri status{ws_flag}",
            f"ri config set --input <style-config.json>{ws_flag} --json",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri stats meta --input <meta.json>{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
            f"ri check all --strict{ws_flag} --json",
        ]
    if pack_id == "thesis":
        steps = [
            f"ri status{ws_flag}",
            f"ri config set --input <thesis-config.json>{ws_flag} --json",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
        ]
        if locale == "tr":
            steps.append(f'ri tr-discover trdizin "{query_ph}" --save{ws_flag} --json')
        steps.extend(
            [
                f"ri verify catalog{ws_flag} --json",
                f"ri pack check{stage_flag}{ws_flag}",
                f"ri check all --strict{ws_flag} --json",
            ]
        )
        return steps
    if pack_id == "grant-proposal":
        return [
            f"ri status{ws_flag}",
            f"ri config set --input <grant-config.json>{ws_flag} --json",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
            f"ri check all --strict{ws_flag} --json",
        ]
    return [
        f"ri status{ws_flag}",
        f'ri discover search "{query_ph}" --save{ws_flag} --json',
        f"ri verify catalog{ws_flag} --json",
        f"ri pack check{stage_flag}{ws_flag}",
        f"ri check all --strict{ws_flag} --json",
    ]


def _step(step_no: int, goal_en: str, goal_tr: str, command: str, *, locale: str) -> dict[str, Any]:
    return {
        "step": step_no,
        "goal": goal_en if locale == "en" else goal_tr,
        "command": command,
    }


def _build_pack_quickstart_steps(
    pack_id: str,
    *,
    locale: str,
    first_stage: str | None,
    ws_detected: bool,
) -> list[dict[str, Any]]:
    """Build Day-1 -> Submission guided steps specialized for all 5 built-in Domain Packs."""
    query_token = "<sorgu>" if locale == "tr" else "<query>"
    ws_flag = "" if ws_detected else " --workspace ./my-study"
    stage_flag = f" --stage {first_stage}" if first_stage else ""

    raw_steps: list[tuple[str, str, str]] = []
    if not ws_detected:
        raw_steps.extend(
            [
                (
                    "Initialize workspace",
                    "Çalışma alanını oluştur",
                    f"ri init ./my-study --pack {pack_id} --locale {locale} --with-templates",
                ),
                (
                    "Verify environment & tools",
                    "Ortam sağlığını doğrula",
                    "ri doctor --workspace ./my-study",
                ),
            ]
        )
    else:
        raw_steps.append(
            (
                "Check workspace & gates",
                "Durumu ve kapıları görüntüle",
                "ri status",
            )
        )

    if pack_id == "literature-review":
        raw_steps.extend(
            [
                (
                    "Discover sources & log search (CG2)",
                    "Kaynak tara ve tarama günlüğünü kaydet (CG2)",
                    f'ri discover search "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Verify catalog sources (CG2)",
                    "Katalog kaynaklarını doğrula (CG2)",
                    f"ri verify catalog{ws_flag} --json",
                ),
                (
                    "Define screening rubric & run SAFE priority dual screening",
                    "Eleme rubriğini tanımla ve SAFE öncelikli çift tarama yürüt",
                    (
                        "ri screen prepare --stage title_abstract --slot a --prioritize"
                        f"{ws_flag} --json"
                    ),
                ),
                (
                    "Run RoB 2 / ROBINS-I v2 / QUADAS-2 appraisal & GRADE certainty",
                    "RoB 2 / ROBINS-I v2 / QUADAS-2 değerlendirmesi ve GRADE kesinliği üret",
                    f"ri appraisal grade --input <grade.json>{ws_flag} --json",
                ),
                (
                    "Run FE/RE meta-analysis with Forest & Funnel plots",
                    "FE/RE meta-analiz ile Forest ve Funnel grafikleri üret",
                    f"ri stats meta --input <meta.json>{ws_flag} --json",
                ),
                (
                    "Export PRISMA 2020 dual-branch flow diagram",
                    "PRISMA 2020 akış diyagramını dışa aktar",
                    f"ri export prisma-flow --format both --locale {locale}{ws_flag} --json",
                ),
                (
                    "Run living-watch, pack check & full pre-submission audit (CG5)",
                    "Living-watch, paket denetimi ve tam teslim öncesi kontrolü yürüt (CG5)",
                    f"ri check all{stage_flag} --strict{ws_flag} --json",
                ),
            ]
        )
    elif pack_id == "tubitak-2209a":
        raw_steps.extend(
            [
                (
                    "Discover international & Turkish literature (CG2)",
                    "Uluslararası ve Türkçe (TR Dizin) literatür tara (CG2)",
                    f'ri discover search "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Search TR Dizin & verify catalog sources (CG2)",
                    "TR Dizin tara ve katalog kaynaklarını doğrula (CG2)",
                    f'ri tr-discover trdizin "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Verify catalog & watch official 2209-A call rules",
                    "Kataloğu doğrula ve güncel 2209-A çağrı belgelerini kontrol et",
                    f"ri verify catalog{ws_flag} --json",
                ),
                (
                    "Ingest PDF/JATS & link evidence (CG3)",
                    "Tam metin ayrıştır ve kanıt bağla (CG3)",
                    f"ri ingest pdf <file.pdf> --source-id <src-id>{ws_flag} --json",
                ),
                (
                    "Validate 2209-A proposal / TYBS rules (CG5)",
                    "2209-A öneri ve TYBS kurallarını denetle (CG5)",
                    f"ri pack check --stage tybs --strict{ws_flag}",
                ),
                (
                    "Run full pre-submission audit & export AI disclosure",
                    "Tam teslim öncesi denetim yürüt ve ÜYZ beyanı hazırla",
                    f"ri check all --strict{ws_flag} --json",
                ),
            ]
        )
    elif pack_id == "journal-article":
        raw_steps.extend(
            [
                (
                    "Configure journal style profile (apa7/ieee/vancouver)",
                    "Dergi stil profilini yapılandır (apa7/ieee/vancouver)",
                    f"ri config set --input <style-config.json>{ws_flag} --json",
                ),
                (
                    "Discover & verify sources (CG2)",
                    "Kaynak tara ve doğrula (CG2)",
                    f'ri discover search "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Verify catalog & ingest full texts (CG2/CG3)",
                    "Kataloğu doğrula ve tam metinleri ayrıştır (CG2/CG3)",
                    f"ri verify catalog{ws_flag} --json",
                ),
                (
                    "Run statistical tests / meta-analysis & appraisal",
                    "İstatistik / meta-analiz ve eleştirel değerlendirme yürüt",
                    f"ri stats meta --input <meta.json>{ws_flag} --json",
                ),
                (
                    "Validate IMRaD pack & full pre-submission checks (CG4/CG5)",
                    "IMRaD paketini ve tüm teslim öncesi kontrolleri doğrula (CG4/CG5)",
                    f"ri check all{stage_flag} --strict{ws_flag} --json",
                ),
            ]
        )
    elif pack_id == "thesis":
        raw_steps.extend(
            [
                (
                    "Configure degree & bilingual thesis metadata",
                    "Tez derecesi ve iki dilli üst veriyi yapılandır",
                    f"ri config set --input <thesis-config.json>{ws_flag} --json",
                ),
                (
                    "Discover & save candidate sources (CG2)",
                    "Aday kaynakları tara ve kaydet (CG2)",
                    f'ri discover search "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Verify catalog & ingest full texts (CG2/CG3)",
                    "Kataloğu doğrula ve tam metinleri ayrıştır (CG2/CG3)",
                    f"ri verify catalog{ws_flag} --json",
                ),
                (
                    "Validate synthesis graph & claims (CG4)",
                    "Sentez grafını ve iddiaları denetle (CG4)",
                    (
                        "ri synthesis validate --input <graph.json> "
                        f"--out outputs/synthesis.md{ws_flag}"
                    ),
                ),
                (
                    "Validate thesis chapters & full pre-submission checks (CG5)",
                    "Tez bölümlerini ve tüm teslim öncesi kontrolleri doğrula (CG5)",
                    f"ri check all{stage_flag} --strict{ws_flag} --json",
                ),
            ]
        )
    elif pack_id == "grant-proposal":
        raw_steps.extend(
            [
                (
                    "Configure budget cap & project duration (max_months)",
                    "Bütçe üst sınırı ve proje süresini (max_months) yapılandır",
                    f"ri config set --input <grant-config.json>{ws_flag} --json",
                ),
                (
                    "Discover & verify supporting literature (CG2)",
                    "Destekleyici literatürü tara ve doğrula (CG2)",
                    f'ri discover search "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Verify catalog & link evidence (CG2/CG3)",
                    "Kataloğu doğrula ve kanıt bağla (CG2/CG3)",
                    f"ri verify catalog{ws_flag} --json",
                ),
                (
                    "Validate grant work-packages, budget & full checks (CG5)",
                    "İş paketleri, bütçe ve tam teslim öncesi kontrolleri doğrula (CG5)",
                    f"ri check all{stage_flag} --strict{ws_flag} --json",
                ),
            ]
        )
    else:
        raw_steps.extend(
            [
                (
                    "Discover & save candidate sources (CG2)",
                    "Aday kaynakları tara ve kaydet (CG2)",
                    f'ri discover search "{query_token}" --save{ws_flag} --json',
                ),
                (
                    "Verify catalog sources (CG2)",
                    "Katalog kaynaklarını doğrula (CG2)",
                    f"ri verify catalog{ws_flag} --json",
                ),
                (
                    "Ingest PDF/JATS & link evidence (CG3)",
                    "Tam metin al ve kanıt bağla (CG3)",
                    f"ri ingest pdf <file.pdf> --source-id <src-id>{ws_flag} --json",
                ),
                (
                    "Validate active Domain Pack & full audit (CG5)",
                    "Aktif paket kurallarını ve tam denetimi doğrula (CG5)",
                    f"ri check all{stage_flag} --strict{ws_flag} --json",
                ),
            ]
        )

    return [
        _step(idx, goal_en, goal_tr, cmd, locale=locale)
        for idx, (goal_en, goal_tr, cmd) in enumerate(raw_steps, start=1)
    ]


@dataclass
class QuickstartReport:
    """Structured onboarding guidance returned by :func:`run_quickstart`."""

    ok: bool
    exit_code: int
    workspace_id: str | None = None
    locale: str | None = None
    capability_gates: dict[str, str] | None = None
    pack_id: str = ""
    display_name: str = ""
    pack_version: str = ""
    default_rules: str = ""
    workspace_detected: bool = False
    workspace_root: str | None = None
    stages: list[str] = field(default_factory=list)
    current_stage: str | None = None
    templates: list[str] = field(default_factory=list)
    steps: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)


def run_quickstart(
    *,
    workspace: Path | str | None = None,
    pack: str | None = None,
    locale: str | None = None,
) -> QuickstartReport:
    """Compute guided workflow steps tailored to an active workspace and/or Domain Pack."""
    from research_intel.core.pack_registry import get_pack, list_packs
    from research_intel.core.workspace import Workspace

    ws: Workspace | None = None
    ws_id: str | None = None
    gates: dict[str, str] | None = None
    detected_pack: str | None = None
    detected_locale: str | None = None
    current_stage: str | None = None

    if workspace is not None:
        try:
            ws = Workspace.open(workspace)
        except FileNotFoundError as exc:
            return QuickstartReport(
                ok=False,
                exit_code=2,
                errors=[
                    {
                        "code": "WORKSPACE_NOT_FOUND",
                        "message": str(exc),
                        "remediation": (
                            "Run 'ri init <dir>' or omit '--workspace' for general setup steps."
                        ),
                    }
                ],
            )
    else:
        found = Workspace.find_root()
        if found is not None:
            ws = Workspace(found)

    if ws is not None:
        try:
            cfg = ws.load_config()
            ws_id = cfg.workspace_id
            detected_pack = cfg.active_pack.pack_id
            detected_locale = cfg.locale
            state = ws.load_state()
            gates = state.capability_gates.as_status_dict()
            if state.pack_stage is not None:
                current_stage = state.pack_stage.current_stage
        except Exception:  # noqa: BLE001
            pass

    resolved_locale = locale or detected_locale or "tr"
    default_pack = "journal-article" if resolved_locale == "en" else "tubitak-2209a"
    pack_id = pack or detected_pack or default_pack

    ws_root = ws.root if ws is not None else None
    try:
        manifest = get_pack(pack_id, workspace_root=ws_root)
    except (FileNotFoundError, ValueError) as exc:
        avail = ", ".join(m.pack_id for m in list_packs(workspace_root=ws_root))
        return QuickstartReport(
            ok=False,
            exit_code=2,
            errors=[
                {
                    "code": "PACK_NOT_FOUND",
                    "message": str(exc),
                    "remediation": (
                        f"Choose a valid pack with '--pack <id>'. Installed packs: {avail}."
                    ),
                }
            ],
        )

    stages = [s.id for s in manifest.workflow_stages.stages] if manifest.workflow_stages else []
    first_stage = current_stage or (stages[0] if stages else None)
    templates = [t.path for t in manifest.templates]

    steps = _build_pack_quickstart_steps(
        manifest.pack_id,
        locale=resolved_locale,
        first_stage=first_stage,
        ws_detected=ws is not None,
    )

    return QuickstartReport(
        ok=True,
        exit_code=0,
        workspace_id=ws_id,
        locale=resolved_locale,
        capability_gates=gates,
        pack_id=manifest.pack_id,
        display_name=manifest.display_name,
        pack_version=manifest.version,
        default_rules=manifest.default_rules,
        workspace_detected=ws is not None,
        workspace_root=str(ws.root) if ws is not None else None,
        stages=stages,
        current_stage=first_stage,
        templates=templates,
        steps=steps,
    )


def format_quickstart_human(report: QuickstartReport) -> str:
    """Render a :class:`QuickstartReport` into human-readable CLI output."""
    from research_intel.core.cli_envelope import (
        render_gates_table,
        render_kv,
        render_table,
    )

    header = f"[OK] ri quickstart - {report.display_name} ({report.pack_id})"
    lines = [
        header,
        render_kv(
            [
                ("workspace", report.workspace_root or "(not initialized yet)"),
                ("pack_id", f"{report.pack_id} v{report.pack_version}"),
                ("default_rules", report.default_rules),
                ("locale", report.locale or "tr"),
                ("stages", " -> ".join(report.stages) if report.stages else "-"),
                ("templates", ", ".join(report.templates) if report.templates else "-"),
            ]
        ),
    ]
    if report.capability_gates:
        lines.append("  Current Capability Gates:")
        lines.append(render_gates_table(report.capability_gates, indent="    "))
    lines.append("  Guided Steps:")
    lines.append(
        render_table(
            ["#", "Goal", "Command"],
            [[s["step"], s["goal"], s["command"]] for s in report.steps],
            indent="    ",
            max_col_width=72,
        )
    )
    return "\n".join(lines)


__all__ = [
    "QuickstartReport",
    "build_next_steps",
    "format_quickstart_human",
    "run_quickstart",
]
