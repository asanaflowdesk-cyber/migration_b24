from html import escape
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from eqazyna_bitrix.missing_bin import resolve_company_bin, resolve_missing_bins, resolve_registry_company_bin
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


def record(bin_number='260140012851', name='Товарищество с ограниченной ответственностью "Пример"', *, registered_on=None):
    return {'bin': bin_number, 'nameru': name, 'datereg': registered_on}


def test_exact_corporate_match_and_cache():
    client = egov([record(), record('260140012852', 'ТОО «Пример плюс»')])
    rows = [app(), app('2-NEA'), app('3-NEA', bin_number='260140012853')]
    assert resolve_missing_bins(rows, client) == {}
    assert [row.bin for row in rows] == ['260140012851', '260140012851', '260140012853']
    assert all(row.bin_warning is None for row in rows)
    assert client.session.calls == 1


@pytest.mark.parametrize('records,reason', [
    ([record(), record('260140012852')], 'egov_ambiguous_exact_name'),
    ([record(registered_on='2026-11-27'), record('260140012852')], 'egov_ambiguous_exact_name'),
    ([record(registered_on='2026-11-27'), record('260140012852', registered_on='27.11.2026')],
     'egov_ambiguous_exact_name'),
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


def test_newest_registration_is_selected_across_pages_and_marked_on_each_application():
    import json

    client = egov([])
    first = [
        record(registered_on='25.11.2026 00:00:00'),
        record('260140012852', registered_on='2026-10-02T00:00:00'),
    ] + [record(f'260140{i:06d}', f'ТОО «Пример {i}»') for i in range(98)]
    second = [
        record('260140012850', registered_on='2026-11-27T00:00:00+05:00'),
        record('260140012853', 'ТОО «Пример плюс»', registered_on='02.12.2026'),
    ]
    calls = []

    def get(*args, **kwargs):
        offset = json.loads(kwargs['params']['source'])['from']
        calls.append(offset)
        return SimpleNamespace(status_code=200, json=lambda: first if offset == 0 else second)

    client.session.get = get
    rows = [app(), app('2-NEA')]

    assert resolve_missing_bins(rows, client) == {}
    assert calls == [0, 100]
    assert [row.bin for row in rows] == ['260140012850'] * 2
    assert all(row.bin_warning and 'Требуется дополнительная проверка' in row.bin_warning for row in rows)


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


def applicant_registry(results):
    calls = []

    def get(url, *, params, timeout):
        assert url.endswith('/guest/reestr/applicant/list')
        query = params['flNameRu']
        page = int(params.get('p', '1'))
        calls.append((query, page))
        pages = results.get(query, [[]])
        rows = ''.join(
            f'<tr><td></td><td>{bin_number}</td><td>{escape(name)}</td></tr>'
            for bin_number, name in pages[page - 1]
        ) or '<tr><td colspan="3">Нет записей</td></tr>'
        links = ''.join(
            f'<a href="?{escape(urlencode({"flNameRu": query, "p": number}))}">{number}</a>'
            for number in range(1, len(pages) + 1)
        )
        text = (
            f'<input name="flNameRu" value="{escape(query)}">'
            '<table><tr><th>Действия</th><th> БИН/ИИН </th><th>Наименование</th></tr>'
            f'{rows}</table>{links}'
        )
        return SimpleNamespace(text=text, raise_for_status=lambda: None)

    return SimpleNamespace(timeout=1, session=SimpleNamespace(get=get)), calls


def test_public_registry_resolves_exact_legal_name_without_calling_egov():
    registry, calls = applicant_registry({'пример': [[
        ('260140012851', 'Товарищество с ограниченной ответственностью «Пример»'),
        ('260140012852', 'ТОО «Пример плюс»'),
    ]]})
    client = egov([])
    rows = [app(), app('2-NEA')]

    assert resolve_missing_bins(rows, client, registry=registry) == {}
    assert [row.bin for row in rows] == ['260140012851'] * 2
    assert calls == [('пример', 1)]
    assert client.session.calls == 0


def test_registry_checks_additional_pages_before_accepting_a_bin():
    registry, calls = applicant_registry({'пример': [
        [('260140012851', 'ТОО «Пример»')],
        [('260140012852', 'ТОО «Пример»')],
    ]})

    assert resolve_registry_company_bin(registry, 'ТОО «Пример»') == (
        '', 'eqazyna_registry_ambiguous_exact_name',
    )
    assert calls == [('пример', 1), ('пример', 2)]


def test_registry_never_guesses_between_exact_matches():
    registry, _ = applicant_registry({'пример': [[
        ('260140012851', 'ТОО «Пример»'),
        ('260140012852', 'ТОО «Пример»'),
    ]]})
    client = egov([record()])
    row = app()

    assert resolve_missing_bins([row], client, registry=registry) == {
        row.doc_number: 'eqazyna_registry_ambiguous_exact_name',
    }
    assert row.bin == ''
    assert client.session.calls == 0


def test_registry_empty_result_falls_back_to_egov():
    registry, _ = applicant_registry({})
    client = egov([record()])
    row = app()

    assert resolve_missing_bins([row], client, registry=registry) == {}
    assert row.bin == '260140012851'
    assert client.session.calls == 1


def test_egov_rate_limit_does_not_stop_registry_or_crm_lookups():
    registry, calls = applicant_registry({'из реестра': [[
        ('260140012852', 'ТОО «Из реестра»'),
    ]]})
    client = egov([])
    egov_calls = []

    def limited(*args, **kwargs):
        egov_calls.append(True)
        return SimpleNamespace(status_code=429)

    client.session.get = limited
    rows = [app('1-NEA'), app('2-NEA', 'ТОО «Из реестра»'),
            app('3-NEA', 'ТОО «Из CRM»'), app('4-NEA', 'ТОО «Не найдено»')]
    crm_index = {'товарищество с ограниченной ответственностью|из crm': {'260140012853'}}

    unresolved = resolve_missing_bins(rows, client, crm_index, registry=registry)

    assert list(unresolved) == ['1-NEA', '4-NEA']
    assert 'egov_http_429' in unresolved['1-NEA']
    assert 'egov_unavailable_in_run' in unresolved['4-NEA']
    assert [row.bin for row in rows] == ['', '260140012852', '260140012853', '']
    assert calls == [('пример', 1), ('из реестра', 1), ('не найдено', 1)]
    assert len(egov_calls) == 1
