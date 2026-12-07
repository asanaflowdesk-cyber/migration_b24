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
