"""UTF-8 LF file I/O, atomic writes, JSONL helpers, PowerShell-safe structured input, SHA-256."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import sys
import tempfile
import time
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel

MAX_YAML_BYTES: int = 2 * 1024 * 1024  # 2 MiB safety bound for YAML inputs
_MAX_YAML_ALIAS_EXPANSIONS: int = 1000
_RETRYABLE_WINERRORS: frozenset[int] = frozenset({5, 32})


class _BoundedSafeLoader(yaml.SafeLoader):
    """SafeLoader subclass that bounds YAML alias dereferences against alias-bomb DoS."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._alias_count = 0

    def compose_node(self, parent: Any, index: Any) -> Any:
        if self.check_event(yaml.AliasEvent):
            self._alias_count += 1
            if self._alias_count > _MAX_YAML_ALIAS_EXPANSIONS:
                raise ValueError(
                    f"YAML input exceeds maximum alias expansions ({_MAX_YAML_ALIAS_EXPANSIONS})."
                )
        return super().compose_node(parent, index)


def safe_load_yaml(text: str, *, max_bytes: int = MAX_YAML_BYTES) -> Any:
    """Parse YAML safely with bounded input size (2 MiB default) and alias expansion limit."""
    encoded_len = len(text.encode("utf-8"))
    if encoded_len > max_bytes:
        raise ValueError(
            "YAML structured input exceeds maximum allowed size "
            f"({encoded_len} > {max_bytes} bytes)."
        )
    return yaml.load(text, Loader=_BoundedSafeLoader)


def _is_retryable_replace_error(exc: OSError) -> bool:
    winerror = getattr(exc, "winerror", None)
    if winerror is not None:
        return int(winerror) in _RETRYABLE_WINERRORS
    return isinstance(exc, PermissionError) and os.name == "nt"


def atomic_replace(
    src: Path | str,
    dst: Path | str,
    *,
    max_attempts: int = 5,
    base_delay_sec: float = 0.02,
) -> None:
    """Atomically replace ``dst`` with ``src``, retrying transient Windows WinError 5/32 locks."""
    attempts = max(1, int(max_attempts))
    delay = max(0.0, float(base_delay_sec))
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except OSError as exc:
            if attempt + 1 >= attempts or not _is_retryable_replace_error(exc):
                raise
            time.sleep(delay * (2**attempt))


@contextlib.contextmanager
def workspace_file_lock(
    lock_path: Path | str,
    timeout_sec: float = 10.0,
) -> Iterator[Path]:
    """Acquire an advisory cross-platform file lock on a ``.lock`` sibling file.

    Uses stdlib ``msvcrt.locking`` on Windows and ``fcntl.flock`` on POSIX. Never locks
    the target data file itself so atomic temp-file ``os.replace()`` remains safe on Windows.
    """
    raw = Path(lock_path)
    target = raw if raw.suffix == ".lock" else Path(f"{raw}.lock")
    target.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + max(0.0, float(timeout_sec))

    fh = target.open("a+b")
    locked = False
    try:
        sleep_sec = 0.01
        if os.name == "nt":
            import msvcrt

            while True:
                try:
                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                    locked = True
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise TimeoutError(
                            f"Timed out after {timeout_sec:.1f}s waiting for file lock: {target}"
                        ) from exc
                    time.sleep(sleep_sec)
                    sleep_sec = min(0.05, sleep_sec * 1.5)
        else:
            import fcntl

            while True:
                try:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError as exc:
                    if exc.errno not in {errno.EACCES, errno.EAGAIN} or (
                        time.monotonic() >= deadline
                    ):
                        if exc.errno in {errno.EACCES, errno.EAGAIN}:
                            raise TimeoutError(
                                f"Timed out after {timeout_sec:.1f}s waiting for file lock: "
                                f"{target}"
                            ) from exc
                        raise
                    time.sleep(sleep_sec)
                    sleep_sec = min(0.05, sleep_sec * 1.5)
        yield target
    finally:
        if locked:
            try:
                if os.name == "nt":
                    import msvcrt

                    fh.seek(0)
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
        fh.close()


