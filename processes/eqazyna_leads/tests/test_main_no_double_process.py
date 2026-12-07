from types import SimpleNamespace
import json
import pytest

from eqazyna_bitrix.models import Application, CompanyEnrichment, ProcessResult
import eqazyna_bitrix.main as main_module
import eqazyna_bitrix.missing_bin as missing_bin_module


class FakeSettings:
    request_timeout = 1
    eqazyna_request_timeout = 1
    bitrix_request_timeout = 1
    egov_request_timeout = 1
    polite_delay_seconds = 0
    bitrix_polite_delay_seconds = 0
    egov_polite_delay_seconds = 0
    egov_api_key = "test-key"
    bitrix_webhook_url = "https://bitrix.example.invalid/webhook/"
    bitrix_tls_verify = True

    @classmethod
    def from_env(cls):
        return cls()


class FakeScraper:
    failed_pages = []
    page_logs = []

    def __init__(self, *args, **kwargs):
        pass

    def scrape(self, *args, **kwargs):
        return [
            Application(
                created_at_raw="01.06.2026 10:00:00",
                doc_number="1-NEA",
                bin="123456789012",
                applicant_name="Test LLP",
                doc_type="Заявка на разведку ТПИ",
                status="Принято",
                source_url="https://example.test",
            )
        ]


class FakeEgov:
    def __init__(self, *args, **kwargs):
        pass

    def get_company(self, bin_number, name):
        return CompanyEnrichment(bin=bin_number, name=name)


class FakeClient:
    def __init__(self, *args, **kwargs):
        pass


class FakeDistributionSource:
    def __init__(self, *args, **kwargs):
        pass

    def load(self):
        raise AssertionError("Workflow 30 must not load Google Sheets distribution")


class FakeLeadPipeline:
    instances = []

    def __init__(self, client, config):
        self.client = client
        self.config = config
        self.calls = 0
        self.validated = False
        FakeLeadPipeline.instances.append(self)

    def validate(self):
        self.validated = True

    def process(self, app, enrichment):
        self.calls += 1
        return ProcessResult(app, enrichment, action="dry_run_create_lead", lead_id="DRY_RUN")


@pytest.mark.parametrize("missing_bin_run", [False, True])
def test_main_processes_each_application_once(monkeypatch, tmp_path, missing_bin_run):
    FakeLeadPipeline.instances.clear()
    monkeypatch.setattr(main_module, "Settings", FakeSettings)
    monkeypatch.setattr(main_module, "EqazynaScraper", FakeScraper)
    monkeypatch.setattr(main_module, "EgovClient", FakeEgov)
    monkeypatch.setattr(main_module, "BitrixClient", FakeClient)
    monkeypatch.setattr(main_module, "GoogleSheetDistributionSource", FakeDistributionSource)
    monkeypatch.setattr(main_module, "LeadPipeline", FakeLeadPipeline)
    monkeypatch.setattr(main_module, "write_xlsx", lambda results, path: path)
    monkeypatch.setattr(
        main_module,
        "parse_args",
        lambda: SimpleNamespace(
            pages=1,
            page_start=1,
            page_list=None,
            doc_type="Заявка на разведку ТПИ",
            statuses="Принято",
            min_created_date=None,
            out=str(tmp_path / "log.xlsx"),
            json_out=str(tmp_path / "log.json"),
            no_egov=False,
            push_bitrix=True,
            dry_run=True,
            lead_status_id="NEW",
            assigned_by_id="36",
            overwrite_assigned_by_on_update=False,
            lead_generation_field="UF_CRM_1785917145255",
            lead_generation_value="ГПО Недропользователя",
            originator_id="EQAZYNA_LEAD",
            company_originator_id="EQAZYNA",
            requisite_preset_id="1",
            source_id="OTHER",
            source_description="e-Qazyna Minerals — ГПО недропользователи",
            skip_field_validation=False,
            strict_page_errors=False,
            max_consecutive_page_errors=5,
            distribution_sheet_id="sheet-id",
            distribution_users_sheet="user_list",
            distribution_fixes_sheet="Company_fix",
            distribution_timeout=30,
            astana_department_id=46,
        ),
    )

    if missing_bin_run:
        # Reproduce a complete 225-row run without live API credentials.
        class MixedScraper(FakeScraper):
            def scrape(self, *args, **kwargs):
                special_names = {224: "ТОО «Спорный пример»", 225: "Заявитель без БИН"}
                return [Application("07.12.2026 10:00:00", f"{n}-NEA", "",
                                    special_names.get(n, "ТОО «Пример»"),
                                    "Заявка на разведку ТПИ", "Принято", "https://example.test")
                        for n in range(1, 226)]
        class IndexedClient(FakeClient):
            def list_all(self, method, payload):
                if method == 'crm.company.list':
                    return [{'ID': '1', 'TITLE': 'Пример'}]
                return [{'ENTITY_ID': '1', 'RQ_INN': '260140012851', 'RQ_COMPANY_FULL_NAME': 'ТОО «Пример»'}]
        class DuplicatePipeline(FakeLeadPipeline):
            def precheck_existing_application(self, app, enrichment):
                if int(app.doc_number.split('-')[0]) <= 200:
                    return ProcessResult(app, enrichment, action='skipped_existing_application', lead_id='EXISTING')
                return None
        class DatedEgov(FakeEgov):
            api_key = "test-key"
            timeout = 1
            polite_delay_seconds = 0

            def __init__(self, *args, **kwargs):
                records = [
                    {"bin": "241140012851", "nameru": "ТОО «Спорный пример»", "datereg": "27.11.2024"},
                    {"bin": "261140012850", "nameru": "ТОО «Спорный пример»", "datereg": "27.11.2026"},
                ]
                self.session = SimpleNamespace(
                    get=lambda *args, **kwargs: SimpleNamespace(status_code=200, json=lambda: records),
                )

        monkeypatch.setattr(
            missing_bin_module, "resolve_registry_company_bin",
            lambda *args: ("", "eqazyna_registry_exact_name_not_found"),
        )
        monkeypatch.setattr(main_module, 'EqazynaScraper', MixedScraper)
        monkeypatch.setattr(main_module, 'BitrixClient', IndexedClient)
        monkeypatch.setattr(main_module, 'LeadPipeline', DuplicatePipeline)
        monkeypatch.setattr(main_module, 'EgovClient', DatedEgov)
    assert main_module.main() == 0
    assert len(FakeLeadPipeline.instances) == 1
    assert FakeLeadPipeline.instances[0].validated is True
    assert FakeLeadPipeline.instances[0].calls == (24 if missing_bin_run else 1)
    if missing_bin_run:
        rows = json.loads((tmp_path / 'log.json').read_text())
        assert len(rows) == 225
        assert sum(row['action'] == 'skipped_existing_application' for row in rows) == 200
        assert sum(row['action'] == 'dry_run_create_lead' for row in rows) == 24
        disputed = rows[-2]
        assert disputed['bin'] == '261140012850'
        assert 'Спорный БИН. Требуется дополнительная проверка.' in disputed['warning']
        assert disputed['warning'] in (tmp_path / 'log_journal.txt').read_text(encoding='utf-8')
        assert rows[-1]['action'] == 'skipped_no_corporate_bin'
        assert not any(row['error'] for row in rows)
    assert FakeLeadPipeline.instances[0].config.bitrix_robot_assignment is True
    assert FakeLeadPipeline.instances[0].config.distribution is None
