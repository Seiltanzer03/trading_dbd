"""Point-in-time BLS CPI/NFP archive bootstrap for EDE research.

The live numeric macro runtime intentionally uses first-seen timestamps and never
backfills old T0 captures.  This module is a separate *historical research*
source: it downloads an official BLS release manifest plus the archived release
copy that was publicly available at that release time, parses only values printed
in that archive, and exposes them to old EDE T0 rows without mutating those rows.

Important safety properties:
- official ``bls.gov`` or Federal Reserve FRED/ALFRED HTTPS only;
- archive ``published_at`` comes from the official embargo header;
- day-granular ALFRED vintages become visible only on the following day;
- no current BLS time-series values are projected backwards;
- no consensus/surprise is invented;
- archive payloads are immutable and SHA256-addressed;
- a feature is visible only when ``published_at <= T0``;
- production/trading authority remains false.
"""
from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import httpx


BLS_HISTORICAL_BOOTSTRAP_VERSION = "macro-bls-archive-point-in-time-v1"
BLS_SCHEDULE_TEMPLATE = "https://www.bls.gov/schedule/{year}/home.htm"
BLS_ICAL_URL = "https://www.bls.gov/schedule/news_release/bls.ics"
BLS_ATOM_FEEDS = {
    "CPI": "https://www.bls.gov/feed/cpi.rss",
    "NFP": "https://www.bls.gov/feed/empsit.rss",
}
BLS_ARCHIVE_INDEXES = {
    "CPI": "https://www.bls.gov/bls/news-release/cpi.htm",
    "NFP": "https://www.bls.gov/bls/news-release/empsit.htm",
}
BLS_ARCHIVE_TEMPLATE = "https://www.bls.gov/news.release/archives/{slug}_{date_code}.htm"
BLS_HOSTS = frozenset({"www.bls.gov", "bls.gov"})
FAMILIES = ("CPI", "NFP")
ARCHIVE_SLUG = {"CPI": "cpi", "NFP": "empsit"}
RELEASE_LABEL = {
    "CPI": "Consumer Price Index",
    "NFP": "Employment Situation",
}
MONTHS = {
    name.lower(): index for index, name in enumerate((
        "January", "February", "March", "April", "May", "June",
        "July", "August", "September", "October", "November", "December",
    ), start=1)
}
HISTORICAL_LOOKBACK_BUFFER_SEC = 45.0 * 86400.0
MAX_BOOTSTRAP_CALENDAR_YEARS = 5

CPI_FEATURES = {
    "headline_mom_pct": "macro.cpi_headline_mom_pct",
    "core_mom_pct": "macro.cpi_core_mom_pct",
    "headline_yoy_pct": "macro.cpi_headline_yoy_pct",
    "core_yoy_pct": "macro.cpi_core_yoy_pct",
    "headline_mom_change_pp": "macro.cpi_headline_mom_change_pp",
    "core_mom_change_pp": "macro.cpi_core_mom_change_pp",
}
# BLS did not publish these headline/core annual comparisons because October
# 2025 observations are unavailable.
CPI_OMITTED_ANNUAL_COMPARISON_PERIOD = "2026-10"
NFP_FEATURES = {
    "payroll_change_k": "macro.nfp_payroll_change_k",
    "previous_payroll_change_k": "macro.nfp_previous_payroll_change_k",
    "unemployment_rate_pct": "macro.nfp_unemployment_rate_pct",
    "unemployment_change_pp": "macro.nfp_unemployment_change_pp",
    "average_hourly_earnings_mom_pct": "macro.nfp_wage_mom_pct",
    "average_hourly_earnings_yoy_pct": "macro.nfp_wage_yoy_pct",
}


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False)


def _sha(value: str | bytes) -> str:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return hashlib.sha256(raw).hexdigest()


def _finite(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _period(year: int, month: int) -> str:
    return f"{int(year):04d}-{int(month):02d}"


def _period_from_text(text: str) -> str | None:
    match = re.search(
        r"\b(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})\b",
        text or "", flags=re.I)
    if not match:
        return None
    return _period(int(match.group(2)), MONTHS[match.group(1).lower()])


def _official_bls_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url))
    except ValueError:
        return False
    return parsed.scheme == "https" and (parsed.hostname or "").lower() in BLS_HOSTS


def _official_historical_bls_url(url: str) -> bool:
    if _official_bls_url(url):
        return True
    from .macro_bls_alfred_vintage import _official_fed_history_url
    return _official_fed_history_url(url)


def _bls_archive_identity(url: str) -> tuple[str, str] | None:
    """Return the canonical family/date encoded by an official archive URL."""
    if not _official_bls_url(url):
        return None
    parsed = urlparse(str(url))
    if parsed.query or parsed.fragment:
        return None
    match = re.fullmatch(
        r"/news\.release/archives/(cpi|empsit)_(\d{8})\.htm",
        parsed.path,
        flags=re.I,
    )
    if match is None:
        return None
    family = "CPI" if match.group(1).lower() == "cpi" else "NFP"
    return family, match.group(2)


