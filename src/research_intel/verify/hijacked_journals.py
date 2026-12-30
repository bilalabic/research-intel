"""Offline Hijacked Journal Guard (Retraction Watch Hijacked Journal Checker).

Detects landing-page or PDF URLs pointing to documented hijacked/cloned journal websites
using exact normalized host and label-boundary subdomain matching with an explicit
legitimate-publisher safeguard (zero false positives on authentic publishers/repositories).

Attribution: Retraction Watch Hijacked Journal Checker (Anna Abalkina / Retraction Watch /
Center for Scientific Integrity). Supports both the curated high-precision built-in offline
database and optional workspace-local ``.research/cache/hijacked_journals.csv`` overlays.
"""

from __future__ import annotations

import csv
import io
import ipaddress
import re
import urllib.parse
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from research_intel.core.security import PathEscapeError, resolve_safe_path
from research_intel.core.workspace import Workspace

HIJACKED_JOURNALS_ATTRIBUTION = (
    "Retraction Watch Hijacked Journal Checker "
    "(Anna Abalkina / Retraction Watch / Center for Scientific Integrity)."
)
HIJACKED_CACHE_FILENAME = "hijacked_journals.csv"
MAX_HIJACKED_CSV_BYTES: int = 25 * 1024 * 1024  # 25 MiB ceiling for local CSV overlays

HijackedMatchType = Literal["exact_host", "subdomain_of_hijacked"]

# Defense-in-depth safe-list: authentic major publishers, academic indices, preprint servers,
# and Turkish academic infrastructure MUST NEVER trigger a hijacked-journal alert.
LEGITIMATE_PUBLISHER_DOMAINS: frozenset[str] = frozenset(
    {
        "nature.com",
        "sciencedirect.com",
        "elsevier.com",
        "springer.com",
        "springeropen.com",
        "biomedcentral.com",
        "ieee.org",
        "acm.org",
        "wiley.com",
        "tandfonline.com",
        "sagepub.com",
        "oup.com",
        "cambridge.org",
        "plos.org",
        "frontiersin.org",
        "mdpi.com",
        "biorxiv.org",
        "medrxiv.org",
        "arxiv.org",
        "doi.org",
        "crossref.org",
        "openalex.org",
        "ncbi.nlm.nih.gov",
        "nih.gov",
        "europepmc.org",
        "zenodo.org",
        "osf.io",
        "dergipark.org.tr",
        "trdizin.gov.tr",
        "tubitak.gov.tr",
        "yok.gov.tr",
        "ulakbim.gov.tr",
        "jstor.org",
        "pnas.org",
        "science.org",
        "thelancet.com",
        "nejm.org",
        "bmj.com",
        "jamanetwork.com",
        "cell.com",
        "aps.org",
        "iop.org",
        "rsc.org",
        "acs.org",
        "ssrn.com",
        "datacite.org",
        "orcid.org",
        "opencitations.net",
    }
)

# Multi-tenant hosting platforms & two-label public suffixes where parent-domain wildcarding
# is forbidden (only exact-host entries may ever match).
_MULTI_TENANT_HOSTING_SUFFIXES: frozenset[str] = frozenset(
    {
        "blogspot.com",
        "wordpress.com",
        "wixsite.com",
        "weebly.com",
        "github.io",
        "sites.google.com",
        "netlify.app",
        "vercel.app",
        "herokuapp.com",
        "000webhostapp.com",
        "webnode.com",
    }
)
_TWO_LABEL_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "ac.uk",
        "org.uk",
        "gov.uk",
        "org.tr",
        "edu.tr",
        "gov.tr",
        "com.tr",
        "com.br",
        "gov.pl",
        "ac.ir",
        "co.in",
        "org.in",
        "edu.au",
        "com.au",
        "co.jp",
        "ac.jp",
    }
)

_URL_CELL_SPLIT_RE = re.compile(r"[\s,;]+")


@dataclass(frozen=True)
class HijackedJournalEntry:
    """Single known hijacked/cloned journal domain record."""

    hijacked_domain: str
    hijacked_journal_name: str
    authentic_journal_name: str | None = None
    authentic_domain: str | None = None
    issn: str | None = None
    source: str = "retraction_watch_hijacked_builtin"


@dataclass(frozen=True)
class HijackedJournalMatch:
    """Advisory hijacked-journal domain match for a checked source URL."""

    url: str
    matched_host: str
    entry: HijackedJournalEntry
    match_type: HijackedMatchType


