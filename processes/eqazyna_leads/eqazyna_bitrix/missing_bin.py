"""Resolve missing corporate identifiers without guessing or using personal IINs."""
from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import defaultdict
from datetime import date, datetime
from typing import Iterable
from urllib.parse import parse_qs, urlsplit

import requests

from .egov_client import EGOV_URL, EgovClient, _extract_record_bin, _parse_company_record, _records, _safe_json
from .models import Application
from .scraper import EqazynaScraper, clean_text, make_soup

_FORMS = (
    ('товарищество с ограниченной ответственностью', 'тоо', 'limited liability partnership', 'llp'),
    ('акционерное общество', 'ао', 'joint stock company', 'jsc'),
    ('частная компания', 'чк', 'private company'),
    ('limited liability company', 'llc'),
)
_PAGE_SIZE = 100
_MAX_PAGES = 10
_BIN = re.compile(r'\d{4}[45]\d{7}')
_APPLICANT_REGISTRY_PATH = '/ru/guest/reestr/applicant/list'
_APPLICANT_REGISTRY = f'https://minerals.e-qazyna.kz{_APPLICANT_REGISTRY_PATH}'
_REGISTRY_MAX_PAGES = 5
_SOURCE_FAILURE_LIMIT = 2
_EGOV_NEWEST_EXACT_MATCH = 'egov_newest_exact_legal_name'
_DISPUTED_BIN_WARNING = (
    'Спорный БИН. Требуется дополнительная проверка. '
    'Из совпадений по названию выбрана самая поздняя регистрация в eGov.'
)


def _normal(value: str) -> str:
    value = unicodedata.normalize('NFKC', value or '').casefold().replace('ё', 'е')
    value = re.sub(r'[«»“”"„]', ' ', value)
    return ' '.join(value.split())


def _name_parts(value: str) -> tuple[str, str]:
    name = _normal(value)
    for forms in _FORMS:
        for form in forms:
            if name.startswith(form + ' '):
                return forms[0], name[len(form):].strip()
            if name.endswith(' ' + form):
                return forms[0], name[:-len(form)].strip()
    # Ltd/Limited are retained in the name; only use as a corporate marker.
    if re.search(r'\s(?:ltd\.?|limited)$', name):
        return 'частная компания', name
    return '', name


def _canonical(value: str) -> str:
    form, core = _name_parts(value)
    return f'{form}|{core}'


def _corporate_bin(value: object) -> str:
    value = str(value or '').strip()
    return value if _BIN.fullmatch(value) else ''


def _registration_date(value: str | None) -> date | None:
    if not value:
        return None
    day = re.split(r'[T\s]', value.strip(), maxsplit=1)[0]
    for date_format in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y'):
        try:
            return datetime.strptime(day, date_format).date()
        except ValueError:
            continue
    return None


def build_crm_bin_index(client) -> dict[str, set[str]]:
    """Read existing company requisites once; never infer BIN from short titles alone."""
    companies = client.list_all('crm.company.list', {'select': ['ID', 'TITLE', 'ORIGIN_ID', 'ORIGINATOR_ID']})
    requisites = client.list_all('crm.requisite.list', {'filter': {'ENTITY_TYPE_ID': 4}, 'select': ['*']})
    by_id = {str(row.get('ID')): row for row in companies}
    index: dict[str, set[str]] = defaultdict(set)
    for req in requisites:
        company = by_id.get(str(req.get('ENTITY_ID')), {})
        bins = {_corporate_bin(req.get(field)) for field in ('RQ_BIN', 'RQ_INN')} - {''}
        if not bins:
            continue
        names = (req.get('RQ_COMPANY_FULL_NAME'), req.get('RQ_COMPANY_NAME'))
        # When an explicit legal name exists, a renamed display title cannot override it.
        if not any(_name_parts(str(name or ''))[0] for name in names):
            names = (*names, company.get('TITLE'))
        for name in names:
            form, core = _name_parts(str(name or ''))
            if form and core:
                index[_canonical(str(name))].update(bins)
    # Only the parser's own origin is a trusted company BIN marker.
    for company in companies:
        if str(company.get('ORIGINATOR_ID') or '') != 'EQAZYNA':
            continue
        name = str(company.get('TITLE') or '')
        bin_number = _corporate_bin(company.get('ORIGIN_ID'))
        if _name_parts(name)[0] and bin_number:
            index[_canonical(name)].add(bin_number)
    return dict(index)