class _TableTextParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.rows: list[list[str]] = []
        self.text_parts: list[str] = []
        self._row: list[str] | None = None
        self._cell: list[str] | None = None
        self._skip = 0

    def handle_starttag(self, tag: str, attrs) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "svg", "noscript"}:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "tr":
            self._row = []
        elif tag in {"td", "th"} and self._row is not None:
            self._cell = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "svg", "noscript"}:
            if self._skip:
                self._skip -= 1
            return
        if self._skip:
            return
        if tag in {"td", "th"} and self._row is not None and self._cell is not None:
            self._row.append(" ".join(self._cell).strip())
            self._cell = None
        elif tag == "tr" and self._row is not None:
            if self._row:
                self.rows.append(self._row)
            self._row = None
            self._cell = None

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        clean = re.sub(r"\s+", " ", str(data)).strip()
        if not clean:
            return
        self.text_parts.append(clean)
        if self._cell is not None:
            self._cell.append(clean)


class _ArchiveLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.hrefs: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag.lower() != "a":
            return
        for name, value in attrs:
            if str(name).lower() == "href" and value:
                self.hrefs.append(str(value).strip())


@dataclass(frozen=True)
class BLSReleaseSpec:
    family: str
    period: str
    published_at: float
    source_url: str


def _parse_calendar_datetime(date_text: str, time_text: str) -> float | None:
    clean_date = re.sub(r"\s+", " ", date_text).strip()
    clean_time = re.sub(r"\s+", " ", time_text).strip().upper()
    date_value = None
    for fmt in ("%A, %B %d, %Y", "%B %d, %Y"):
        try:
            date_value = datetime.strptime(clean_date, fmt)
            break
        except ValueError:
            continue
    if date_value is None:
        return None
    try:
        time_value = datetime.strptime(clean_time, "%I:%M %p")
    except ValueError:
        return None
    local = date_value.replace(
        hour=time_value.hour, minute=time_value.minute, second=0, microsecond=0,
        tzinfo=ZoneInfo("America/New_York"),
    )
    return local.timestamp()


def parse_bls_schedule(html: str, *, year: int) -> list[BLSReleaseSpec]:
    """Extract CPI/Employment release vintages from one official yearly calendar."""
    parser = _TableTextParser(); parser.feed(html or "")
    output: dict[tuple[str, str, float], BLSReleaseSpec] = {}
    for row in parser.rows:
        if len(row) < 3:
            continue
        description = " ".join(row[2:])
        family = None
        for candidate, label in RELEASE_LABEL.items():
            if re.search(rf"\b{re.escape(label)}\s+for\s+", description, flags=re.I):
                family = candidate
                break
        if family is None:
            continue
        period = _period_from_text(description)
        published_at = _parse_calendar_datetime(row[0], row[1])
        if period is None or published_at is None:
            continue
        local = datetime.fromtimestamp(published_at, tz=ZoneInfo("America/New_York"))
        date_code = local.strftime("%m%d%Y")
        source_url = BLS_ARCHIVE_TEMPLATE.format(
            slug=ARCHIVE_SLUG[family], date_code=date_code)
        spec = BLSReleaseSpec(
            family=family, period=period, published_at=float(published_at),
            source_url=source_url)
        output[(family, period, float(published_at))] = spec
    return sorted(output.values(), key=lambda item: (item.published_at, item.family))


def parse_bls_ical(calendar: str) -> list[BLSReleaseSpec]:
    """Extract causal CPI/NFP releases from the official machine calendar.

    The BLS iCalendar identifies the release family and exact Eastern release
    timestamp. CPI and Employment Situation are monthly releases for the prior
    calendar month; the canonical archive parser independently verifies that
    derived period against the period printed in the official archived release.
    """
    unfolded: list[str] = []
    for raw in str(calendar or "").replace("\r\n", "\n").split("\n"):
        if raw.startswith((" ", "\t")) and unfolded:
            unfolded[-1] += raw[1:]
        else:
            unfolded.append(raw.rstrip("\r"))
    output: dict[tuple[str, str, float], BLSReleaseSpec] = {}
    for block in "\n".join(unfolded).split("BEGIN:VEVENT")[1:]:
        event = block.split("END:VEVENT", 1)[0]
        fields: dict[str, str] = {}
        for line in event.splitlines():
            if ":" not in line:
                continue
            key, value = line.split(":", 1)
            fields[key.strip()] = value.strip()
        summary = fields.get("SUMMARY", "")
        family = next(
            (candidate for candidate, label in RELEASE_LABEL.items()
             if summary.casefold() == label.casefold()),
            None,
        )
        if family is None:
            continue
        calendar_time = next(
            ((key, value) for key, value in fields.items()
             if key.startswith("DTSTART")),
            ("", ""),
        )
        if calendar_time[0] not in {
            "DTSTART;TZID=US-Eastern",
            "DTSTART;TZID=America/New_York",
        }:
            continue
        raw_dt = calendar_time[1]
        match = re.fullmatch(r"(\d{8})T(\d{6})", raw_dt)
        if match is None:
            continue
        local = datetime.strptime("".join(match.groups()), "%Y%m%d%H%M%S").replace(
            tzinfo=ZoneInfo("America/New_York")
        )
        if local.month == 1:
            period = _period(local.year - 1, 12)
        else:
            period = _period(local.year, local.month - 1)
        published_at = float(local.timestamp())
        source_url = BLS_ARCHIVE_TEMPLATE.format(
            slug=ARCHIVE_SLUG[family], date_code=local.strftime("%m%d%Y")
        )
        output[(family, period, published_at)] = BLSReleaseSpec(
            family=family,
            period=period,
            published_at=published_at,
            source_url=source_url,
        )
    return sorted(output.values(), key=lambda item: (item.published_at, item.family))