# Curated high-precision offline database of historically documented hijacked journal clones
# from the Retraction Watch Hijacked Journal Checker & peer-reviewed metascience audits
# (Abalkina 2021; Jalalian & Dadkhah 2015). Every entry is an unambiguous fake/cloned domain.
BUILTIN_HIJACKED_JOURNALS: tuple[HijackedJournalEntry, ...] = (
    HijackedJournalEntry(
        hijacked_domain="wulfeniajournal.at",
        hijacked_journal_name="Wulfenia (cloned domain)",
        authentic_journal_name="Wulfenia",
        authentic_domain="landesmuseum.ktn.gv.at",
        issn="1561-882X",
    ),
    HijackedJournalEntry(
        hijacked_domain="multidisciplinarywulfenia.org",
        hijacked_journal_name="Wulfenia (cloned domain)",
        authentic_journal_name="Wulfenia",
        authentic_domain="landesmuseum.ktn.gv.at",
        issn="1561-882X",
    ),
    HijackedJournalEntry(
        hijacked_domain="jokulljournal.com",
        hijacked_journal_name="Jokull (cloned domain)",
        authentic_journal_name="Jokull",
        authentic_domain="jokulljournal.is",
        issn="0449-0576",
    ),
    HijackedJournalEntry(
        hijacked_domain="penseejournal.com",
        hijacked_journal_name="La Pensee (cloned domain)",
        authentic_journal_name="La Pensee",
        issn="0031-4773",
    ),
    HijackedJournalEntry(
        hijacked_domain="archivesdessciences.com",
        hijacked_journal_name="Archives des Sciences (cloned domain)",
        authentic_journal_name="Archives des Sciences",
        authentic_domain="sphn.ch",
        issn="1661-464X",
    ),
    HijackedJournalEntry(
        hijacked_domain="mitt-klosterneuburg.com",
        hijacked_journal_name="Mitteilungen Klosterneuburg (cloned domain)",
        authentic_journal_name="Mitteilungen Klosterneuburg",
        issn="0007-5922",
    ),
    HijackedJournalEntry(
        hijacked_domain="sylwan.ibles.org",
        hijacked_journal_name="Sylwan (cloned domain)",
        authentic_journal_name="Sylwan",
        authentic_domain="sylwan.lasy.gov.pl",
        issn="0039-7660",
    ),
    HijackedJournalEntry(
        hijacked_domain="bothalia.com",
        hijacked_journal_name="Bothalia (cloned domain)",
        authentic_journal_name="Bothalia - African Biodiversity & Conservation",
        authentic_domain="abcjournal.org",
        issn="0006-8241",
    ),
    HijackedJournalEntry(
        hijacked_domain="magnt.com",
        hijacked_journal_name="MAGNT Research Report (cloned domain)",
        authentic_journal_name="Mitteilungen aus Lebensmitteluntersuchung und Hygiene",
        issn="1444-8939",
    ),
    HijackedJournalEntry(
        hijacked_domain="ciencia-e-tecnica.org",
        hijacked_journal_name="Ciencia e Tecnica Vitivinicola (cloned domain)",
        authentic_journal_name="Ciencia e Tecnica Vitivinicola",
        authentic_domain="ctv-jve-journal.org",
        issn="0254-0223",
    ),
    HijackedJournalEntry(
        hijacked_domain="annalsofrscb.ro",
        hijacked_journal_name="Annals of the Romanian Society for Cell Biology (hijacked clone)",
        authentic_journal_name="Annals of the Romanian Society for Cell Biology",
        issn="1583-6258",
    ),
    HijackedJournalEntry(
        hijacked_domain="psychologyandeducation.net",
        hijacked_journal_name="Psychology and Education (cloned domain)",
        authentic_journal_name="Psychology and Education",
        issn="0033-3077",
    ),
    HijackedJournalEntry(
        hijacked_domain="revistageintec.net",
        hijacked_journal_name="Revista GEINTEC (cloned domain)",
        authentic_journal_name="Revista GEINTEC",
        issn="2237-0722",
    ),
    HijackedJournalEntry(
        hijacked_domain="ilkogretim-online.org",
        hijacked_journal_name="Ilkogretim Online / Elementary Education Online (cloned domain)",
        authentic_journal_name="Ilkogretim Online",
        authentic_domain="dergipark.org.tr",
        issn="1305-3515",
    ),
    HijackedJournalEntry(
        hijacked_domain="turkjphysiotherrehabil.org",
        hijacked_journal_name="Turkish Journal of Physiotherapy and Rehabilitation (cloned domain)",
        authentic_journal_name="Turkish Journal of Physiotherapy and Rehabilitation",
        authentic_domain="dergipark.org.tr",
        issn="2651-4451",
    ),
    HijackedJournalEntry(
        hijacked_domain="turcomat.org",
        hijacked_journal_name=(
            "Turkish Journal of Computer and Mathematics Education (cloned domain)"
        ),
        authentic_journal_name="Turkish Journal of Computer and Mathematics Education",
        authentic_domain="dergipark.org.tr",
        issn="1309-4653",
    ),
    HijackedJournalEntry(
        hijacked_domain="nveo.org",
        hijacked_journal_name="Natural Volatiles & Essential Oils (cloned domain)",
        authentic_journal_name="Natural Volatiles & Essential Oils",
        issn="2148-9637",
    ),
    HijackedJournalEntry(
        hijacked_domain="seyboldreport.net",
        hijacked_journal_name="The Seybold Report (cloned domain)",
        authentic_journal_name="The Seybold Report",
        issn="1533-9211",
    ),
    HijackedJournalEntry(
        hijacked_domain="seybold-report.com",
        hijacked_journal_name="The Seybold Report (cloned domain)",
        authentic_journal_name="The Seybold Report",
        issn="1533-9211",
    ),
    HijackedJournalEntry(
        hijacked_domain="psychosocial.com",
        hijacked_journal_name=(
            "International Journal of Psychosocial Rehabilitation (cloned domain)"
        ),
        authentic_journal_name="International Journal of Psychosocial Rehabilitation",
        issn="1475-7192",
    ),
    HijackedJournalEntry(
        hijacked_domain="testmagzine.biz",
        hijacked_journal_name="Test Engineering and Management (cloned domain)",
        authentic_journal_name="Test Engineering & Management",
        issn="0193-4120",
    ),
    HijackedJournalEntry(
        hijacked_domain="solidstatetechnology.us",
        hijacked_journal_name="Solid State Technology (cloned domain)",
        authentic_journal_name="Solid State Technology",
        issn="0038-111X",
    ),
    HijackedJournalEntry(
        hijacked_domain="aegaeum.com",
        hijacked_journal_name="Aegaeum Journal (cloned domain)",
        authentic_journal_name="Aegaeum",
        issn="0776-3808",
    ),
    HijackedJournalEntry(
        hijacked_domain="ymerdigital.com",
        hijacked_journal_name="YMER (cloned domain)",
        authentic_journal_name="Ymer",
        issn="0044-0477",
    ),
    HijackedJournalEntry(
        hijacked_domain="propulsiontechjournal.com",
        hijacked_journal_name="Journal of Propulsion Technology (cloned domain)",
        authentic_journal_name="Journal of Propulsion Technology",
        issn="1001-4055",
    ),
    HijackedJournalEntry(
        hijacked_domain="gisscience.net",
        hijacked_journal_name="GIS Science Journal (cloned domain)",
        authentic_journal_name="gis.SCIENCE",
        issn="1869-9391",
    ),
    HijackedJournalEntry(
        hijacked_domain="gradivareview.com",
        hijacked_journal_name="Gradiva Review Journal (cloned domain)",
        authentic_journal_name="Gradiva",
        issn="0363-8057",
    ),
)