def configure_utf8_stdio() -> None:
    """Configure stdin/stdout/stderr to UTF-8 safely (Windows PowerShell 5.1 compatible)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass


def _serialize_obj(obj: Any) -> Any:
    if isinstance(obj, BaseModel):
        return obj.model_dump(mode="json", by_alias=True)
    return obj


def read_text_utf8(path: Path | str) -> str:
    """Read UTF-8 text (consuming optional BOM) and normalize line endings to pure LF."""
    raw = Path(path).read_text(encoding="utf-8-sig")
    return raw.replace("\r\n", "\n").replace("\r", "\n")


def write_text_utf8(path: Path | str, content: str, *, atomic: bool = True) -> Path:
    """Write pure-LF UTF-8 text (no BOM), using atomic rename by default."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    normalized = content.replace("\r\n", "\n").replace("\r", "\n")

    if not atomic:
        target.write_text(normalized, encoding="utf-8", newline="\n")
        return target

    fd, tmp_name = tempfile.mkstemp(prefix=".ri_tmp_", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(normalized)
        atomic_replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return target


def read_json(path: Path | str) -> Any:
    """Read a UTF-8 JSON file (tolerating optional BOM)."""
    return json.loads(read_text_utf8(path))


def write_json(
    path: Path | str,
    data: Any,
    *,
    indent: int = 2,
    sort_keys: bool = False,
    atomic: bool = True,
) -> Path:
    """Serialize data (or Pydantic BaseModel) to formatted UTF-8 LF JSON."""
    payload = _serialize_obj(data)
    text = json.dumps(payload, ensure_ascii=False, indent=indent, sort_keys=sort_keys) + "\n"
    return write_text_utf8(path, text, atomic=atomic)


def read_jsonl(path: Path | str) -> list[dict[str, Any]]:
    """Read a JSONL file into a list of dicts; returns [] if the file does not exist."""
    target = Path(path)
    if not target.exists():
        return []
    records: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(read_text_utf8(target).splitlines(), start=1):
        stripped = raw_line.strip()
        if not stripped:
            continue
        try:
            item = json.loads(stripped)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Malformed JSONL in {target} at line {line_no}: {exc}") from exc
        if not isinstance(item, dict):
            raise ValueError(f"JSONL line {line_no} in {target} must be a JSON object")
        records.append(item)
    return records


def append_jsonl(path: Path | str, record: dict[str, Any] | BaseModel) -> Path:
    """Append a single compact UTF-8 LF JSON line to a JSONL file."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = _serialize_obj(record)
    line = json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n"
    with target.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
    return target


def write_jsonl(
    path: Path | str,
    records: Iterable[dict[str, Any] | BaseModel],
    *,
    atomic: bool = True,
) -> Path:
    """Write an iterable of records to a UTF-8 LF JSONL file."""
    lines = [
        json.dumps(_serialize_obj(rec), ensure_ascii=False, separators=(",", ":"))
        for rec in records
    ]
    content = ("\n".join(lines) + "\n") if lines else ""
    return write_text_utf8(path, content, atomic=atomic)


def load_structured_input(
    input_path: str | Path | None = None,
    use_stdin: bool = False,
    *,
    allow_yaml: bool = True,
) -> Any:
    """Load structured JSON (or YAML) safely via ``--input`` file or ``--stdin``.

    Designed to avoid Windows PowerShell 5.1 inline JSON quoting & cp1254 corruption.
    """
    if input_path is not None and str(input_path) == "-":
        use_stdin = True
        input_path = None

    if input_path is not None and use_stdin:
        raise ValueError("Specify either --input <file> or --stdin, not both.")
    if input_path is None and not use_stdin:
        raise ValueError("Structured input requires --input <file> or --stdin.")

    is_yaml_file = False
    if use_stdin:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            raw_bytes = buf.read()
            raw_text = raw_bytes.decode("utf-8-sig")
        else:
            raw_text = sys.stdin.read().lstrip("\ufeff")
    else:
        p = Path(input_path)  # type: ignore[arg-type]
        if not p.is_file():
            raise FileNotFoundError(f"Input file not found: {p}")
        is_yaml_file = p.suffix.lower() in {".yml", ".yaml"}
        if is_yaml_file and allow_yaml and p.stat().st_size > MAX_YAML_BYTES:
            raise ValueError(
                f"YAML structured input file exceeds maximum allowed size ({MAX_YAML_BYTES} bytes)."
            )
        raw_text = read_text_utf8(p)

    stripped = raw_text.strip()
    if not stripped:
        raise ValueError("Structured input is empty.")

    if is_yaml_file and allow_yaml:
        return safe_load_yaml(stripped)

    try:
        return json.loads(stripped)
    except json.JSONDecodeError as exc:
        if allow_yaml:
            try:
                parsed = safe_load_yaml(stripped)
                if isinstance(parsed, (dict, list)):
                    return parsed
            except yaml.YAMLError:
                pass
        raise ValueError(f"Invalid structured JSON input: {exc}") from exc


def sha256_bytes(data: bytes) -> str:
    """Compute lowercase 64-char SHA-256 hex digest of bytes."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path | str, *, chunk_size: int = 65536) -> str:
    """Compute lowercase 64-char SHA-256 hex digest of a file."""
    hasher = hashlib.sha256()
    with Path(path).open("rb") as fh:
        while chunk := fh.read(chunk_size):
            hasher.update(chunk)
    return hasher.hexdigest()