def parse_bls_atom_archive_urls(feed: str, *, family: str) -> list[str]:
    """Extract canonical official archive links from one family Atom feed.

    Atom entry timestamps are intentionally ignored: BLS can publish the feed
    item before the release embargo expires.  The exact causal timestamp is
    parsed later from the linked official archive itself.
    """
    if family not in FAMILIES:
        raise ValueError("BLS_ATOM_FAMILY_INVALID")
    try:
        root = ET.fromstring(str(feed or ""))
    except ET.ParseError as exc:
        raise ValueError("BLS_ATOM_XML_INVALID") from exc
    namespace = "{http://www.w3.org/2005/Atom}"
    if root.tag != f"{namespace}feed":
        raise ValueError("BLS_ATOM_ROOT_INVALID")
    output: set[str] = set()
    for entry in root.findall(f"{namespace}entry"):
        links = [
            str(link.attrib.get("href") or "").strip()
            for link in entry.findall(f"{namespace}link")
            if str(link.attrib.get("rel") or "alternate").lower() == "alternate"
        ]
        links = [link for link in links if link]
        if len(links) != 1:
            raise ValueError("BLS_ATOM_ARCHIVE_LINK_INVALID")
        identity = _bls_archive_identity(links[0])
        if identity is None or identity[0] != family:
            raise ValueError("BLS_ATOM_ARCHIVE_LINK_INVALID")
        output.add(links[0])
    if not output:
        raise ValueError("BLS_ATOM_ARCHIVE_LINKS_MISSING")
    return sorted(output)


def parse_bls_archive_index_urls(
    html: str, *, family: str, source_url: str,
) -> list[str]:
    """Extract canonical release-vintage links from an official BLS index.

    The archive index is itself an official, durable manifest and explicitly
    warns that later releases may revise the values printed in earlier copies.
    Only immutable-looking HTML archive URLs for the requested family are
    admitted; current mutable releases, PDFs, queries and foreign redirects are
    excluded.  The archive page still supplies the exact embargo timestamp.
    """
    if family not in FAMILIES or source_url != BLS_ARCHIVE_INDEXES[family]:
        raise ValueError("BLS_ARCHIVE_INDEX_SOURCE_INVALID")
    if not _official_bls_url(source_url):
        raise ValueError("BLS_ARCHIVE_INDEX_SOURCE_INVALID")
    parser = _ArchiveLinkParser()
    parser.feed(html or "")
    output: set[str] = set()
    for href in parser.hrefs:
        candidate = urljoin(source_url, href)
        identity = _bls_archive_identity(candidate)
        if identity is not None and identity[0] == family:
            output.add(candidate)
    if not output:
        raise ValueError("BLS_ARCHIVE_INDEX_LINKS_MISSING")
    return sorted(output)


def _archive_period_from_text(text: str, *, family: str) -> str:
    prefix = (
        r"CONSUMER\s+PRICE\s+INDEX"
        if family == "CPI"
        else r"THE\s+EMPLOYMENT\s+SITUATION"
    )
    match = re.search(
        prefix
        + r"\s*-{1,2}\s*(January|February|March|April|May|June|July|August|"
          r"September|October|November|December)\s+(20\d{2})",
        text,
        flags=re.I,
    )
    if match is None:
        raise ValueError(f"{family}_ARCHIVE_PERIOD_NOT_FOUND")
    return _period(int(match.group(2)), MONTHS[match.group(1).lower()])


def parse_bls_archive_spec(
    html: str, *, family: str, source_url: str,
) -> BLSReleaseSpec:
    """Bind family, period and exact embargo time to one official archive."""
    identity = _bls_archive_identity(source_url)
    if family not in FAMILIES or identity is None or identity[0] != family:
        raise ValueError("BLS_ARCHIVE_SOURCE_INVALID")
    parser = _TableTextParser()
    parser.feed(html or "")
    full_text = " ".join(parser.text_parts)
    match = re.search(
        r"(?:news\s+)?release\s+is\s+embargoed\s+until\s+"
        r"(?:USDL-\d{2}-\d{4}\s+)?"
        r"(\d{1,2}:\d{2})\s*([ap])\.?\s*m\.?\s*"
        r"\((?:ET|EST|EDT)\)\s*"
        r"(?:Monday|Tuesday|Wednesday|Thursday|Friday|Saturday|Sunday)\s*,?\s*"
        r"(January|February|March|April|May|June|July|August|September|"
        r"October|November|December)\s+(\d{1,2}),\s*(20\d{2})",
        full_text,
        flags=re.I,
    )
    if match is None:
        raise ValueError("BLS_ARCHIVE_EMBARGO_TIME_NOT_FOUND")
    clock = f"{match.group(1)} {match.group(2).upper()}M"
    date_text = f"{match.group(3)} {match.group(4)}, {match.group(5)}"
    published_at = _parse_calendar_datetime(date_text, clock)
    if published_at is None:
        raise ValueError("BLS_ARCHIVE_EMBARGO_TIME_INVALID")
    local = datetime.fromtimestamp(published_at, tz=ZoneInfo("America/New_York"))
    if local.strftime("%m%d%Y") != identity[1]:
        raise ValueError("BLS_ARCHIVE_DATE_MISMATCH")
    return BLSReleaseSpec(
        family=family,
        period=_archive_period_from_text(full_text, family=family),
        published_at=float(published_at),
        source_url=source_url,
    )


