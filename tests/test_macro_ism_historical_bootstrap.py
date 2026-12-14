import sqlite3
import threading
from datetime import datetime
from zoneinfo import ZoneInfo

import httpx
import pytest

from seiltanzer.macro_ism_historical_bootstrap import (
    ISM_RELEASE_CALENDAR_URL,
    ISMHistoricalReleaseStore,
    OfficialISMHistoricalSource,
    _candidate_roundup_urls,
    feature_records_from_runtime,
    parse_ism_historical_direct_report,
    parse_ism_historical_roundup,
    parse_ism_release_calendar,
)
from seiltanzer.macro_ism_historical_ede_refinement import (
    install_ism_historical_ede_refinement,
)


class _Runtime:
    def __init__(self):
        self._conn = sqlite3.connect(":memory:", check_same_thread=False)
        self._lock = threading.RLock()


JUNE_MFG_URL = (
    "https://www.ismworld.org/supply-management-news-and-reports/"
    "news-publications/inside-supply-management-magazine/blog/2025/2025-07/"
    "report-on-business-roundup-june-manufacturing-pmi/"
)
JULY_MFG_URL = (
    "https://www.ismworld.org/supply-management-news-and-reports/"
    "news-publications/inside-supply-management-magazine/blog/2025/2025-08/"
    "report-on-business-roundup-july-2025-manufacturing-pmi/"
)
JUNE_SERVICES_URL = (
    "https://www.ismworld.org/supply-management-news-and-reports/"
    "news-publications/inside-supply-management-magazine/blog/2025/2025-07/"
    "report-on-business-roundup-june-2025-services-pmi/"
)
JULY_SERVICES_URL = (
    "https://www.ismworld.org/supply-management-news-and-reports/"
    "news-publications/inside-supply-management-magazine/blog/2025/2025-08/"
    "report-on-business-roundup-july-2025-services-pmi/"
)

JUNE_MFG_HTML = """
<html><body>
<h1>Report On Business® Roundup: June Manufacturing PMI®</h1>
<div>July 01, 2025</div>
<p>The Manufacturing PMI® for June registered 49 percent as the sector remained in contraction.</p>
</body></html>
"""

JULY_MFG_HTML = """
<html><body>
<h1>Report On Business® Roundup: July Manufacturing PMI®</h1>
<div>August 01, 2025</div>
<p>When the Manufacturing PMI® for July registered 48 percent, the reading was below expectations.</p>
</body></html>
"""

JUNE_SERVICES_HTML = """
<html><body>
<h1>Report On Business® Roundup: June Services PMI®</h1>
<div>July 03, 2025</div>
<p>The Services PMI® registered 50.8 percent in June, returning the sector to expansion.</p>
</body></html>
"""

JULY_SERVICES_HTML = """
<html><body>
<h1>Report On Business® Roundup: July Services PMI®</h1>
<div>August 05, 2025</div>
<p>The Services PMI® registered 50.1 percent on Tuesday, coming in below expectations.</p>
</body></html>
"""

RELEASE_CALENDAR_2026 = """
<html><body>
<h1>Release Dates for the ISM Manufacturing and Services PMI Reports</h1>
<h2>2026 ISM PMI Reports Release Dates</h2>
<table><tr><th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th></tr>
<tr><td>July 2026</td><td>1</td><td>6**</td></tr>
<tr><td>August 2026</td><td>3</td><td>5</td></tr>
</table><p>Reports are issued by the official ISM business survey panels.</p>
</body></html>
"""
JUNE_2026_DIRECT_URL = (
    "https://www.ismworld.org/supply-management-news-and-reports/"
    "reports/ism-pmi-reports/pmi/june/"
)
JUNE_2026_DIRECT = """
<html><body><h1>June 2026 ISM Manufacturing PMI Report</h1>
<p>The report was issued today by the Institute for Supply Management.</p>
<table>
<tr><th>Index</th><th>Jun</th><th>May</th><th>Change</th></tr>
<tr><td>Manufacturing PMI</td><td>53.3</td><td>54.0</td><td>-0.7</td></tr>
<tr><td>New Orders</td><td>56.0</td><td>56.8</td><td>-0.8</td></tr>
<tr><td>Production</td><td>52.2</td><td>54.3</td><td>-2.1</td></tr>
</table></body></html>
"""


