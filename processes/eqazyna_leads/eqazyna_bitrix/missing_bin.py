"""Conservative corporate BIN recovery when the public registry omits identifiers."""
from __future__ import annotations

import json
import re
import time
import unicodedata
from typing import Iterable

import requests

from .egov_client import EGOV_URL, EgovClient, _extract_record_bin, _parse_company_record, _records, _safe_json
from .models import Application

# Only explicit legal-entity names. Never attempt to infer a person's IIN.
_LEGAL_FORM = re.compile(r'^(?:товарищество с ограниченной ответственностью|тоо|акционерное общество|ао|частная компания|limited liability partnership|limited liability company|private company)\s+|\s+(?:llp|llc|ltd\.?|limited)$', re.I)
_LIMIT = 100


def _canonical(value: str) -> str:
    value = unicodedata.normalize('NFKC', value).casefold().replace('ё', 'е')
    value = re.sub(r'[«»“”"„]', '', value)
    for short, full in [('тоо', 'товарищество с ограниченной ответственностью'), ('ао', 'акционерное общество')]:
        value = re.sub(r'^' + short + r'\s+', full + ' ', value)
    return ' '.join(value.split())


def resolve_company_bin(egov: EgovClient, name: str) -> tuple[str, str]:
    if not _LEGAL_FORM.search(name.strip()):
        return '', 'applicant_not_explicit_legal_entity'
    if not egov.api_key:
        return '', 'EGOV_API_KEY is empty'
    source = {'size': _LIMIT, 'query': {'bool': {'must': [{'match': {'nameru': name}}]}}}
    try:
        response = egov.session.get(EGOV_URL, params={'apiKey': egov.api_key, 'source': json.dumps(source, ensure_ascii=False)}, timeout=egov.timeout)
        if response.status_code >= 400:
            return '', f'egov_http_{response.status_code}'
        data = _safe_json(response)
        records = _records(data)
        if len(records) >= _LIMIT:
            return '', 'egov_search_limit_reached'
        if isinstance(data, dict) and isinstance(data.get('hits'), dict):
            total = data['hits'].get('total')
            if isinstance(total, dict):
                if total.get('relation') == 'gte':
                    return '', 'egov_search_truncated'
                total = total.get('value')
            if isinstance(total, int) and total > len(records):
                return '', 'egov_search_truncated'
        exact = []
        for record in records:
            candidate = _parse_company_record('', record)
            if _canonical(candidate.name or '') == _canonical(name):
                exact.append(_extract_record_bin(record) or '')
        if not exact:
            return '', 'egov_exact_name_not_found'
        # Corporate BIN has a legal-entity indicator in position 5.
        if any(not re.fullmatch(r'\d{4}[45]\d{7}', item) for item in exact):
            return '', 'egov_invalid_or_noncorporate_bin'
        if len(set(exact)) != 1:
            return '', 'egov_ambiguous_exact_name'
        return exact[0], 'egov_unique_exact_legal_name'
    except requests.RequestException:
        return '', 'egov_request_failed'
    except (ValueError, TypeError, AttributeError):
        return '', 'egov_invalid_response'
    finally:
        time.sleep(egov.polite_delay_seconds)


def resolve_missing_bins(applications: Iterable[Application], egov: EgovClient) -> dict[str, str]:
    """Mutate only verified corporate matches; leave unresolved rows for reporting."""
    cache: dict[str, tuple[str, str]] = {}
    unresolved: dict[str, str] = {}
    for app in applications:
        if app.bin:
            continue
        key = _canonical(app.applicant_name)
        if key not in cache:
            cache[key] = resolve_company_bin(egov, app.applicant_name)
        bin_number, reason = cache[key]
        if bin_number:
            app.bin = bin_number
            print(f'    BIN resolved: {app.doc_number}; {reason}')
        else:
            unresolved[app.doc_number] = reason
            print(f'    WARN: BIN unresolved: {app.doc_number}; {reason}')
    return unresolved