def _cell_number(value: str) -> float | None:
    match = re.search(r"[-+]?\d[\d,]*(?:\.\d+)?", str(value).replace("$", ""))
    return _finite(match.group(0).replace(",", "")) if match else None


def _row_numbers(row: list[str]) -> list[float]:
    output = []
    for cell in row[1:]:
        number = _cell_number(cell)
        if number is not None:
            output.append(float(number))
    return output


def _label(value: str) -> str:
    clean = re.sub(r"\([^)]*\)", "", str(value)).lower()
    clean = re.sub(r"[^a-z]+", " ", clean).strip()
    return clean


def _first_numeric_row(rows: list[list[str]], exact_label: str, *,
                       min_n: int, max_n: int | None = None) -> list[float]:
    wanted = _label(exact_label)
    for row in rows:
        if not row or _label(row[0]) != wanted:
            continue
        numbers = _row_numbers(row)
        if len(numbers) < min_n:
            continue
        if max_n is not None and len(numbers) > max_n:
            continue
        return numbers
    raise ValueError("BLS_ARCHIVE_ROW_MISSING:" + wanted.replace(" ", "_"))


def _cpi_change_columns(rows: list[list[str]], label: str) -> tuple[float, float, float | None]:
    wanted = _label(label)
    for row in rows:
        if len(row) < 4 or _label(row[0]) != wanted:
            continue
        cells = row[-3:]
        omitted = [re.fullmatch(r"[-–—]+(?:\s*\(\d+\))?", cell.strip()) is not None for cell in cells]
        prior, current, annual = (None if absent else _cell_number(cell) for cell, absent in zip(cells, omitted))
        if prior is None or current is None or (annual is None and not omitted[-1]):
            raise ValueError("BLS_ARCHIVE_CPI_CHANGE_COLUMN_INVALID:" + wanted.replace(" ", "_"))
        return prior, current, annual
    raise ValueError("BLS_ARCHIVE_ROW_MISSING:" + wanted.replace(" ", "_"))


def parse_cpi_archive(html: str, *, expected_period: str) -> dict[str, Any]:
    parser = _TableTextParser(); parser.feed(html or "")
    full_text = " ".join(parser.text_parts)
    title = re.search(
        r"CONSUMER\s+PRICE\s+INDEX\s*-{1,2}\s*(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})",
        full_text, flags=re.I)
    if not title:
        raise ValueError("CPI_ARCHIVE_PERIOD_NOT_FOUND")
    period = _period(int(title.group(2)), MONTHS[title.group(1).lower()])
    if period != expected_period:
        raise ValueError("CPI_ARCHIVE_PERIOD_MISMATCH")
    headline_prior, headline_mom, headline_yoy = _cpi_change_columns(parser.rows, "All items")
    core_prior, core_mom, core_yoy = _cpi_change_columns(parser.rows, "All items less food and energy")
    return {
        "family": "CPI", "period": period,
        "headline_mom_pct": headline_mom,
        "core_mom_pct": core_mom,
        "headline_yoy_pct": headline_yoy,
        "core_yoy_pct": core_yoy,
        "headline_mom_change_pp": headline_mom-headline_prior,
        "core_mom_change_pp": core_mom-core_prior,
        "consensus_available": False,
        "surprise_computed": False,
        "historical_archive_vintage": True,
    }


def parse_nfp_archive(html: str, *, expected_period: str) -> dict[str, Any]:
    parser = _TableTextParser(); parser.feed(html or "")
    full_text = " ".join(parser.text_parts)
    title = re.search(
        r"THE\s+EMPLOYMENT\s+SITUATION\s*-{1,2}\s*(January|February|March|April|May|June|July|August|September|October|November|December)\s+(20\d{2})",
        full_text, flags=re.I)
    if not title:
        raise ValueError("NFP_ARCHIVE_PERIOD_NOT_FOUND")
    period = _period(int(title.group(2)), MONTHS[title.group(1).lower()])
    if period != expected_period:
        raise ValueError("NFP_ARCHIVE_PERIOD_MISMATCH")

    # Summary B reports over-the-month payroll changes directly.  The first
    # exact Total nonfarm row is the summary row; later B-1 rows contain many
    # employment-level columns and are deliberately excluded by max_n.
    payroll = _first_numeric_row(
        parser.rows, "Total nonfarm", min_n=4, max_n=5)
    unemployment = _first_numeric_row(
        parser.rows, "Unemployment rate", min_n=5, max_n=6)
    earnings = _first_numeric_row(
        parser.rows, "Average hourly earnings", min_n=4, max_n=5)
    current_wage, previous_wage, year_ago_wage = earnings[-1], earnings[-2], earnings[0]
    wage_mom = ((current_wage/previous_wage)-1.0)*100.0 if previous_wage else None
    wage_yoy = ((current_wage/year_ago_wage)-1.0)*100.0 if year_ago_wage else None
    if wage_mom is None or wage_yoy is None:
        raise ValueError("NFP_WAGE_HISTORY_INVALID")
    return {
        "family": "NFP", "period": period,
        "payroll_change_k": payroll[-1],
        "previous_payroll_change_k": payroll[-2],
        # Summary A contains current rate as the penultimate value and the
        # current-over-previous change in the final column.
        "unemployment_rate_pct": unemployment[-2],
        "unemployment_change_pp": unemployment[-1],
        "average_hourly_earnings_mom_pct": wage_mom,
        "average_hourly_earnings_yoy_pct": wage_yoy,
        "consensus_available": False,
        "surprise_computed": False,
        "historical_archive_vintage": True,
    }