def normalize_journal_host(url_or_host: str | None) -> str | None:
    """Extract and normalize a lowercase ASCII domain host (stripping leading ``www.``)."""
    if not url_or_host or not isinstance(url_or_host, str):
        return None
    raw = url_or_host.strip().strip("<>\"'")
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        return None
    candidate = raw if "://" in raw else f"https://{raw}"
    try:
        parts = urllib.parse.urlsplit(candidate)
    except ValueError:
        return None
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or "." not in host:
        return None
    try:
        ipaddress.ip_address(host.strip("[]"))
        return None
    except ValueError:
        pass
    try:
        host = host.encode("idna").decode("ascii").lower().rstrip(".")
    except UnicodeError:
        pass
    if host.startswith("www.") and host.count(".") >= 2:
        host = host[4:]
    if not host or "." not in host:
        return None
    return host


def is_legitimate_publisher_host(host: str) -> bool:
    """Return True if normalized ``host`` belongs to a protected legitimate publisher domain."""
    if host in LEGITIMATE_PUBLISHER_DOMAINS:
        return True
    labels = host.split(".")
    for idx in range(1, len(labels) - 1):
        parent = ".".join(labels[idx:])
        if parent in LEGITIMATE_PUBLISHER_DOMAINS:
            return True
    return False


