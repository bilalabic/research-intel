"""Guided non-interactive onboarding & next-steps engine powering ``ri quickstart``."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


def build_next_steps(
    pack_id: str,
    *,
    locale: str = "tr",
    first_stage: str | None = None,
    workspace_dir: str | None = None,
) -> list[str]:
    """Build compact next-step ``ri`` CLI commands after ``ri init``."""
    ws_flag = f" --workspace {workspace_dir}" if workspace_dir else ""
    stage_flag = f" --stage {first_stage}" if first_stage else ""
    if pack_id == "literature-review":
        query_ph = "<konu>" if locale == "tr" else "<topic>"
        return [
            f"ri status{ws_flag}",
            f'ri discover search "{query_ph}" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri screen prepare --stage title_abstract --slot a{ws_flag} --json",
            f"ri export prisma-flow --format both --locale {locale}{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
        ]
    if locale == "tr":
        return [
            f"ri status{ws_flag}",
            f'ri discover search "<konu>" --save{ws_flag} --json',
            f"ri verify catalog{ws_flag} --json",
            f"ri pack check{stage_flag}{ws_flag}",
        ]
    return [
        f"ri status{ws_flag}",
        f'ri discover search "<topic>" --save{ws_flag} --json',
        f"ri verify catalog{ws_flag} --json",
        f"ri pack check{stage_flag}{ws_flag}",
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
    from research_intel.core.workspace import Workspace
    from research_intel.packs.registry import get_pack, list_packs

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

    pack_id = pack or detected_pack or "tubitak-2209a"
    resolved_locale = locale or detected_locale or "tr"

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

    is_prisma = manifest.pack_id == "literature-review"
    query_token = "<sorgu>" if resolved_locale == "tr" else "<query>"

    if ws is None:
        steps: list[dict[str, Any]] = [
            {
                "step": 1,
                "goal": (
                    "Initialize workspace"
                    if resolved_locale == "en"
                    else "Çalışma alanını oluştur"
                ),
                "command": (
                    f"ri init ./my-study --pack {manifest.pack_id} "
                    f"--locale {resolved_locale} --with-templates"
                ),
            },
            {
                "step": 2,
                "goal": (
                    "Verify environment & tools"
                    if resolved_locale == "en"
                    else "Ortam sağlığını doğrula"
                ),
                "command": "ri doctor --workspace ./my-study",
            },
            {
                "step": 3,
                "goal": (
                    "Discover & verify sources (CG2)"
                    if resolved_locale == "en"
                    else "Kaynak tara ve doğrula (CG2)"
                ),
                "command": (
                    f'ri discover search "{query_token}" --save --workspace ./my-study --json'
                ),
            },
        ]
        if is_prisma:
            steps.extend(
                [
                    {
                        "step": 4,
                        "goal": (
                            "Run PRISMA 2020 dual screening"
                            if resolved_locale == "en"
                            else "PRISMA 2020 çift tarama yürüt"
                        ),
                        "command": (
                            "ri screen prepare --stage title_abstract --slot a "
                            "--workspace ./my-study --json"
                        ),
                    },
                    {
                        "step": 5,
                        "goal": (
                            "Export PRISMA 2020 flow & validate pack (CG5)"
                            if resolved_locale == "en"
                            else "PRISMA 2020 akış şemasını dışa aktar ve paketi denetle (CG5)"
                        ),
                        "command": (
                            f"ri export prisma-flow --format both --locale {resolved_locale} "
                            "--workspace ./my-study --json"
                        ),
                    },
                ]
            )
        else:
            steps.append(
                {
                    "step": 4,
                    "goal": (
                        "Run capability gates & pack check"
                        if resolved_locale == "en"
                        else "Kapıları ve paket kurallarını denetle"
                    ),
                    "command": (
                        f"ri pack check --stage {first_stage} --workspace ./my-study"
                        if first_stage
                        else "ri check gates --workspace ./my-study"
                    ),
                }
            )
    elif is_prisma:
        steps = [
            {
                "step": 1,
                "goal": (
                    "Check workspace & gates"
                    if resolved_locale == "en"
                    else "Durumu ve kapıları görüntüle"
                ),
                "command": "ri status",
            },
            {
                "step": 2,
                "goal": (
                    "Discover sources & log search (CG2)"
                    if resolved_locale == "en"
                    else "Kaynak tara ve tarama günlüğünü kaydet (CG2)"
                ),
                "command": f'ri discover search "{query_token}" --save --json',
            },
            {
                "step": 3,
                "goal": (
                    "Verify catalog sources (CG2)"
                    if resolved_locale == "en"
                    else "Katalog kaynaklarını doğrula (CG2)"
                ),
                "command": "ri verify catalog --json",
            },
            {
                "step": 4,
                "goal": (
                    "Run PRISMA dual screening (Slot A/B + human tie-break)"
                    if resolved_locale == "en"
                    else "PRISMA çift tarama yürüt (Slot A/B + insan hakem)"
                ),
                "command": "ri screen prepare --stage title_abstract --slot a --json",
            },
            {
                "step": 5,
                "goal": (
                    "Export PRISMA 2020 flow diagram"
                    if resolved_locale == "en"
                    else "PRISMA 2020 akış diyagramını dışa aktar"
                ),
                "command": f"ri export prisma-flow --format both --locale {resolved_locale} --json",
            },
            {
                "step": 6,
                "goal": (
                    "Validate PRISMA Domain Pack (CG5)"
                    if resolved_locale == "en"
                    else "PRISMA paket kurallarını doğrula (CG5)"
                ),
                "command": (
                    f"ri pack check --stage {first_stage}" if first_stage else "ri pack check"
                ),
            },
        ]
    else:
        steps = [
            {
                "step": 1,
                "goal": (
                    "Check workspace & gates"
                    if resolved_locale == "en"
                    else "Durumu ve kapıları görüntüle"
                ),
                "command": "ri status",
            },
            {
                "step": 2,
                "goal": (
                    "Discover & save candidate sources (CG2)"
                    if resolved_locale == "en"
                    else "Aday kaynakları tara ve kaydet (CG2)"
                ),
                "command": f'ri discover search "{query_token}" --save --json',
            },
            {
                "step": 3,
                "goal": (
                    "Verify catalog sources (CG2)"
                    if resolved_locale == "en"
                    else "Katalog kaynaklarını doğrula (CG2)"
                ),
                "command": "ri verify catalog --json",
            },
            {
                "step": 4,
                "goal": (
                    "Ingest PDF/JATS & link evidence (CG3)"
                    if resolved_locale == "en"
                    else "Tam metin al ve kanıt bağla (CG3)"
                ),
                "command": "ri ingest pdf <file.pdf> --source-id <src-id> --json",
            },
            {
                "step": 5,
                "goal": (
                    "Audit claims & synthesis graph (CG4)"
                    if resolved_locale == "en"
                    else "İddia ve sentez grafını denetle (CG4)"
                ),
                "command": "ri synthesis validate --input <graph.json> --out outputs/synthesis.md",
            },
            {
                "step": 6,
                "goal": (
                    "Validate active Domain Pack (CG5)"
                    if resolved_locale == "en"
                    else "Aktif paket kurallarını doğrula (CG5)"
                ),
                "command": (
                    f"ri pack check --stage {first_stage}" if first_stage else "ri pack check"
                ),
            },
        ]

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