class BLSHistoricalReleaseStore:
    """Append-only archive-vintage store separate from first-seen live releases."""

    def __init__(self, runtime: Any) -> None:
        self.runtime = runtime
        self._conn = runtime._conn
        self._lock = runtime._lock
        self._ensure_table()

    def _ensure_table(self) -> None:
        with self._lock, self._conn:
            self._conn.execute("""
                CREATE TABLE IF NOT EXISTS macro_bls_historical_releases(
                    release_id TEXT PRIMARY KEY,
                    family TEXT NOT NULL,
                    period TEXT NOT NULL,
                    source_url TEXT NOT NULL,
                    published_at REAL NOT NULL,
                    fetched_at REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    source_sha256 TEXT NOT NULL,
                    contract_version TEXT NOT NULL,
                    created_ts REAL NOT NULL,
                    UNIQUE(family,period,published_at,source_sha256)
                )""")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS ix_macro_bls_hist_causal "
                "ON macro_bls_historical_releases(family,published_at,period)")
            self._conn.execute("""
                CREATE TRIGGER IF NOT EXISTS macro_bls_historical_releases_immutable_update
                BEFORE UPDATE ON macro_bls_historical_releases
                BEGIN SELECT RAISE(ABORT,'immutable BLS historical release'); END""")
            self._conn.execute("""
                CREATE TRIGGER IF NOT EXISTS macro_bls_historical_releases_immutable_delete
                BEFORE DELETE ON macro_bls_historical_releases
                BEGIN SELECT RAISE(ABORT,'immutable BLS historical release'); END""")

    def has(self, spec: BLSReleaseSpec) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM macro_bls_historical_releases "
                "WHERE family=? AND period=? AND published_at=? LIMIT 1",
                (spec.family, spec.period, float(spec.published_at)),
            ).fetchone()
        return row is not None

    def ingest(self, spec: BLSReleaseSpec, *, html: str, payload: dict[str, Any],
               fetched_at: float | None = None) -> dict[str, Any]:
        if spec.family not in FAMILIES or payload.get("family") != spec.family:
            raise ValueError("BLS_HISTORICAL_FAMILY_MISMATCH")
        if payload.get("period") != spec.period:
            raise ValueError("BLS_HISTORICAL_PERIOD_MISMATCH")
        if not _official_historical_bls_url(spec.source_url):
            raise ValueError("BLS_HISTORICAL_UNOFFICIAL_SOURCE")
        published_at = float(spec.published_at)
        fetched = float(time.time() if fetched_at is None else fetched_at)
        if not math.isfinite(published_at) or published_at <= 0:
            raise ValueError("BLS_HISTORICAL_PUBLISHED_AT_INVALID")
        if not math.isfinite(fetched) or fetched <= 0 or fetched+300.0 < published_at:
            raise ValueError("BLS_HISTORICAL_FETCHED_AT_INVALID")
        source_sha = _sha((html or "").encode("utf-8"))
        release_id = "macro-bls-hist-" + _sha(
            f"{spec.family}|{spec.period}|{published_at:.6f}|{source_sha}")[:28]
        with self._lock, self._conn:
            existing = self._conn.execute(
                "SELECT release_id FROM macro_bls_historical_releases "
                "WHERE family=? AND period=? AND published_at=? AND source_sha256=?",
                (spec.family, spec.period, published_at, source_sha),
            ).fetchone()
            if existing:
                return {"status": "CACHED", "release_id": str(existing[0]),
                        "family": spec.family, "period": spec.period,
                        "published_at": published_at}
            self._conn.execute(
                "INSERT INTO macro_bls_historical_releases("
                "release_id,family,period,source_url,published_at,fetched_at,payload_json,"
                "source_sha256,contract_version,created_ts) VALUES(?,?,?,?,?,?,?,?,?,?)",
                (release_id, spec.family, spec.period, spec.source_url, published_at,
                 fetched, _json(payload), source_sha,
                 BLS_HISTORICAL_BOOTSTRAP_VERSION, time.time()),
            )
        return {"status": "STORED", "release_id": release_id,
                "family": spec.family, "period": spec.period,
                "published_at": published_at}

    def latest_admissible(self, family: str, captured_ts: float) -> dict[str, Any]:
        # A long collector transaction is not evidence that the archive
        # table is missing. The file-backed API sees committed rows only.
        if family in FAMILIES and getattr(self.runtime, "_training_database_path", None):
            from .g1_short_horizon_runtime import training_reader
            try:
                with training_reader(self.runtime) as reader:
                    row = _lookup_release(reader, family, captured_ts)
            except sqlite3.Error:
                return {"status": "UNAVAILABLE", "family": family,
                        "reason": "BLS_HISTORICAL_READ_UNAVAILABLE"}
            return _release_result(row, family)
        return _latest_historical_release(self.runtime, family, captured_ts)

    def status(self) -> dict[str, Any]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT family,COUNT(*),MIN(published_at),MAX(published_at) "
                "FROM macro_bls_historical_releases GROUP BY family").fetchall()
        materialized = {
            str(row[0]): {
                "row_n": int(row[1]),
                "first_published_at": float(row[2]),
                "latest_published_at": float(row[3]),
            } for row in rows
        }
        return {
            "contract_version": BLS_HISTORICAL_BOOTSTRAP_VERSION,
            "families": {family: materialized.get(family, {
                "row_n": 0, "first_published_at": None, "latest_published_at": None,
            }) for family in FAMILIES},
            "causal_rule": "published_at<=T0",
            "source_kind": "OFFICIAL_ARCHIVED_RELEASE_COPY",
            "mutates_historical_t0_rows": False,
            "current_revised_series_backfill": False,
            "research_only": True,
            "production_authority": False,
        }