def _parse(html, *, family, period, url):
    return parse_ism_historical_roundup(
        html, family=family, period=period, source_url=url)


def test_candidate_urls_cover_pre_and_post_rebrand_official_slugs():
    urls = _candidate_roundup_urls("ISM_MANUFACTURING", "2025-07")
    assert any("ism-pmi-reports-roundup-july-2025-manufacturing" in url for url in urls)
    assert any("report-on-business-roundup-july-2025-manufacturing-pmi" in url for url in urls)
    assert all("/2025/2025-08/" in url for url in urls)


def test_official_calendar_binds_direct_report_to_exact_release_day():
    calendar = parse_ism_release_calendar(
        RELEASE_CALENDAR_2026, year=2026,
        source_url=ISM_RELEASE_CALENDAR_URL,
    )
    expected = datetime(
        2026, 7, 1, 10, 0, tzinfo=ZoneInfo("America/New_York")
    ).timestamp()
    assert calendar[("ISM_MANUFACTURING", "2026-06")] == expected

    parsed = parse_ism_historical_direct_report(
        JUNE_2026_DIRECT,
        family="ISM_MANUFACTURING",
        period="2026-06",
        source_url=JUNE_2026_DIRECT_URL,
        calendar_html=RELEASE_CALENDAR_2026,
    )
    assert parsed["pmi"] == 53.3
    assert parsed["published_at"] == expected
    assert parsed["publication_date"] == "2026-07-01"
    assert parsed["source_kind"] == (
        "OFFICIAL_MONTHLY_REPORT_WITH_OFFICIAL_RELEASE_CALENDAR"
    )
    assert parsed["llm_used"] is False


def test_official_calendar_binds_families_by_verified_headers():
    reordered = RELEASE_CALENDAR_2026.replace(
        "<th>Month</th><th>Manufacturing PMI</th><th>Services PMI</th>",
        "<th>Services PMI</th><th>Manufacturing PMI</th><th>Month</th>",
    ).replace(
        "<td>July 2026</td><td>1</td><td>6**</td>",
        "<td>6**</td><td>1</td><td>July 2026</td>",
    ).replace(
        "<td>August 2026</td><td>3</td><td>5</td>",
        "<td>5</td><td>3</td><td>August 2026</td>",
    )
    calendar = parse_ism_release_calendar(reordered, year=2026)
    assert calendar[("ISM_MANUFACTURING", "2026-06")] == datetime(
        2026, 7, 1, 10, 0, tzinfo=ZoneInfo("America/New_York")
    ).timestamp()
    assert calendar[("ISM_SERVICES", "2026-06")] == datetime(
        2026, 7, 6, 10, 0, tzinfo=ZoneInfo("America/New_York")
    ).timestamp()

    duplicated = RELEASE_CALENDAR_2026.replace(
        "<th>Services PMI</th>", "<th>Manufacturing PMI</th>"
    )
    with pytest.raises(ValueError, match="HEADERS_DUPLICATED"):
        parse_ism_release_calendar(duplicated, year=2026)


def test_direct_report_rejects_calendar_or_content_period_mismatch():
    with pytest.raises(ValueError, match="DIRECT_CONTENT_PERIOD_MISMATCH"):
        parse_ism_historical_direct_report(
            JUNE_2026_DIRECT.replace("June 2026", "May 2026"),
            family="ISM_MANUFACTURING",
            period="2026-06",
            source_url=JUNE_2026_DIRECT_URL,
            calendar_html=RELEASE_CALENDAR_2026,
        )
    with pytest.raises(ValueError, match="CALENDAR_TITLE_YEAR_MISMATCH"):
        parse_ism_historical_direct_report(
            JUNE_2026_DIRECT,
            family="ISM_MANUFACTURING",
            period="2026-06",
            source_url=JUNE_2026_DIRECT_URL,
            calendar_html=RELEASE_CALENDAR_2026.replace("2026 ISM", "2025 ISM"),
        )


