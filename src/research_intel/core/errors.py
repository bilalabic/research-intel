"""Unified backward-compatible exception hierarchy with deterministic exit codes & redaction."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from research_intel.core.security import redact_secrets
from research_intel.schemas.common import CliMessage, ExitCode


def _redact_value(value: Any) -> Any:
    if isinstance(value, str):
        return redact_secrets(value)
    if isinstance(value, Mapping):
        return {str(k): _redact_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [_redact_value(item) for item in value]
    return value


class ResearchIntelError(Exception):
    """Canonical base exception carrying a structured code, CLI exit code, and safe message."""

    default_code: str = "ERROR"
    default_exit_code: ExitCode = ExitCode.ERROR

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: int | ExitCode | None = None,
        source_id: str | None = None,
        remediation: str | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        safe_message = redact_secrets(str(message))
        super().__init__(safe_message)
        self.message: str = safe_message
        self.code: str = (code or self.default_code).strip() or self.default_code
        self.exit_code: ExitCode = (
            exit_code
            if isinstance(exit_code, ExitCode)
            else ExitCode(int(exit_code))
            if exit_code is not None
            else self.default_exit_code
        )
        self.source_id: str | None = source_id
        self.remediation: str | None = (
            redact_secrets(remediation) if remediation is not None else None
        )
        self.details: dict[str, Any] = _redact_value(dict(details)) if details else {}

    def to_cli_message(self) -> CliMessage:
        """Convert this exception into a secret-redacted ``CliMessage`` for CLI envelopes."""
        safe_msg = redact_secrets(self.message).strip() or self.code
        safe_remediation = (
            redact_secrets(self.remediation) if self.remediation is not None else None
        )
        return CliMessage(
            code=self.code,
            message=safe_msg,
            source_id=self.source_id,
            remediation=safe_remediation,
            details=_redact_value(self.details) if self.details else {},
        )


class IntegrityBlockedError(ResearchIntelError):
    """Fail-closed scientific integrity or capability-gate block (exit code 4)."""

    default_code: str = "INTEGRITY_BLOCKED"
    default_exit_code: ExitCode = ExitCode.GATE_BLOCKED


class UsageOrSchemaError(ResearchIntelError, ValueError):
    """Schema, argument, input, or domain-pack usage error (exit code 2, subclasses ValueError)."""

    default_code: str = "USAGE_OR_SCHEMA_ERROR"
    default_exit_code: ExitCode = ExitCode.USAGE_ERROR


class TransientNetworkError(ResearchIntelError):
    """Retryable upstream network / HTTP 429 / timeout failure (exit code 3)."""

    default_code: str = "TRANSIENT_NETWORK_ERROR"
    default_exit_code: ExitCode = ExitCode.TRANSIENT_ERROR


class OptionalDependencyError(ResearchIntelError, ImportError):
    """Missing optional extra dependency error (exit code 2, subclasses ImportError)."""

    default_code: str = "OPTIONAL_DEPENDENCY_MISSING"
    default_exit_code: ExitCode = ExitCode.USAGE_ERROR

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: int | ExitCode | None = None,
        source_id: str | None = None,
        remediation: str | None = None,
        details: Mapping[str, Any] | None = None,
        package: str | None = None,
        extra: str | None = None,
    ) -> None:
        merged_details: dict[str, Any] = dict(details) if details else {}
        if package:
            merged_details.setdefault("package", package)
        if extra:
            merged_details.setdefault("extra", extra)
        effective_remediation = remediation
        if effective_remediation is None and extra:
            effective_remediation = f"Install optional extra with: uv sync --extra {extra}"
        super().__init__(
            message,
            code=code,
            exit_code=exit_code,
            source_id=source_id,
            remediation=effective_remediation,
            details=merged_details or None,
        )
        self.package = package
        self.extra = extra


__all__ = [
    "IntegrityBlockedError",
    "OptionalDependencyError",
    "ResearchIntelError",
    "TransientNetworkError",
    "UsageOrSchemaError",
]
