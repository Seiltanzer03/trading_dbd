from datetime import datetime

import pytest

from scripts.research_official_event_impulse import (
    EASTERN, RETAINED_RECEIPTS, bls_publication, bls_schedule, event_dataset,
    merge_publications, retained_publications,
)


@pytest.mark.parametrize('header,day,hour,minute', [
    ('Release is embargoed until USDL 26-1763 8:30 a.m. (ET) Tuesday, December 8, 2026', '12082026', 8, 30),
    ('For release 10:00 a.m. (ET) Tuesday, December 1, 2026', '12012026', 10, 0),
    ('Release is embargoed until 8:30 a.m. (EDT) Friday, October 16, 2026', '10162026', 8, 30),
])
def test_official_archive_clock_must_match_dated_page(header, day, hour, minute):
    expected = datetime.strptime(day, '%m%d%Y').replace(hour=hour, minute=minute, tzinfo=EASTERN)
    assert bls_publication(f'<b>{header}</b>', day) == expected.timestamp()
    with pytest.raises(ValueError, match='EMBARGO_DATE_MISMATCH'):
        bls_publication(header, '01012026')


def test_calendar_only_discovers_candidate_urls():
    day = datetime(2026, 12, 8, 8, 30, tzinfo=EASTERN).timestamp()
    calendar = ('<table><tr><td>Tuesday, December 8, 2026</td><td>08:30 AM</td>'
                '<td>Productivity and Costs (R) for Third Quarter 2026</td></tr></table>')
    assert bls_schedule(calendar, day+1, day+3600) == set()
    assert bls_schedule(calendar, day-3600, day) == {
        (day,'prod2','12082026','https://www.bls.gov/news.release/archives/prod2_12082026.htm'),
    }
    with pytest.raises(ValueError, match='EMBARGO_TIME_NOT_FOUND'):
        bls_publication(calendar, '12082026')


def test_impulse_requires_completed_reaction_and_purges_shared_release_groups():
    release = 1796747400
    timestamps = range(release-3600, release+7201, 300)
    prices = [{'bar_end_ts':stamp, 'close': 200. + i/20} for i,stamp in enumerate(timestamps)]
    releases = [{'published_at':release}, {'published_at':release+3600}]
    source = {'instrument':'NAS100', 'bars':prices}
    data = event_dataset(source, release+7200, releases)
    assert all(origin >= release+600 for origin in data['times'])
    assert all(first == str(release) for (first,), end in zip(data['groups'],data['ends'])
               if end < release+3600)
    assert all(not origin < release+3600 <= end for origin,end in zip(data['times'],data['ends']))
    assert len(set(data['groups'])) == 2
    source['bars'] = [bar for bar in prices if bar['bar_end_ts'] != release+300]
    damaged = event_dataset(source, release+7200, releases)
    assert (str(release),) not in damaged['groups']


def test_retained_releases_keep_actual_clocks_on_provider_denial_and_reject_a_conflict():
    start = datetime(2026, 10, 12, tzinfo=EASTERN).timestamp()
    cutoff = datetime(2026, 12, 11, tzinfo=EASTERN).timestamp()
    retained = retained_publications(RETAINED_RECEIPTS, start, cutoff, cutoff)
    assert len(retained) == 15
    releases, conflicts = merge_publications(retained, [])
    assert releases == retained and conflicts == []
    original = retained[0]
    live = {k:v for k,v in original.items() if k != 'retained_receipt'}
    releases, conflicts = merge_publications(retained, [live])
    assert releases[0] == live and len(releases) == 15 and conflicts == []
    releases, conflicts = merge_publications(retained, [{**live, 'published_at':live['published_at']+300}])
    assert len(releases) == 14 and conflicts == [original['source_url']]


def test_validation_and_test_never_split_a_release_for_either_fit(monkeypatch):
    from scripts import research_official_event_impulse as study
    import numpy as np

    releases = [{'published_at': 1794000000 + 86400*i, 'kind':'cpi'} for i in range(14)]
    bars = [{'bar_end_ts': row['published_at'] + 300*i, 'close': 200 + (i % 5)*0.02}
            for row in releases for i in range(-12, 52)]
    source = dict(instrument='NAS100', provider='TradingView chart', ticker='OANDA:NAS100USD',
                  source_sha256='0'*64, received_ts=bars[-1]['bar_end_ts'], bars=bars)
    observed = []
    fit = study._fit_family

    def check(*args, **kwargs):
        data = kwargs['datasets_override'][15]
        bounds = kwargs.get('boundaries_override')
        assert len(data['times']) == 210
        assert bounds and len(set(bounds)) == 4
        for stamp in bounds:
            idx = np.searchsorted(data['times'], stamp)
            assert data['groups'][idx-1] != data['groups'][idx]
        observed.append(bounds)
        return fit(*args, **kwargs)

    monkeypatch.setattr(study, '_fit_family', check)
    result = study.evaluate(source, source['received_ts'], releases)
    assert len(observed) == 2 and observed[0] == observed[1]
    assert [row['test_n'] for row in result['test_releases']] == [15, 15, 15]
