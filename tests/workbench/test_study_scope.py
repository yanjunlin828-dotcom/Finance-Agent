"""Versioned workbench scope, local series and dated releases via the public task and report APIs."""
from pathlib import Path

import pytest

from workbench.research import ResearchDesk
from workbench.report import publication_view

ROOT = Path(__file__).resolve().parents[2]


def test_local_gold_uses_only_the_selected_time_and_currency_and_reopens(tmp_path):
    sample = ResearchDesk(ROOT).options()['seriesSamples']['gold']
    body = dict(sample, submissionId='a'*32)
    desk = ResearchDesk(tmp_path)
    task = desk.create(body)
    assert task['state']['status'] == 'PUBLISHED' and task['maximumSourceRequests'] == 0
    assert not task['acceptsResponse'] and task['study']['budget']['maximumCalls'] == 0
    assert task['study']['version'] == 2 and task['study']['subjects'] == ['XAU']
    assert task['study']['currency'] == 'CNY' and task['study']['time']['at'] == '2025-01-02T16:00:00+08:00'
    assert task == desk.create(body) == ResearchDesk(tmp_path).snapshot(task['id'])
    view = publication_view(tmp_path, task['id'])
    assert '黄金' in view['title'] and '财年' not in view['markdown']
    assert not {'companies', 'years'} & (set(view['scope']) | set(task))
    # Synthetic price 3110.34768 USD/troy ounce, 7.2 CNY/USD.
    assert '720.00 元/克' in view['markdown'] and '固定样例' in view['markdown']
    assert [c['series']['value'] for c in view['citations'] if 'series' in c] == ['3110.34768', '7.2']
    calc, = view['calculations']
    assert calc['display'] == '720.00 元/克' and view['citations'][calc['citation']-1]['inputs'] == [1, 2]
    with pytest.raises(ValueError, match='UNSUPPORTED_SERIES_SOURCE'):
        desk.create(dict(body, submissionId='2'*32, sourceMode='public'))


def test_macro_uses_the_latest_release_known_by_the_task_cutoff(tmp_path):
    sample = ResearchDesk(ROOT).options()['seriesSamples']['macro']
    desk = ResearchDesk(tmp_path)
    for sid, cutoff, release, expected in [('b', '2025-02-15', '2025-02-10', '0.30'),
                                            ('c', '2025-03-10', '2025-03-10', '0.50')]:
        task = desk.create(dict(sample, asOf=cutoff, submissionId=sid*32))
        report = publication_view(tmp_path, task['id'])
        assert report['scope']['time'] == {'start': '2024-12', 'end': '2025-01'}
        assert report['scope']['asOf'] == cutoff and report['scope']['subjects'] == ['SAMPLE_CPI_YOY']
        assert '财年' not in str(report) and '公司' not in str(report)
        assert report['calculations'][0]['display'] == expected + ' 个百分点'
        data = [c['series'] for c in report['citations'] if c['kind'] == 'SERIES']
        assert [(d['period'], d['published']) for d in data] == [('2024-12', '2025-01-10'), ('2025-01', release)]
        if sid == 'b':
            assert '2025-03-10' not in str(report)
    with pytest.raises(ValueError, match='SERIES_NOT_AVAILABLE_AT_CUTOFF'):
        desk.create(dict(sample, asOf='2025-02-09', submissionId='d'*32))


def test_company_grant_binds_the_versioned_scope_and_rejects_changed_objects():
    from workbench.candidate_subscription import CandidateSubscription
    sub = CandidateSubscription(fixture_catalog={'models': []}, fixture_sender=lambda *_: pytest.fail('no send'))
    terms = sub.offer()['terms']
    assert terms['scopeVersion'] == 2
    scope = dict(question='公司营收表现如何？', companies=['688082.SH'], years=[2023, 2024],
                 asOf='2025-04-30', sourceMode='local')
    grant = dict(terms, scope=scope, submissionId='a'*32, confirmed=True)
    record = dict(scope, mode='candidate-subscription', submissionId='a'*32, grant=grant)
    sub.validate(record)
    for change in (dict(seriesId='macro'), dict(companies=['002371.SZ']), dict(sourceMode='public'),
                   dict(study={'version': 2, 'subjects': ['XAU']}), dict(mode='series')):
        with pytest.raises(ValueError, match='AUTHORIZATION_REQUIRED'):
            sub.validate(dict(record, **change))
