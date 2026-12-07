from types import SimpleNamespace

import pytest

from eqazyna_bitrix.missing_bin import resolve_company_bin, resolve_missing_bins
from eqazyna_bitrix.models import Application


class Session:
    def __init__(self, data):
        self.data = data
        self.calls = 0

    def get(self, *args, **kwargs):
        self.calls += 1
        return SimpleNamespace(status_code=200, json=lambda: self.data)


def egov(data):
    return SimpleNamespace(api_key='test', session=Session(data), timeout=1, polite_delay_seconds=0)


def app(number='1-NEA', name='ТОО «Пример»', bin_number=''):
    return Application('07.12.2026 10:00:00', number, bin_number, name, 'Заявка на разведку ТПИ', 'Принято', 'https://example.test')


def record(bin_number='260140012851', name='Товарищество с ограниченной ответственностью "Пример"'):
    return {'bin': bin_number, 'nameru': name}


def test_exact_corporate_match_and_cache():
    client = egov([record(), record('260140012852', 'ТОО «Пример плюс»')])
    rows = [app(), app('2-NEA'), app('3-NEA', bin_number='260140012853')]
    assert resolve_missing_bins(rows, client) == {}
    assert [row.bin for row in rows] == ['260140012851', '260140012851', '260140012853']
    assert client.session.calls == 1


@pytest.mark.parametrize('records,reason', [
    ([record(), record('260140012852')], 'egov_ambiguous_exact_name'),
    ([record(name='ТОО «Пример плюс»')], 'egov_exact_name_not_found'),
    ([record('260101012851')], 'egov_invalid_or_noncorporate_bin'),
    ({'hits': {'total': {'value': 100, 'relation': 'gte'}, 'hits': [{'_source': record()}]}}, 'egov_search_truncated'),
])
def test_unsafe_matches_remain_unresolved(records, reason):
    client = egov(records)
    row = app()
    assert resolve_missing_bins([row], client) == {'1-NEA': reason}
    assert row.bin == ''


def test_no_personal_identifier_lookup():
    client = egov([record()])
    assert resolve_company_bin(client, 'ИВАНОВ И. И.') == ('', 'applicant_not_explicit_legal_entity')
    assert client.session.calls == 0


def test_narrow_query_and_paginate_full_result_page():
    import json
    client = egov([])
    calls = []
    first = [record(f'260140{i:06d}', f'ТОО «Пример {i}»') for i in range(100)]
    # Exact result only on page 2; a full first page is not a failure.
    def get(*args, **kwargs):
        source = json.loads(kwargs['params']['source'])
        calls.append(source)
        return SimpleNamespace(status_code=200, json=lambda: first if source['from'] == 0 else [record()])
    client.session.get = get
    assert resolve_company_bin(client, 'ТОО «Пример»') == ('260140012851', 'egov_unique_exact_legal_name')
    assert [q['from'] for q in calls] == [0, 100]
    assert calls[0]['query']['bool']['must'] == [{'match': {'nameru': {'query': 'пример', 'operator': 'and'}}}]


def test_ambiguous_exact_on_later_page_not_selected():
    import json
    client = egov([])
    first = [record()] + [record(f'260140{i:06d}', f'ТОО «Пример {i}»') for i in range(99)]
    def get(*args, **kwargs):
        source = json.loads(kwargs['params']['source'])
        return SimpleNamespace(status_code=200, json=lambda: first if source['from'] == 0 else [record('260140012852')])
    client.session.get = get
    assert resolve_company_bin(client, 'ТОО «Пример»') == ('', 'egov_ambiguous_exact_name')


def test_existing_crm_requisite_avoids_name_search():
    from eqazyna_bitrix.missing_bin import build_crm_bin_index
    class CRM:
        def list_all(self, method, payload):
            if method == 'crm.company.list':
                return [{'ID': '10', 'TITLE': 'Пример'}]
            return [{'ENTITY_ID': '10', 'RQ_INN': '260140012851', 'RQ_COMPANY_FULL_NAME': 'ТОО «Пример»'}]
    client = egov([])
    row = app()
    assert resolve_missing_bins([row], client, build_crm_bin_index(CRM())) == {}
    assert row.bin == '260140012851'
    assert client.session.calls == 0


def test_repeated_page_does_not_accept_unverified_uniqueness():
    client = egov([record()] + [record(f'260140{i:06d}', f'ТОО «Пример {i}»') for i in range(99)])
    assert resolve_company_bin(client, 'ТОО «Пример»') == ('', 'egov_search_truncated')


def test_multiword_search_omits_generic_legal_form():
    import json
    client = egov([])
    def get(*args, **kwargs):
        source = json.loads(kwargs['params']['source'])
        assert source['query']['bool']['must'][0]['match']['nameru'] == {'query': 'пример ресурс', 'operator': 'and'}
        return SimpleNamespace(status_code=200, json=lambda: [record(name='ТОО «Пример Ресурс»')])
    client.session.get = get
    assert resolve_company_bin(client, 'Товарищество с ограниченной ответственностью "Пример Ресурс"')[0] == '260140012851'