def _table_exists(runtime: Any, table: str) -> bool:
    connection = runtime._conn
    cache = getattr(runtime, "_bls_table_exists_cache", None)
    if cache is not None and cache[0] is connection and table in cache[1]:
        return True
    lock = getattr(runtime, "_lock", None)
    acquired = False
    if lock is not None:
        try:
            acquired = lock.acquire(timeout=0.25)
        except Exception:
            acquired = False
        if not acquired:
            return False
    try:
        row = runtime._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        exists = row is not None
        if exists:
            cache = getattr(runtime, "_bls_table_exists_cache", None)
            if cache is None or cache[0] is not connection:
                cache = (connection, set())
                try:
                    runtime._bls_table_exists_cache = cache
                except (AttributeError, TypeError):
                    pass
            cache[1].add(table)
        return exists
    except Exception:
        return False
    finally:
        if acquired and lock is not None:
            lock.release()


def _latest_historical_release(runtime: Any, family: str,
                               captured_ts: float) -> dict[str, Any]:
    if family not in FAMILIES or not _table_exists(runtime, "macro_bls_historical_releases"):
        return {"status": "UNAVAILABLE", "family": family,
                "reason": "NO_HISTORICAL_BLS_TABLE"}
    with runtime._lock:
        row = _lookup_release(runtime._conn, family, captured_ts)
    return _release_result(row, family)


def _lookup_release(connection: sqlite3.Connection, family: str, captured_ts: float):
    return connection.execute(
        "SELECT release_id,period,source_url,published_at,fetched_at,payload_json,"
        "source_sha256,contract_version FROM macro_bls_historical_releases "
        "WHERE family=? AND published_at<=? "
        "ORDER BY published_at DESC,created_ts DESC LIMIT 1",
        (family, float(captured_ts)),
    ).fetchone()


def _release_result(row: Any, family: str) -> dict[str, Any]:
    if row is None:
        return {"status": "UNAVAILABLE", "family": family,
                "reason": "NO_ARCHIVE_RELEASE_BEFORE_T0"}
    payload = json.loads(str(row[5]))
    if (family == "CPI" and row[1] == CPI_OMITTED_ANNUAL_COMPARISON_PERIOD
            and _bls_archive_identity(str(row[2])) is not None
            and any(payload.get(key) is not None for key in ("headline_yoy_pct", "core_yoy_pct"))):
        # Older positional parsing skipped dashes and stored shifted columns.
        # Keep that immutable source row out of new feature generation.
        return {"status": "UNAVAILABLE", "family": family, "period": row[1],
                "reason": "BLS_ARCHIVE_CPI_COLUMNS_MISALIGNED"}
    return {
        "status": "VALID", "family": family,
        "release_id": str(row[0]), "period": str(row[1]),
        "source_url": str(row[2]), "published_at": float(row[3]),
        "available_at": float(row[3]), "fetched_at": float(row[4]),
        "payload": payload, "source_sha256": str(row[6]),
        "contract_version": str(row[7]),
        "official_source_verified": True,
        "historical_reconstruction": True,
        "provenance": str(
            (payload or {}).get("source_kind")
            or "OFFICIAL_BLS_ARCHIVE_POINT_IN_TIME"
        ),
        "causal_rule": "published_at<=T0",
        "research_only": True,
        "production_authority": False,
    }


def historical_feature_records_from_runtime(
        runtime: Any, *, instrument: str, t0: float, horizon: int) -> tuple[
            dict[str, Any], dict[str, dict[str, Any]]]:
    """Read old-T0 CPI/NFP features without mutating the frozen observation."""
    from .edge_discovery.feature_view import feature_value

    values: dict[str, Any] = {}
    provenance: dict[str, dict[str, Any]] = {}
    for family, mapping in (("CPI", CPI_FEATURES), ("NFP", NFP_FEATURES)):
        release = _latest_historical_release(runtime, family, t0)
        if release.get("status") != "VALID":
            continue
        payload = release.get("payload") or {}
        source_kind = str(
            payload.get("source_kind") or "OFFICIAL_BLS_ARCHIVE_POINT_IN_TIME"
        )
        asof = float(release["published_at"])
        for source_name, feature_id in mapping.items():
            value = _finite(payload.get(source_name))
            if value is None:
                continue
            record = feature_value(
                instrument=instrument, t0=t0, horizon=horizon,
                feature_id=feature_id, value=value, asof=asof,
                historical_available=True, live_available=True,
                training_eligible=True, dependency_group=f"macro_release:{family}",
            )
            if not record.training_eligible:
                continue
            values[feature_id] = record
            provenance[feature_id] = {
                "provenance": source_kind,
                "release_id": release["release_id"],
                "release_family": family,
                "release_period": release["period"],
                "published_at": asof,
                "available_at": asof,
                "source_url": release["source_url"],
                "source_sha256": release["source_sha256"],
                "official_source_verified": True,
                "historical_reconstruction": True,
                "old_t0_row_mutated": False,
                "current_revised_series_backfill": False,
                "future_points_used": False,
            }
    return values, provenance