def resolve_registry_company_bin(scraper: EqazynaScraper, name: str) -> tuple[str, str]:
    form, core = _name_parts(name)
    if not form or not core:
        return '', 'applicant_not_explicit_legal_entity'

    assert scraper.session is not None
    wanted_name = _canonical(name)
    params = {'oq': '', 'flApplicantXin': '', 'flNameRu': core}
    timeout = (min(5, scraper.timeout), min(15, scraper.timeout))
    exact: set[str] = set()
    seen_pages: set[tuple[tuple[str, str], ...]] = set()
    last_page = 1

    for page in range(1, _REGISTRY_MAX_PAGES + 1):
        query = params if page == 1 else {**params, 'p': str(page)}
        try:
            response = scraper.session.get(_APPLICANT_REGISTRY, params=query, timeout=timeout)
            response.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else 'unknown'
            return '', f'eqazyna_registry_http_{status}'
        except requests.RequestException as exc:
            return '', f'eqazyna_registry_request_{type(exc).__name__}'

        soup = make_soup(response.text)
        name_filter = soup.select_one('input[name="flNameRu"]')
        if name_filter is None or name_filter.get('value') != core:
            return '', 'eqazyna_registry_unexpected_page'

        for table in soup.find_all('table'):
            headers = [clean_text(th.get_text(' ')) for th in table.find_all('th')]
            if {'БИН/ИИН', 'Наименование'}.issubset(headers):
                break
        else:
            return '', 'eqazyna_registry_unexpected_page'
        bin_column = headers.index('БИН/ИИН')
        name_column = headers.index('Наименование')
        last_required_column = max(bin_column, name_column)
        company_rows: list[tuple[str, str]] = []
        for row in table.find_all('tr'):
            cells = row.find_all('td', recursive=False)
            if len(cells) > last_required_column:
                company_rows.append((
                    clean_text(cells[bin_column].get_text(' ')),
                    clean_text(cells[name_column].get_text(' ')),
                ))

        fingerprint = tuple(company_rows)
        if fingerprint in seen_pages or (page > 1 and not company_rows):
            return '', 'eqazyna_registry_search_truncated'
        seen_pages.add(fingerprint)
        for bin_number, candidate_name in company_rows:
            if _canonical(candidate_name) != wanted_name:
                continue
            if not _corporate_bin(bin_number):
                return '', 'eqazyna_registry_invalid_corporate_bin'
            exact.add(bin_number)
            if len(exact) > 1:
                return '', 'eqazyna_registry_ambiguous_exact_name'

        for link in soup.select('a[href]'):
            target = urlsplit(link['href'])
            if target.path not in ('', _APPLICANT_REGISTRY_PATH):
                continue
            link_query = parse_qs(target.query)
            if link_query.get('flNameRu') != [core]:
                continue
            page_value = link_query.get('p', [''])[0]
            if page_value.isascii() and page_value.isdecimal():
                last_page = max(last_page, int(page_value))
        if last_page > _REGISTRY_MAX_PAGES:
            return '', 'eqazyna_registry_search_truncated'
        if page == last_page:
            break

    if not exact:
        return '', 'eqazyna_registry_exact_name_not_found'
    return next(iter(exact)), 'eqazyna_registry_unique_exact_legal_name'


def resolve_company_bin(egov: EgovClient, name: str) -> tuple[str, str]:
    form, core = _name_parts(name)
    if not form or not core:
        return '', 'applicant_not_explicit_legal_entity'
    if not egov.api_key:
        return '', 'EGOV_API_KEY is empty'
    # Remove generic legal-form words from search; require ALL remaining tokens.
    # Full legal name is still checked locally, including the legal form.
    query = {'bool': {'must': [{'match': {'nameru': {'query': core, 'operator': 'and'}}}]}}
    wanted_name = f'{form}|{core}'
    exact: dict[str, date | None] = {}
    seen_pages: set[str] = set()
    timeout = (min(5, egov.timeout), min(12, egov.timeout))
    for page in range(_MAX_PAGES):
        source = {'size': _PAGE_SIZE, 'from': page * _PAGE_SIZE, 'query': query}
        for attempt in range(2):
            try:
                response = egov.session.get(
                    EGOV_URL,
                    params={'apiKey': egov.api_key, 'source': json.dumps(source, ensure_ascii=False)},
                    timeout=timeout,
                )
                if response.status_code >= 500 and attempt == 0:
                    time.sleep(1)
                    continue
                if response.status_code >= 400:
                    return '', f'egov_http_{response.status_code}'
                data = _safe_json(response)
                break
            except requests.RequestException as exc:
                if attempt == 1:
                    return '', f'egov_request_{type(exc).__name__}'
                time.sleep(1)
            finally:
                time.sleep(egov.polite_delay_seconds)
        if not isinstance(data, (list, dict)) or (isinstance(data, dict) and ('raw_text' in data or 'error' in data)):
            return '', 'egov_invalid_response'
        records = _records(data)
        # Count original hits (deduplication in _records may reduce the count).
        hits = data.get('hits') if isinstance(data, dict) else None
        raw_count = len(hits.get('hits', [])) if isinstance(hits, dict) else len(records)
        if isinstance(data, list):
            raw_count = len(data)
        total = hits.get('total') if isinstance(hits, dict) else None
        if isinstance(total, dict):
            total = total.get('value') if total.get('relation') != 'gte' else None
        fingerprint = json.dumps(records, sort_keys=True, ensure_ascii=False, default=str)
        if records and fingerprint in seen_pages:
            return '', 'egov_search_truncated'
        seen_pages.add(fingerprint)
        for record in records:
            candidate = _parse_company_record('', record)
            if _canonical(candidate.name or '') != wanted_name:
                continue
            bin_number = _corporate_bin(_extract_record_bin(record))
            if not bin_number:
                return '', 'egov_invalid_or_noncorporate_bin'
            registered_on = _registration_date(candidate.registration_date)
            previous = exact.setdefault(bin_number, registered_on)
            if registered_on and (previous is None or registered_on > previous):
                exact[bin_number] = registered_on
        if isinstance(total, int):
            if page * _PAGE_SIZE + raw_count >= total:
                break
            if raw_count < _PAGE_SIZE:
                return '', 'egov_search_truncated'
        elif raw_count < _PAGE_SIZE:
            if isinstance(hits, dict) and isinstance(hits.get('total'), dict) and hits['total'].get('relation') == 'gte':
                return '', 'egov_search_truncated'
            break
    else:
        return '', 'egov_search_truncated'
    if not exact:
        return '', 'egov_exact_name_not_found'
    if len(exact) == 1:
        return next(iter(exact)), 'egov_unique_exact_legal_name'

    known_dates = {
        bin_number: registered_on
        for bin_number, registered_on in exact.items()
        if registered_on is not None
    }
    if len(known_dates) != len(exact):
        return '', 'egov_ambiguous_exact_name'
    latest_date = max(known_dates.values())
    latest_bins = [
        bin_number
        for bin_number, registered_on in known_dates.items()
        if registered_on == latest_date
    ]
    if len(latest_bins) != 1:
        return '', 'egov_ambiguous_exact_name'
    return latest_bins[0], _EGOV_NEWEST_EXACT_MATCH