def test_source_falls_back_from_blocked_roundups_to_direct_report_and_calendar(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == JUNE_2026_DIRECT_URL:
            return httpx.Response(200, text=JUNE_2026_DIRECT, request=request)
        if url == ISM_RELEASE_CALENDAR_URL:
            return httpx.Response(200, text=RELEASE_CALENDAR_2026, request=request)
        return httpx.Response(403, text="blocked", request=request)

    source = OfficialISMHistoricalSource()
    monkeypatch.setattr(
        source,
        "_client",
        lambda: httpx.Client(
            transport=httpx.MockTransport(handler), follow_redirects=True,
        ),
    )
    _, html, parsed, supporting = source.fetch_with_evidence(
        "ISM_MANUFACTURING", "2026-06"
    )
    assert html == JUNE_2026_DIRECT
    assert parsed["pmi"] == 53.3
    assert parsed["source_kind"].startswith("OFFICIAL_MONTHLY_REPORT")
    assert supporting == ({
        "format": "HTML_ISM_RELEASE_CALENDAR",
        "year": 2026,
        "source_url": ISM_RELEASE_CALENDAR_URL,
        "content": RELEASE_CALENDAR_2026,
    },)


def test_manufacturing_roundup_uses_official_release_day_at_10_et():
    parsed = _parse(
        JULY_MFG_HTML, family="ISM_MANUFACTURING", period="2025-07",
        url=JULY_MFG_URL)
    expected = datetime(
        2025, 8, 1, 10, 0, tzinfo=ZoneInfo("America/New_York")
    ).timestamp()
    assert parsed["pmi"] == 48.0
    assert parsed["published_at"] == expected
    assert parsed["publication_date"] == "2025-08-01"
    assert parsed["source_kind"] == "OFFICIAL_DATED_ROUNDUP_POST_RELEASE_REPRODUCTION"
    assert parsed["source_vintage_guarantee"] == "OFFICIAL_DATED_PAGE_NOT_FIRST_REPORT_HTML"
    assert parsed["llm_used"] is False


def test_rebranded_official_titles_preserve_registered_marks():
    manufacturing = """
    <html><body><h1>ISM® PMI® Reports Roundup: July Manufacturing</h1>
    <div>August 03, 2026</div>
    <p>In the same month the composite PMI® registered 55.6 percent, its
    strongest reading in several years according to the official report.</p>
    </body></html>
    """
    services = """
    <html><body><h1>ISM® PMI® Reports Roundup: July Services</h1>
    <div>August 05, 2026</div>
    <p>The composite PMI® reading was steady, increasing 0.1 percentage point
    to 54.1 percent despite mixed employment conditions.</p>
    </body></html>
    """
    mfg_url = (
        "https://www.ismworld.org/supply-management-news-and-reports/"
        "news-publications/inside-supply-management-magazine/blog/2026/2026-08/"
        "ism-pmi-reports-roundup-july-2026-manufacturing/"
    )
    services_url = (
        "https://www.ismworld.org/supply-management-news-and-reports/"
        "news-publications/inside-supply-management-magazine/blog/2026/2026-08/"
        "ism-pmi-reports-roundup-july-2026-services/"
    )
    assert _parse(
        manufacturing, family="ISM_MANUFACTURING", period="2026-07",
        url=mfg_url,
    )["pmi"] == 55.6
    assert _parse(
        services, family="ISM_SERVICES", period="2026-07", url=services_url,
    )["pmi"] == 54.1


def test_services_roundup_rejects_url_period_mismatch_before_content_parse():
    with pytest.raises(ValueError, match="ISM_HISTORICAL_URL_PERIOD_MISMATCH"):
        _parse(
            JULY_SERVICES_HTML, family="ISM_SERVICES", period="2025-06",
            url=JULY_SERVICES_URL)


def test_services_roundup_rejects_title_period_mismatch_after_url_matches():
    # The URL/period pair is internally consistent for June, but the page body is
    # deliberately July. This exercises the independent content/title gate rather
    # than expecting it to run before the stronger URL-period gate.
    with pytest.raises(ValueError, match="ISM_HISTORICAL_TITLE_PERIOD_FAMILY_MISMATCH"):
        _parse(
            JULY_SERVICES_HTML, family="ISM_SERVICES", period="2025-06",
            url=JUNE_SERVICES_URL)


def test_services_roundup_rejects_wrong_family():
    with pytest.raises(ValueError):
        _parse(
            JULY_SERVICES_HTML, family="ISM_MANUFACTURING", period="2025-07",
            url=JULY_SERVICES_URL)


def test_store_computes_change_only_from_immediately_previous_official_roundup():
    runtime = _Runtime()
    runtime._conn.execute(
        "CREATE TABLE g1s_observations(observation_id TEXT PRIMARY KEY, captured_ts REAL, "
        "frozen_features_json TEXT)")
    runtime._conn.execute(
        "INSERT INTO g1s_observations VALUES('obs-1',200.0,'{\"original\":true}')")
    store = ISMHistoricalReleaseStore(runtime)

    june = store.ingest(
        _parse(JUNE_MFG_HTML, family="ISM_MANUFACTURING", period="2025-06",
               url=JUNE_MFG_URL),
        html=JUNE_MFG_HTML, fetched_at=2_000_000_000.0,
        require_previous=False,
    )
    july = store.ingest(
        _parse(JULY_MFG_HTML, family="ISM_MANUFACTURING", period="2025-07",
               url=JULY_MFG_URL),
        html=JULY_MFG_HTML, fetched_at=2_000_000_000.0,
        require_previous=True,
    )
    assert june["change_pp"] is None
    assert july["change_pp"] == -1.0

    current = store.latest_admissible("ISM_MANUFACTURING", july["published_at"])
    assert current["release_id"] == july["release_id"]
    assert current["pmi"] == 48.0
    assert current["change_pp"] == -1.0
    assert current["previous_release_id"] == june["release_id"]

    frozen = runtime._conn.execute(
        "SELECT frozen_features_json FROM g1s_observations WHERE observation_id='obs-1'"
    ).fetchone()[0]
    assert frozen == '{"original":true}'
    with pytest.raises(sqlite3.DatabaseError):
        runtime._conn.execute(
            "UPDATE macro_ism_historical_releases SET period='2099-01'")


def test_store_rejects_gap_before_immutable_change_derivative():
    runtime = _Runtime()
    store = ISMHistoricalReleaseStore(runtime)
    with pytest.raises(ValueError, match="ISM_HISTORICAL_PREVIOUS_RELEASE_MISSING"):
        store.ingest(
            _parse(JULY_SERVICES_HTML, family="ISM_SERVICES", period="2025-07",
                   url=JULY_SERVICES_URL),
            html=JULY_SERVICES_HTML, fetched_at=2_000_000_000.0,
            require_previous=True,
        )
    assert runtime._conn.execute(
        "SELECT COUNT(*) FROM macro_ism_historical_releases"
    ).fetchone()[0] == 0


def test_repeated_market_t0s_reuse_one_ism_release_id_and_never_backfill_current_page():
    runtime = _Runtime()
    store = ISMHistoricalReleaseStore(runtime)
    june = store.ingest(
        _parse(JUNE_SERVICES_HTML, family="ISM_SERVICES", period="2025-06",
               url=JUNE_SERVICES_URL),
        html=JUNE_SERVICES_HTML, fetched_at=2_000_000_000.0,
        require_previous=False,
    )
    july = store.ingest(
        _parse(JULY_SERVICES_HTML, family="ISM_SERVICES", period="2025-07",
               url=JULY_SERVICES_URL),
        html=JULY_SERVICES_HTML, fetched_at=2_000_000_000.0,
        require_previous=True,
    )
    t0 = july["published_at"] + 1.0

    first, first_prov = feature_records_from_runtime(
        runtime, instrument="NAS100", t0=t0, horizon=30)
    later, later_prov = feature_records_from_runtime(
        runtime, instrument="NAS100", t0=t0+3600.0, horizon=30)
    feature_id = "macro.ism_services_pmi_change_pp"
    assert first[feature_id].value == pytest.approx(-0.7)
    assert first[feature_id].dependency_group == "macro_release:ISM_SERVICES"
    assert first_prov[feature_id]["release_id"] == july["release_id"]
    assert later_prov[feature_id]["release_id"] == july["release_id"]
    assert first_prov[feature_id]["current_mutable_report_backfill"] is False
    assert first_prov[feature_id]["future_points_used"] is False
    assert first_prov[feature_id]["llm_used"] is False


def test_direct_report_provenance_preserves_release_calendar_evidence():
    runtime = _Runtime()
    parsed = parse_ism_historical_direct_report(
        JUNE_2026_DIRECT,
        family="ISM_MANUFACTURING",
        period="2026-06",
        source_url=JUNE_2026_DIRECT_URL,
        calendar_html=RELEASE_CALENDAR_2026,
    )
    ISMHistoricalReleaseStore(runtime).ingest(
        parsed, html=JUNE_2026_DIRECT, fetched_at=2_000_000_000.0,
        require_previous=False,
    )
    _, provenance = feature_records_from_runtime(
        runtime,
        instrument="NAS100",
        t0=parsed["published_at"] + 1.0,
        horizon=30,
    )
    item = provenance["macro.ism_manufacturing_pmi"]
    assert item["provenance"] == (
        "OFFICIAL_ISM_DIRECT_REPORT_WITH_RELEASE_CALENDAR_POINT_IN_TIME"
    )
    assert item["release_calendar_source_url"] == ISM_RELEASE_CALENDAR_URL
    assert item["release_calendar_source_sha256"] == parsed[
        "release_calendar_source_sha256"
    ]


def test_ism_registry_ids_become_historically_available_without_changing_id_universe():
    from seiltanzer.edge_discovery import registry

    before_ids = {item.feature_id for item in registry.FEATURES}
    install_ism_historical_ede_refinement()
    after_ids = {item.feature_id for item in registry.FEATURES}
    definitions = {item.feature_id: item for item in registry.FEATURES}

    assert after_ids == before_ids
    assert definitions["macro.ism_manufacturing_pmi"].historical_availability == "AVAILABLE"
    assert definitions["macro.ism_services_pmi_change_pp"].historical_availability == "AVAILABLE"
    assert "macro.ism_manufacturing_new_orders" not in after_ids


def test_ism_api_reads_committed_snapshot_during_writer_transaction(tmp_path):
    runtime = _Runtime()
    runtime._conn.close()
    runtime._training_database_path = tmp_path / "archive.db"
    runtime._conn = sqlite3.connect(runtime._training_database_path)
    runtime._conn.execute("PRAGMA journal_mode=WAL")
    store = ISMHistoricalReleaseStore(runtime)
    family = "ISM_MANUFACTURING"
    row = store.ingest(
        _parse(JUNE_MFG_HTML, family=family, period="2025-06", url=JUNE_MFG_URL),
        html=JUNE_MFG_HTML, fetched_at=2_000_000_000.0, require_previous=False)
    t0 = row["published_at"]
    try:
        with runtime._lock:
            runtime._conn.execute("""INSERT INTO macro_ism_historical_releases
                SELECT 'pending',family,'2025-07',source_url,published_at+1,fetched_at,55,
                    NULL,NULL,source_sha256,payload_json,contract_version,created_ts+1
                FROM macro_ism_historical_releases""")
            assert store.latest_admissible(family, t0 + 1)["pmi"] == 49.0
            assert store.latest_admissible(family, t0 - 1)["reason"] == "NO_ISM_ROUNDUP_BEFORE_T0"
            assert store.latest_admissible(family, float("nan"))["reason"] == "INVALID_T0"
            runtime._training_database_path = tmp_path / "missing.db"
            assert store.latest_admissible(family, t0)["reason"] == "ISM_HISTORICAL_READ_UNAVAILABLE"
            assert not runtime._training_database_path.exists()
    finally:
        runtime._conn.rollback()
        runtime._conn.close()