class HijackedJournalIndex:
    """High-precision offline index of documented hijacked/cloned journal domains."""

    def __init__(
        self,
        entries: Sequence[HijackedJournalEntry] = (),
        *,
        include_builtin: bool = True,
    ) -> None:
        self._by_domain: dict[str, HijackedJournalEntry] = {}
        if include_builtin:
            for item in BUILTIN_HIJACKED_JOURNALS:
                self._add_entry(item)
        for item in entries:
            self._add_entry(item)

    def _add_entry(self, entry: HijackedJournalEntry) -> None:
        norm = normalize_journal_host(entry.hijacked_domain)
        if not norm:
            return
        if is_legitimate_publisher_host(norm):
            return
        normalized_entry = HijackedJournalEntry(
            hijacked_domain=norm,
            hijacked_journal_name=entry.hijacked_journal_name.strip() or norm,
            authentic_journal_name=entry.authentic_journal_name,
            authentic_domain=normalize_journal_host(entry.authentic_domain),
            issn=entry.issn,
            source=entry.source,
        )
        self._by_domain[norm] = normalized_entry

    @property
    def count(self) -> int:
        return len(self._by_domain)

    @property
    def domains(self) -> frozenset[str]:
        return frozenset(self._by_domain)

    def check_url(self, url: str | None) -> HijackedJournalMatch | None:
        """Check whether ``url`` points to a known hijacked journal clone domain."""
        if not url or not isinstance(url, str):
            return None
        host = normalize_journal_host(url)
        if not host:
            return None
        if is_legitimate_publisher_host(host):
            return None

        exact = self._by_domain.get(host)
        if exact is not None:
            return HijackedJournalMatch(
                url=url.strip(),
                matched_host=host,
                entry=exact,
                match_type="exact_host",
            )

        labels = host.split(".")
        for idx in range(1, len(labels) - 1):
            parent = ".".join(labels[idx:])
            if (
                parent in _MULTI_TENANT_HOSTING_SUFFIXES
                or parent in _TWO_LABEL_PUBLIC_SUFFIXES
            ):
                continue
            hit = self._by_domain.get(parent)
            if hit is not None:
                return HijackedJournalMatch(
                    url=url.strip(),
                    matched_host=host,
                    entry=hit,
                    match_type="subdomain_of_hijacked",
                )
        return None

    def check_urls(self, urls: Iterable[str | None]) -> list[HijackedJournalMatch]:
        """Check an iterable of candidate URLs, deduplicating by ``(host, hijacked_domain)``."""
        matches: list[HijackedJournalMatch] = []
        seen: set[tuple[str, str]] = set()
        for url in urls:
            hit = self.check_url(url)
            if hit is None:
                continue
            key = (hit.matched_host, hit.entry.hijacked_domain)
            if key not in seen:
                seen.add(key)
                matches.append(hit)
        return matches

    @classmethod
    def from_csv_text(
        cls,
        csv_text: str,
        *,
        include_builtin: bool = True,
    ) -> HijackedJournalIndex:
        return parse_hijacked_journals_csv(csv_text, include_builtin=include_builtin)

    @classmethod
    def from_csv(
        cls,
        path: Path | str,
        *,
        include_builtin: bool = True,
    ) -> HijackedJournalIndex:
        return parse_hijacked_journals_csv_file(path, include_builtin=include_builtin)


def _get_col(row: dict[str, str], *candidates: str) -> str:
    for key in candidates:
        if key in row and row[key] is not None:
            val = row[key].strip()
            if val:
                return val
    lowered = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
    for key in candidates:
        val = lowered.get(key.lower(), "")
        if val:
            return val
    return ""