class OfficialBLSArchiveSource:
    def __init__(self, *, timeout_sec: float = 12.0) -> None:
        self.timeout_sec = max(4.0, min(30.0, float(timeout_sec)))

    def _client(self, *, proxy: str | None) -> httpx.Client:
        from .macro_transport_refinement import BROWSER_USER_AGENT
        return httpx.Client(
            timeout=self.timeout_sec, follow_redirects=True,
            proxy=proxy, trust_env=False,
            headers={
                "User-Agent": BROWSER_USER_AGENT,
                "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.8",
            },
        )

    def _fetch_official_text(self, url: str) -> str:
        """Fetch one official page directly before using the configured proxy.

        The shared proxy can be denied by BLS even when the same immutable
        official page is reachable from the GitHub runner itself.  Route
        selection is transport-only: both paths request the identical BLS URL
        and every response still passes the canonical official-host guard.
        """
        from .macro_transport_refinement import macro_proxy_url

        proxy = macro_proxy_url()
        routes: list[tuple[str, str | None]] = [("DIRECT_OFFICIAL", None)]
        if proxy:
            routes.append(("CONFIGURED_PROXY", proxy))
        errors: list[str] = []
        for route_name, route_proxy in routes:
            try:
                with self._client(proxy=route_proxy) as client:
                    return self._validated_response(client.get(url))
            except (httpx.HTTPError, ValueError, TypeError) as exc:
                # Route labels are enough for diagnostics.  Exception strings
                # from proxy connection failures can contain credentials.
                errors.append(f"{route_name}:{type(exc).__name__}")
        raise ValueError(
            "BLS_HISTORICAL_OFFICIAL_TRANSPORT_EXHAUSTED:"
            + "|".join(errors)
        )

    @staticmethod
    def _validated_response(response: httpx.Response) -> str:
        response.raise_for_status()
        if not _official_bls_url(str(response.url)):
            raise ValueError("BLS_HISTORICAL_REDIRECT_REJECTED")
        text = response.text
        if len(text) < 200:
            raise ValueError("BLS_HISTORICAL_RESPONSE_TOO_SHORT")
        return text

    def schedule(self, year: int) -> list[BLSReleaseSpec]:
        url = BLS_SCHEDULE_TEMPLATE.format(year=int(year))
        html = self._fetch_official_text(url)
        return parse_bls_schedule(html, year=int(year))

    def atom_manifest(self, family: str) -> tuple[str, list[str]]:
        if family not in FAMILIES:
            raise ValueError("BLS_ATOM_FAMILY_INVALID")
        url = BLS_ATOM_FEEDS[family]
        feed = self._fetch_official_text(url)
        return feed, parse_bls_atom_archive_urls(feed, family=family)

    def archive_index_manifest(self, family: str) -> tuple[str, list[str]]:
        if family not in FAMILIES:
            raise ValueError("BLS_ARCHIVE_INDEX_FAMILY_INVALID")
        url = BLS_ARCHIVE_INDEXES[family]
        html = self._fetch_official_text(url)
        return html, parse_bls_archive_index_urls(
            html, family=family, source_url=url)

    def archive_from_manifest(
        self, *, family: str, source_url: str,
    ) -> tuple[BLSReleaseSpec, float, str, dict[str, Any]]:
        if family not in FAMILIES or _bls_archive_identity(source_url) is None:
            raise ValueError("BLS_HISTORICAL_UNOFFICIAL_ARCHIVE_URL")
        html = self._fetch_official_text(source_url)
        spec = parse_bls_archive_spec(
            html, family=family, source_url=source_url)
        payload = (
            parse_cpi_archive(html, expected_period=spec.period)
            if family == "CPI"
            else parse_nfp_archive(html, expected_period=spec.period)
        )
        return spec, time.time(), html, payload

    def archive(self, spec: BLSReleaseSpec) -> tuple[float, str, dict[str, Any]]:
        if not _official_bls_url(spec.source_url):
            raise ValueError("BLS_HISTORICAL_UNOFFICIAL_ARCHIVE_URL")
        html = self._fetch_official_text(spec.source_url)
        payload = (
            parse_cpi_archive(html, expected_period=spec.period)
            if spec.family == "CPI"
            else parse_nfp_archive(html, expected_period=spec.period)
        )
        return time.time(), html, payload


_OBSERVATION_SPAN_CACHE: dict[int, tuple[float, tuple[float, float] | None]] = {}


def observation_span(runtime: Any) -> tuple[float, float] | None:
    runtime_id = id(runtime)
    now = time.monotonic()
    cached = _OBSERVATION_SPAN_CACHE.get(runtime_id)
    if cached is not None and (now - cached[0]) < 60.0:
        return cached[1]
    if not _table_exists(runtime, "g1s_observations"):
        return None

    lock = getattr(runtime, "_lock", None)
    acquired = False
    if lock is not None:
        try:
            acquired = lock.acquire(timeout=0.25)
        except Exception:
            acquired = False
    if lock is not None and not acquired:
        return cached[1] if cached is not None else None

    try:
        # Separate LIMIT 1 probes use ix_g1s_obs_captured_ts in both directions;
        # a combined MIN/MAX may scan the whole multi-GiB observation index.
        first = runtime._conn.execute(
            "SELECT captured_ts FROM g1s_observations WHERE captured_ts IS NOT NULL "
            "ORDER BY captured_ts ASC LIMIT 1").fetchone()
        last = runtime._conn.execute(
            "SELECT captured_ts FROM g1s_observations WHERE captured_ts IS NOT NULL "
            "ORDER BY captured_ts DESC LIMIT 1").fetchone()
    except Exception:
        return cached[1] if cached is not None else None
    finally:
        if acquired and lock is not None:
            lock.release()

    if first is None or last is None:
        span: tuple[float, float] | None = None
    else:
        start, end = float(first[0]), float(last[0])
        span = (start, end) if math.isfinite(start) and math.isfinite(end) else None
    _OBSERVATION_SPAN_CACHE[runtime_id] = (now, span)
    return span