def resolve_missing_bins(
    applications: Iterable[Application],
    egov: EgovClient,
    crm_index: dict[str, set[str]] | None = None,
    *,
    registry: EqazynaScraper | None = None,
) -> dict[str, str]:
    cache: dict[str, tuple[str, str]] = {}
    unresolved: dict[str, str] = {}
    registry_failures = 0
    egov_failures = 0
    stopped_egov_reason = ''
    for app in applications:
        if app.bin:
            continue
        form, core = _name_parts(app.applicant_name)
        key = f'{form}|{core}'
        if key not in cache:
            crm_bins = (crm_index or {}).get(key, set())
            if not form or not core:
                cache[key] = '', 'applicant_not_explicit_legal_entity'
            elif len(crm_bins) == 1:
                cache[key] = next(iter(crm_bins)), 'crm_unique_exact_legal_name'
            else:
                bin_number = ''
                registry_reason = ''
                if registry and registry_failures < _SOURCE_FAILURE_LIMIT:
                    bin_number, registry_reason = resolve_registry_company_bin(registry, app.applicant_name)
                    registry_failed = registry_reason.startswith((
                        'eqazyna_registry_request_', 'eqazyna_registry_http_',
                    )) or registry_reason == 'eqazyna_registry_unexpected_page'
                    if registry_failed:
                        registry_failures += 1
                    else:
                        registry_failures = 0
                elif registry:
                    registry_reason = 'eqazyna_registry_unavailable_in_run'

                reason = registry_reason
                if not bin_number and registry_reason != 'eqazyna_registry_ambiguous_exact_name':
                    if stopped_egov_reason:
                        reason = f'egov_unavailable_in_run ({stopped_egov_reason})'
                    else:
                        bin_number, reason = resolve_company_bin(egov, app.applicant_name)
                        if reason.startswith(('egov_request_', 'egov_http_5')) or reason == 'egov_invalid_response':
                            egov_failures += 1
                        else:
                            egov_failures = 0
                        egov_access_error = reason in {'egov_http_401', 'egov_http_403', 'egov_http_429'}
                        if egov_access_error or egov_failures >= _SOURCE_FAILURE_LIMIT:
                            stopped_egov_reason = reason
                    if not bin_number and registry_reason:
                        reason = f'{reason}; {registry_reason}'

                if crm_bins and bin_number and bin_number not in crm_bins:
                    bin_number, reason = '', f'crm_external_bin_conflict ({reason})'
                cache[key] = bin_number, reason
        bin_number, reason = cache[key]
        if bin_number:
            app.bin = bin_number
            if reason == _EGOV_NEWEST_EXACT_MATCH:
                app.bin_warning = _DISPUTED_BIN_WARNING
            print(f'    BIN resolved: {app.doc_number}; {reason}')
        else:
            unresolved[app.doc_number] = reason
            print(f'    WARN: BIN unresolved: {app.doc_number}; {reason}')
    return unresolved