def _parse_hijacked_reader(
    reader: csv.DictReader[str],
    *,
    include_builtin: bool = True,
    source_label: str = "hijacked_journals_csv",
) -> HijackedJournalIndex:
    entries: list[HijackedJournalEntry] = []
    try:
        if not reader.fieldnames:
            raise ValueError("Hijacked journals CSV is empty or missing a header row.")

        for row in reader:
            if not isinstance(row, dict):
                continue
            raw_urls = _get_col(
                row,
                "Hijacked URL",
                "hijacked_url",
                "Fake URL",
                "Hijacked Domain",
                "hijacked_domain",
                "Domain",
                "URL",
            )
            if not raw_urls:
                continue
            journal_name = (
                _get_col(
                    row,
                    "Journal",
                    "Hijacked Journal",
                    "Journal Name",
                    "Title",
                    "hijacked_journal_name",
                )
                or "Unknown Hijacked Journal"
            )
            auth_name = _get_col(row, "Authentic Journal", "authentic_journal_name") or None
            auth_url = _get_col(
                row,
                "Authentic URL",
                "authentic_url",
                "Authentic Domain",
                "Real URL",
            ) or None
            issn = _get_col(row, "ISSN", "eISSN", "issn") or None

            for token in _URL_CELL_SPLIT_RE.split(raw_urls):
                tok = token.strip()
                if not tok:
                    continue
                host = normalize_journal_host(tok)
                if not host or is_legitimate_publisher_host(host):
                    continue
                entries.append(
                    HijackedJournalEntry(
                        hijacked_domain=host,
                        hijacked_journal_name=journal_name,
                        authentic_journal_name=auth_name,
                        authentic_domain=normalize_journal_host(auth_url),
                        issn=issn,
                        source=source_label,
                    )
                )
    except csv.Error as exc:
        raise ValueError(f"Malformed hijacked journals CSV: {exc}") from exc
    return HijackedJournalIndex(entries, include_builtin=include_builtin)


def parse_hijacked_journals_csv(
    csv_text: str,
    *,
    include_builtin: bool = True,
    max_bytes: int = MAX_HIJACKED_CSV_BYTES,
) -> HijackedJournalIndex:
    """Parse a local Retraction Watch Hijacked Journal Checker CSV string."""
    encoded_size = len(csv_text.encode("utf-8"))
    if encoded_size > max_bytes:
        raise ValueError(
            f"Hijacked journals CSV exceeds maximum allowed size "
            f"({encoded_size} > {max_bytes} bytes)."
        )
    cleaned = csv_text.lstrip("\ufeff")
    reader = csv.DictReader(io.StringIO(cleaned))
    return _parse_hijacked_reader(reader, include_builtin=include_builtin)


def parse_hijacked_journals_csv_file(
    path: Path | str,
    *,
    include_builtin: bool = True,
    max_bytes: int = MAX_HIJACKED_CSV_BYTES,
) -> HijackedJournalIndex:
    """Load a local ``hijacked_journals.csv`` file into a ``HijackedJournalIndex``."""
    target = Path(path)
    st = target.stat()
    if st.st_size > max_bytes:
        raise ValueError(
            f"Hijacked journals CSV exceeds maximum allowed size "
            f"({st.st_size} > {max_bytes} bytes)."
        )
    with target.open("r", encoding="utf-8-sig", newline="") as fh:
        reader = csv.DictReader(fh)
        return _parse_hijacked_reader(
            reader,
            include_builtin=include_builtin,
            source_label=f"local:{target.name}",
        )


_DEFAULT_BUILTIN_INDEX: HijackedJournalIndex | None = None


def default_hijacked_journal_index() -> HijackedJournalIndex:
    """Return the cached singleton built-in ``HijackedJournalIndex``."""
    global _DEFAULT_BUILTIN_INDEX
    if _DEFAULT_BUILTIN_INDEX is None:
        _DEFAULT_BUILTIN_INDEX = HijackedJournalIndex(include_builtin=True)
    return _DEFAULT_BUILTIN_INDEX


def default_hijacked_cache_path(ws: Workspace) -> Path:
    """Return ``.research/cache/hijacked_journals.csv`` for ``ws``."""
    return ws.cache_dir / HIJACKED_CACHE_FILENAME


def load_hijacked_journal_index(ws: Workspace | None) -> HijackedJournalIndex:
    """Load built-in hijacked domains plus optional ``hijacked_journals.csv`` overlay."""
    if ws is not None:
        raw_research = ws.root / ".research"
        raw_cache = raw_research / "cache"
        raw_csv = raw_cache / HIJACKED_CACHE_FILENAME
        if raw_research.is_symlink() or raw_cache.is_symlink() or raw_csv.is_symlink():
            return default_hijacked_journal_index()
        try:
            csv_path = resolve_safe_path(
                ws.root,
                f".research/cache/{HIJACKED_CACHE_FILENAME}",
            )
            if csv_path.is_file():
                if csv_path.stat().st_size > MAX_HIJACKED_CSV_BYTES:
                    return default_hijacked_journal_index()
                return parse_hijacked_journals_csv_file(csv_path, include_builtin=True)
        except (OSError, ValueError, csv.Error, PathEscapeError):
            pass
    return default_hijacked_journal_index()
