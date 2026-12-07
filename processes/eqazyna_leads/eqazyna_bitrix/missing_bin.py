"""Resolve missing corporate identifiers without guessing or using personal IINs."""
from __future__ import annotations

import json
import re
import time
import unicodedata
from collections import defaultdict
from typing import Iterable

import requests

from .egov_client import EGOV_URL, EgovClient, _extract_record_bin, _parse_company_record, _records, _safe_json
from .models import Application

_FORMS = (
    ('товарищество с ограниченной ответственностью', 'тоо', 'limited liability partnership', 'llp'),
    ('акционерное общество', 'ао', 'joint stock company', 'jsc'),
    ('частная компания', 'private company'),
    ('limited liability company', 'llc'),
)
_PAGE_SIZE = 100
_MAX_PAGES = 10
_BIN = re.compile(r'\d{4}[45]\d{7}')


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


def resolve_company_bin(egov: EgovClient, name: str) -> tuple[str, str]:
    form, core = _name_parts(name)
    if not form or not core:
        return '', 'applicant_not_explicit_legal_entity'
    if not egov.api_key:
        return '', 'EGOV_API_KEY is empty'
    # Remove generic legal-form words from search; require ALL remaining tokens.
    # Full legal name is still checked locally, including the legal form.
    query = {'bool': {'must': [{'match': {'nameru': {'query': core, 'operator': 'and'}}}]}}
    exact: set[str] = set()
    seen_pages: set[str] = set()
    for page in range(_MAX_PAGES):
        source = {'size': _PAGE_SIZE, 'from': page * _PAGE_SIZE, 'query': query}
        for attempt in range(3):
            try:
                response = egov.session.get(EGOV_URL, params={'apiKey': egov.api_key, 'source': json.dumps(source, ensure_ascii=False)}, timeout=egov.timeout)
                if response.status_code == 429 or response.status_code >= 500:
                    if attempt < 2:
                        time.sleep(1.0 * (attempt + 1))
                        continue
                if response.status_code >= 400:
                    return '', f'egov_http_{response.status_code}'
                data = _safe_json(response)
                break
            except requests.RequestException:
                if attempt == 2:
                    return '', 'egov_request_failed'
                time.sleep(1.0 * (attempt + 1))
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
            if _canonical(candidate.name or '') == _canonical(name):
                bin_number = _corporate_bin(_extract_record_bin(record))
                if not bin_number:
                    return '', 'egov_invalid_or_noncorporate_bin'
                exact.add(bin_number)
                if len(exact) > 1:
                    return '', 'egov_ambiguous_exact_name'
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
    return next(iter(exact)), 'egov_unique_exact_legal_name'


def resolve_missing_bins(applications: Iterable[Application], egov: EgovClient, crm_index: dict[str, set[str]] | None = None) -> dict[str, str]:
    cache: dict[str, tuple[str, str]] = {}
    unresolved: dict[str, str] = {}
    for app in applications:
        if app.bin:
            continue
        key = _canonical(app.applicant_name)
        if key not in cache:
            crm_bins = (crm_index or {}).get(key, set())
            if len(crm_bins) == 1 and _name_parts(app.applicant_name)[0]:
                cache[key] = next(iter(crm_bins)), 'crm_unique_exact_legal_name'
            else:
                cache[key] = resolve_company_bin(egov, app.applicant_name)
                # A conflicting CRM identity cannot be silently overridden.
                if crm_bins and cache[key][0] and cache[key][0] not in crm_bins:
                    cache[key] = '', 'crm_egov_bin_conflict'
        bin_number, reason = cache[key]
        if bin_number:
            app.bin = bin_number
            print(f'    BIN resolved: {app.doc_number}; {reason}')
        else:
            unresolved[app.doc_number] = reason
            print(f'    WARN: BIN unresolved: {app.doc_number}; {reason}')
    return unresolved