class BLSHistoricalBootstrapRuntime:
    """Low-frequency archive materializer; no request-path network work."""

    def __init__(self, store: BLSHistoricalReleaseStore, *, poll_sec: float = 86400.0,
                 startup_delay_sec: float = 180.0) -> None:
        self.store = store
        self.source = OfficialBLSArchiveSource()
        self.poll_sec = max(6*3600.0, float(poll_sec))
        self.startup_delay_sec = max(30.0, float(startup_delay_sec))
        self._stop = threading.Event(); self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock(); self.running = False
        self.last_started_at: float | None = None
        self.last_finished_at: float | None = None
        self.last_result: dict[str, Any] | None = None
        self.last_error: str | None = None

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run, name="bls-historical-bootstrap", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set(); self._wake.set()

    def refresh(self, *, now: float | None = None) -> dict[str, Any]:
        with self._lock:
            if self.running:
                return {"status": "IN_PROGRESS", "research_only": True}
            self.running = True
        self.last_started_at = time.time()
        errors: dict[str, str] = {}
        stored: list[dict[str, Any]] = []
        skipped = 0
        try:
            span = observation_span(self.store.runtime)
            if span is None:
                result = {
                    "status": "NO_OBSERVATIONS", "stored": [], "skipped": 0,
                    "errors": {}, "research_only": True, "production_authority": False,
                }
                self.last_result = result; self.last_error = None
                return result
            now_ts = time.time() if now is None else float(now)
            start_ts = max(0.0, span[0]-HISTORICAL_LOOKBACK_BUFFER_SEC)
            end_ts = min(span[1], now_ts)
            start_year = datetime.fromtimestamp(start_ts, tz=ZoneInfo("UTC")).year
            end_year = datetime.fromtimestamp(end_ts, tz=ZoneInfo("UTC")).year
            years = list(range(start_year, end_year+1))
            if len(years) > MAX_BOOTSTRAP_CALENDAR_YEARS:
                raise RuntimeError("BLS_HISTORICAL_OBSERVATION_SPAN_TOO_WIDE")
            specs: list[BLSReleaseSpec] = []
            for year in years:
                try:
                    specs.extend(self.source.schedule(year))
                except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                    errors[f"schedule:{year}"] = f"{type(exc).__name__}:{str(exc)[:180]}"
            dedup = {
                (item.family, item.period, item.published_at): item for item in specs
                if start_ts <= item.published_at <= end_ts+1e-6
            }
            for spec in sorted(dedup.values(), key=lambda item: item.published_at):
                if self.store.has(spec):
                    skipped += 1
                    continue
                try:
                    fetched_at, html, payload = self.source.archive(spec)
                    stored.append(self.store.ingest(
                        spec, html=html, payload=payload, fetched_at=fetched_at))
                except (httpx.HTTPError, ValueError, RuntimeError) as exc:
                    errors[f"{spec.family}:{spec.period}"] = (
                        f"{type(exc).__name__}:{str(exc)[:180]}")
            result = {
                "status": "PARTIAL" if errors else "OK",
                "observation_span": {"first_t0": span[0], "latest_t0": span[1]},
                "bootstrap_window": {"start_ts": start_ts, "end_ts": end_ts},
                "calendar_years": years,
                "candidate_release_n": len(dedup),
                "stored": stored, "skipped": skipped, "errors": errors,
                "source_kind": "OFFICIAL_BLS_ARCHIVED_RELEASE_COPY",
                "current_revised_series_backfill": False,
                "old_t0_rows_mutated": False,
                "research_only": True, "production_authority": False,
            }
            self.last_result = result
            self.last_error = _json(errors) if errors else None
            return result
        finally:
            self.last_finished_at = time.time()
            with self._lock:
                self.running = False

    def _run(self) -> None:
        if self._stop.wait(self.startup_delay_sec):
            return
        while not self._stop.is_set():
            self.refresh()
            self._wake.wait(self.poll_sec); self._wake.clear()

    def status(self) -> dict[str, Any]:
        span = observation_span(self.store.runtime)
        return {
            "contract_version": BLS_HISTORICAL_BOOTSTRAP_VERSION,
            "running": self.running,
            "poll_sec": self.poll_sec,
            "startup_delay_sec": self.startup_delay_sec,
            "last_started_at": self.last_started_at,
            "last_finished_at": self.last_finished_at,
            "last_error": self.last_error,
            "last_result": self.last_result,
            "observation_span": (
                {"first_t0": span[0], "latest_t0": span[1]} if span else None),
            "store": self.store.status(),
            "official_source_only": True,
            "release_timestamp_source": "BLS_OFFICIAL_CALENDAR_OR_ARCHIVE_EMBARGO",
            "value_source": "BLS_ARCHIVED_NEWS_RELEASE",
            "current_revised_series_backfill": False,
            "old_t0_rows_mutated": False,
            "research_only": True,
            "production_authority": False,
        }
