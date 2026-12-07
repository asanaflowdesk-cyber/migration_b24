from __future__ import annotations

import random
import re
from datetime import datetime
from dataclasses import dataclass
from typing import Any

from common.naming import short_organization_name

from .bitrix_client import BitrixClient, BitrixError
from .distribution import (
    AssignmentUser,
    DistributionError,
    DistributionSnapshot,
    branch_key,
    is_branch_head,
    normalise_bin,
)
from .formatter import (
    build_company_summary,
    build_lead_comment,
    build_lead_title,
    build_timeline_comment,
)
from .models import Application, CompanyEnrichment, ProcessResult


DEFAULT_LEAD_GENERATION_FIELD = "UF_CRM_1785917145255"
DEFAULT_LEAD_GENERATION_VALUE = "ГПО Недропользователя"
DEFAULT_ORIGINATOR_ID = "EQAZYNA_LEAD"
DEFAULT_COMPANY_ORIGINATOR_ID = "EQAZYNA"
DEFAULT_REQUISITE_PRESET_ID = "1"
DEFAULT_FAILURE_REASON_FIELD = "UF_CRM_1785508658316"
DEFAULT_EXISTING_CLIENT_FAILURE_REASON = "Уже работает с Евразией"
DEFAULT_NEW_LEAD_STATUS_ID = "NEW"
DEFAULT_EXISTING_CLIENT_FAILURE_STATUS_ID = "JUNK"
DEFAULT_MANAGER_IDS: tuple[int, ...] = ()
TECHNICAL_ASSIGNMENT_USER_ID = 4


@dataclass(slots=True)
class LeadPipelineConfig:
    """Create and maintain a complete e-Qazyna CRM bundle.

    One e-Qazyna application number is represented by one lead. One BIN is
    represented by one company, one company requisite and, when a valid
    director name is available, one linked director contact. The responsible
    assignment is taken from the live Google Sheets rules: an explicit BIN
    binding wins and an active director owner is retained. For Astana only,
    each regular manager receives at most one new founder per run and overflow
    goes to the Astana branch head. Outside Astana the current user list is
    balanced without requiring a ROP. Every genuinely new application starts
    in NEW. The only exception is a latest related failed lead with the reason
    «Уже работает с Евразией»: the new lead is created in JUNK with that reason.
    No other historical stage or failure reason is inherited.
    """

    # Kept for backwards compatibility with older callers. New applications
    # are forced to NEW by business rule; this value no longer overrides it.
    lead_status_id: str = DEFAULT_NEW_LEAD_STATUS_ID
    assigned_by_id: str | None = None
    overwrite_assigned_by_on_update: bool = False
    lead_generation_field: str = DEFAULT_LEAD_GENERATION_FIELD
    lead_generation_value: str = DEFAULT_LEAD_GENERATION_VALUE
    originator_id: str = DEFAULT_ORIGINATOR_ID
    company_originator_id: str = DEFAULT_COMPANY_ORIGINATOR_ID
    requisite_preset_id: str | None = DEFAULT_REQUISITE_PRESET_ID
    source_id: str = "OTHER"
    source_description: str = "e-Qazyna Minerals. ГПО недропользователи"
    dry_run: bool = False
    validate_custom_field: bool = True
    manager_ids: tuple[int, ...] = DEFAULT_MANAGER_IDS
    failure_reason_field: str = DEFAULT_FAILURE_REASON_FIELD
    existing_client_failure_reason: str = DEFAULT_EXISTING_CLIENT_FAILURE_REASON
    random_seed: int | None = None
    distribution: DistributionSnapshot | None = None
    # Workflow 30: inherit the actual contact owner, otherwise delegate to Bitrix robots.
    bitrix_robot_assignment: bool = False
    astana_department_id: int = 46
    # Active Astana sales users live in the two child departments. The parent
    # DepartmentID=46 remains the region marker, but its head is not a sales ROP.
    astana_sales_department_ids: tuple[int, ...] = (65, 66)


@dataclass(slots=True)
class EntityOutcome:
    entity_id: str | None
    action: str
    record: dict[str, Any] | None = None
    warning: str | None = None
    address_action: str | None = None


class LeadPipeline:
    def __init__(self, client: BitrixClient, config: LeadPipelineConfig) -> None:
        self.client = client
        self.config = config
        self._lead_generation_encoded_value: str = config.lead_generation_value
        configured_preset = str(config.requisite_preset_id or "").strip()
        self._requisite_preset_id: int | None = (
            int(configured_preset) if configured_preset.isdigit() else None
        )
        self._requisite_bin_field = "RQ_BIN"
        self.validation_warnings: list[str] = []
        self._seen_application_numbers: set[str] = set()
        self._available_requisite_fields: set[str] = {
            "RQ_BIN",
            "RQ_COMPANY_NAME",
            "RQ_COMPANY_FULL_NAME",
            "RQ_DIRECTOR",
            "RQ_OKED",
        }
        self._manager_ids = tuple(
            dict.fromkeys(
                int(value)
                for value in config.manager_ids
                if str(value).strip().isdigit() and int(value) > 0
            )
        )
        self._manager_loads: dict[int, int] = {}
        self._distribution = config.distribution
        self._astana_sales_department_ids = {
            int(value)
            for value in config.astana_sales_department_ids
            if str(value).strip().isdigit() and int(value) > 0
        }
        self._astana_department_ids = {
            int(config.astana_department_id),
            *self._astana_sales_department_ids,
        }
        self._assignment_users: dict[int, AssignmentUser] = {
            user.user_id: user for user in (config.distribution.users if config.distribution else ())
        }
        self._users_by_department: dict[int, list[int]] = {}
        for user in self._assignment_users.values():
            self._users_by_department.setdefault(user.department_id, []).append(user.user_id)
        self._department_heads: dict[int, int] = {}
        self._user_cache: dict[int, dict[str, Any] | None] = {}
        self._founder_assignments: dict[str, int] = {}
        self._new_founders_by_manager: dict[int, set[str]] = {}
        # Entities created earlier in the same run must be reused even in dry_run.
        # This keeps the preview identical to apply and prevents one director
        # from receiving different managers across several applications.
        self._run_companies_by_bin: dict[str, dict[str, Any]] = {}
        self._run_contacts_by_key: dict[str, dict[str, Any]] = {}
        self._run_requisites_by_bin: dict[str, dict[str, Any]] = {}
        self._failed_status_ids: set[str] = {DEFAULT_EXISTING_CLIENT_FAILURE_STATUS_ID}
        self._terminal_status_ids: set[str] = {DEFAULT_EXISTING_CLIENT_FAILURE_STATUS_ID, "CONVERTED"}
        self._lead_fields_meta: dict[str, Any] | None = None
        self._failure_reason_field_type: str | None = None
        self._existing_client_failure_reason_encoded_value: str | None = None
        self._existing_client_failure_reason_values: set[str] = {
            self._normalise_label(config.existing_client_failure_reason)
        }
        self._random = (
            random.Random(config.random_seed)
            if config.random_seed is not None
            else random.SystemRandom()
        )

    # ---------- preflight ----------

    def validate(self) -> None:
        """Validate only what is required to start the parser.

        The original working parser validated the lead field and did not block
        processing on the requisite preset catalogue. On this box
        ``crm.requisite.preset.list`` returns an empty list although company
        requisites already exist and use PRESET_ID=1. Therefore the preset is
        resolved from existing company requisites, with a safe fallback, and a
        missing catalogue never stops lead creation.
        """
        if self.config.validate_custom_field:
            self._validate_lead_generation_field()
        self._load_existing_client_failure_reason_values()

        try:
            requisite_fields = self.client.get_requisite_fields()
        except Exception as exc:  # noqa: BLE001 - non-blocking metadata lookup
            requisite_fields = {}
            self.validation_warnings.append(
                f"Не удалось прочитать поля реквизитов; будет использован стандартный RQ_BIN: {exc}"
            )

        if requisite_fields:
            self._available_requisite_fields = set(requisite_fields)
            if "RQ_BIN" in requisite_fields:
                self._requisite_bin_field = "RQ_BIN"
            elif "RQ_INN" in requisite_fields:
                self._requisite_bin_field = "RQ_INN"
            else:
                self.validation_warnings.append(
                    "В метаданных реквизитов не найден RQ_BIN/RQ_INN; используется RQ_BIN."
                )

        configured = self._configured_requisite_preset_id()
        discovered: int | None = None
        try:
            discovered = self.client.discover_company_requisite_preset_id()
        except Exception as exc:  # noqa: BLE001 - existing requisites are optional for preflight
            self.validation_warnings.append(
                f"Не удалось определить PRESET_ID по существующим компаниям: {exc}"
            )

        if discovered is not None:
            self._requisite_preset_id = discovered
            if configured is not None and configured != discovered:
                self.validation_warnings.append(
                    f"BITRIX_REQUISITE_PRESET_ID={configured} не совпадает с реально используемым "
                    f"в коробке PRESET_ID={discovered}; выбран PRESET_ID={discovered}."
                )
        elif configured is not None:
            self._requisite_preset_id = configured
        else:
            # The completed cloud-to-box migration created 618 company
            # requisites with PRESET_ID=1. Keep the same target format.
            self._requisite_preset_id = 1
            self.validation_warnings.append(
                "PRESET_ID не удалось определить автоматически; используется PRESET_ID=1, "
                "как у перенесённых реквизитов компаний."
            )

        self._load_lead_status_catalog()
        if not self.config.bitrix_robot_assignment:
            if self._distribution is not None:
                self._validate_distribution()
            else:
                self._load_manager_workloads()

    def _validate_distribution(self) -> None:
        if not self._assignment_users:
            raise DistributionError("Список участников распределения пуст")
        for user in self._assignment_users.values():
            record = self._get_active_user(user.user_id)
            raw_departments = record.get("UF_DEPARTMENT")
            if raw_departments not in (None, "", []):
                values = raw_departments if isinstance(raw_departments, list) else [raw_departments]
                actual = {
                    int(str(value))
                    for value in values
                    if str(value).strip().isdigit()
                }
                if actual and user.department_id not in actual:
                    raise DistributionError(
                        f"Пользователь {user.user_id} указан в DepartmentID={user.department_id}, "
                        f"но в Bitrix24 состоит в {sorted(actual)}"
                    )

        fixed_ids = set(self._distribution.company_assignments.values())
        for manager_id in sorted(fixed_ids):
            self._get_active_user(manager_id)

        active_astana_departments = set(self._active_astana_scope_department_ids())
        for department_id in sorted(self._users_by_department):
            members = [
                user.user_id
                for user in self._assignment_users.values()
                if user.department_id == department_id
            ]
            heads = [
                user.user_id
                for user in self._assignment_users.values()
                if user.department_id == department_id and is_branch_head(user.role)
            ]
            if department_id not in active_astana_departments:
                # Outside Astana no overflow-to-ROP rule is used. A branch may
                # legitimately contain several managers and no ROP.
                continue
            if len(heads) == 1:
                self._department_heads[department_id] = heads[0]
            elif len(heads) > 1:
                raise DistributionError(
                    f"Для DepartmentID={department_id} в user_list указано несколько РОПов: "
                    + ", ".join(map(str, sorted(heads)))
                )
            elif len(members) == 1:
                # Explicit business exception: when the table contains one
                # person for the department, that person receives the flow.
                self._department_heads[department_id] = members[0]
            else:
                raise DistributionError(
                    f"Для Астаны DepartmentID={department_id} в user_list не указан РОП, "
                    f"а в user_list указано {len(members)} сотрудников"
                )

        manager_ids = sorted(self._assignment_users)
        try:
            self._manager_loads = {
                manager_id: self.client.count_open_leads_for_manager(
                    manager_id,
                    self._terminal_status_ids,
                )
                for manager_id in manager_ids
            }
        except Exception as exc:  # noqa: BLE001 - safe deterministic fallback
            self._manager_loads = {manager_id: 0 for manager_id in manager_ids}
            self.validation_warnings.append(
                "Не удалось прочитать текущую нагрузку из Bitrix24; "
                f"будет использована только нагрузка текущего запуска: {exc}"
            )

    def _get_active_user(self, user_id: int) -> dict[str, Any]:
        record = self._get_user_record(user_id)
        if not record:
            raise DistributionError(f"Пользователь Bitrix24 ID={user_id} не найден")
        if str(record.get("ACTIVE") or "Y").strip().upper() == "N":
            raise DistributionError(f"Пользователь Bitrix24 ID={user_id} неактивен")
        return record

    def _get_user_record(self, user_id: int) -> dict[str, Any] | None:
        if user_id not in self._user_cache:
            self._user_cache[user_id] = self.client.get_user(user_id)
        return self._user_cache[user_id]

    def _load_lead_status_catalog(self) -> None:
        try:
            statuses = self.client.list_lead_statuses()
        except Exception as exc:  # noqa: BLE001 - safe fallbacks remain available
            self.validation_warnings.append(
                f"Не удалось прочитать статусы лидов; для неудачи используется JUNK: {exc}"
            )
            return

        failed: set[str] = set()
        terminal: set[str] = set()
        for row in statuses:
            status_id = str(row.get("STATUS_ID") or row.get("ID") or "").strip()
            semantics = str(row.get("SEMANTICS") or "").strip().upper()
            if not status_id:
                continue
            if semantics == "F":
                failed.add(status_id)
                terminal.add(status_id)
            elif semantics == "S":
                terminal.add(status_id)
        if failed:
            self._failed_status_ids = failed
        if terminal:
            self._terminal_status_ids = terminal

    def _get_lead_fields_meta(self) -> dict[str, Any]:
        if self._lead_fields_meta is None:
            fields = self.client.get_lead_fields()
            self._lead_fields_meta = fields if isinstance(fields, dict) else {}
        return self._lead_fields_meta

    def _load_existing_client_failure_reason_values(self) -> None:
        """Resolve the target enum value for «Уже работает с Евразией».

        The target field is an enumeration after migration. Existing records
        normally return the option ID, while old test/legacy records can expose
        the label. We recognise both, but when creating a new lead we write the
        target option ID whenever the field is an enumeration.
        """
        try:
            fields = self._get_lead_fields_meta()
        except Exception as exc:  # noqa: BLE001 - text fallback remains available
            self.validation_warnings.append(
                "Не удалось прочитать справочник причин неудачи; "
                f"исключение «{self.config.existing_client_failure_reason}» "
                f"будет распознаваться только по тексту: {exc}"
            )
            return

        field_meta = fields.get(self.config.failure_reason_field)
        if not isinstance(field_meta, dict):
            self.validation_warnings.append(
                f"В crm.lead.fields не найдено поле причины {self.config.failure_reason_field}; "
                "текстовое значение из старых записей будет распознано, но ID списка проверить нельзя."
            )
            return

        self._failure_reason_field_type = str(
            field_meta.get("type") or field_meta.get("USER_TYPE_ID") or ""
        ).strip().casefold() or None

        wanted = self._normalise_label(self.config.existing_client_failure_reason)
        for key in ("items", "ITEMS", "list", "LIST", "values", "VALUES"):
            raw = field_meta.get(key)
            if not isinstance(raw, list):
                continue
            for item in raw:
                if not isinstance(item, dict):
                    continue
                label = (
                    item.get("VALUE")
                    or item.get("value")
                    or item.get("NAME")
                    or item.get("name")
                )
                if self._normalise_label(label) != wanted:
                    continue
                option_id = (
                    item.get("ID")
                    or item.get("id")
                    or item.get("VALUE_ID")
                    or item.get("valueId")
                )
                self._existing_client_failure_reason_values.add(wanted)
                if option_id not in (None, ""):
                    encoded = str(option_id).strip()
                    self._existing_client_failure_reason_encoded_value = encoded
                    self._existing_client_failure_reason_values.add(
                        self._normalise_label(encoded)
                    )

        if (
            self._failure_reason_field_type == "enumeration"
            and self._existing_client_failure_reason_encoded_value is None
        ):
            self.validation_warnings.append(
                f"В списке {self.config.failure_reason_field} не найдено значение "
                f"«{self.config.existing_client_failure_reason}». "
                "Лиды с текстовой исторической причиной будут распознаны, но записать причину в enum без ID нельзя."
            )

    def _load_manager_workloads(self) -> None:
        if not self._manager_ids:
            self.validation_warnings.append(
                "Список менеджеров распределения пуст; Bitrix24 назначит ответственного по умолчанию."
            )
            return
        loads: dict[int, int] = {}
        try:
            for manager_id in self._manager_ids:
                loads[manager_id] = self.client.count_open_leads_for_manager(
                    manager_id,
                    self._terminal_status_ids,
                )
        except Exception as exc:  # noqa: BLE001 - distribution still remains possible
            loads = {manager_id: 0 for manager_id in self._manager_ids}
            self.validation_warnings.append(
                "Не удалось получить текущую загрузку менеджеров; "
                f"первичное распределение будет случайным между всеми: {exc}"
            )
        self._manager_loads = loads

    def _validate_lead_generation_field(self) -> None:
        fields = self._get_lead_fields_meta()
        field_meta = fields.get(self.config.lead_generation_field)
        if not isinstance(field_meta, dict):
            raise BitrixError(
                "Не найдено поле лида "
                f"{self.config.lead_generation_field}. Проверьте код поля в коробке."
            )

        field_type = str(
            field_meta.get("type")
            or field_meta.get("TYPE")
            or field_meta.get("userTypeId")
            or field_meta.get("USER_TYPE_ID")
            or ""
        ).strip().lower()
        if field_type in {"", "string", "text"}:
            self._lead_generation_encoded_value = self.config.lead_generation_value
            return
        if field_type not in {"enumeration", "list"}:
            raise BitrixError(
                f"Поле {self.config.lead_generation_field} имеет неподдерживаемый тип {field_type!r}."
            )

        options: list[dict[str, Any]] = []
        for key in ("items", "ITEMS", "list", "LIST", "values", "VALUES"):
            raw = field_meta.get(key)
            if isinstance(raw, list):
                options.extend(item for item in raw if isinstance(item, dict))
        wanted = self._normalise_label(self.config.lead_generation_value)
        matches: list[str] = []
        for item in options:
            label = item.get("VALUE") or item.get("value") or item.get("NAME") or item.get("name")
            option_id = item.get("ID") or item.get("id") or item.get("VALUE_ID") or item.get("valueId")
            if option_id not in (None, "") and self._normalise_label(label) == wanted:
                matches.append(str(option_id))
        matches = list(dict.fromkeys(matches))
        if len(matches) != 1:
            available = [
                str(item.get("VALUE") or item.get("value") or item.get("NAME") or item.get("name") or "")
                for item in options
            ]
            reason = "не найдено" if not matches else "найдено несколько совпадений"
            raise BitrixError(
                f"В списке {self.config.lead_generation_field} значение "
                f"{self.config.lead_generation_value!r} {reason}. Доступно: {available}"
            )
        self._lead_generation_encoded_value = matches[0]

    def _configured_requisite_preset_id(self) -> int | None:
        raw = str(self.config.requisite_preset_id or "").strip()
        if raw.casefold() in {"", "auto", "0", "none", "null"}:
            return None
        if not raw.isdigit() or int(raw) <= 0:
            self.validation_warnings.append(
                f"Некорректный BITRIX_REQUISITE_PRESET_ID={raw!r}; значение будет определено автоматически."
            )
            return None
        return int(raw)

    @property
    def requisite_preset_id(self) -> int | None:
        return self._requisite_preset_id

    @staticmethod
    def _normalise_label(value: Any) -> str:
        return " ".join(str(value or "").casefold().replace("ё", "е").split())

    # ---------- public processing ----------

    def precheck_existing_application(self, app: Application, enrichment: CompanyEnrichment) -> ProcessResult | None:
        """Read-only duplicate check; works even without a BIN."""
        doc_number = str(app.doc_number or "").strip()
        duplicate = self.client.find_lead_by_application(
            doc_number,
            app.bin,
            originator_id=self.config.originator_id,
            extra_select=[
                self.config.lead_generation_field,
                self.config.failure_reason_field,
            ],
        )
        if duplicate:
            return ProcessResult(
                app,
                enrichment,
                action="skipped_existing_application",
                lead_id=str(duplicate.get("ID") or "") or None,
                company_id=str(duplicate.get("COMPANY_ID") or "") or None,
                contact_id=str(duplicate.get("CONTACT_ID") or "") or None,
                assigned_by_id=self._record_assigned_by_id(duplicate),
                assignment_reason="existing_application",
                status_id=str(duplicate.get("STATUS_ID") or "") or None,
                status_reason="existing_application",
                failure_reason=self._record_failure_reason(duplicate),
                warning=f"Заявка {doc_number} уже существует в CRM и не загружена повторно.",
            )
        return None

    def process(self, app: Application, enrichment: CompanyEnrichment) -> ProcessResult:
        """Create one lead per application and shared company master data.

        Duplicate control is based on the exact e-Qazyna application number.
        A repeated application is reported and skipped without creating or
        changing CRM entities. Company, director contact and requisite remain
        shared by BIN.
        """
        warnings: list[str] = []
        company = EntityOutcome(None, "company_not_processed")
        contact = EntityOutcome(None, "contact_not_processed")
        requisite = EntityOutcome(None, "requisite_not_processed")
        reserved_manager_id: int | None = None

        doc_number = str(app.doc_number or "").strip()
        if not doc_number:
            return ProcessResult(
                app,
                enrichment,
                action="error",
                error="У заявки e-Qazyna отсутствует номер; дедупликация невозможна",
            )

        if doc_number in self._seen_application_numbers:
            return ProcessResult(
                app,
                enrichment,
                action="skipped_duplicate_application_in_run",
                warning=f"Заявка {doc_number} повторяется в текущей выборке и пропущена.",
            )
        self._seen_application_numbers.add(doc_number)

        try:
            existing_result = self.precheck_existing_application(app, enrichment)
            if existing_result is not None:
                return existing_result

            existing_company = self._find_existing_company(app)
            existing_contact = self._find_existing_director_contact(
                app,
                enrichment,
                existing_company,
            )
            contact_reference_lead = self._find_contact_reference_lead(existing_contact)
            company_reference_lead = self._find_reference_lead(app, existing_company)

            assignment_contact = self._find_director_assignment_contact(
                enrichment,
                existing_contact,
            )
            inherited_assigned_by_id, assignment_reason = self._resolve_assignment(
                assignment_contact,
                app,
                enrichment,
                existing_bin_owner_id=self._existing_bin_owner_id(
                    existing_company,
                    existing_contact,
                ),
            )
            reserved_manager_id = inherited_assigned_by_id

            lead_status_id, status_reason, failure_reason, status_reference_lead = (
                self._resolve_status(
                    contact_reference_lead,
                    company_reference_lead,
                )
            )
            preserve_existing_package_owner = (
                not self.config.bitrix_robot_assignment
                and self._distribution is not None and existing_company is not None
            )
            force_entity_assignment = self.config.bitrix_robot_assignment or (
                not preserve_existing_package_owner
                and assignment_reason not in {
                    "director_contact_owner",
                    "active_director_owner",
                    "existing_bin_current_owner",
                }
            )

            try:
                company = self._ensure_company(
                    app,
                    enrichment,
                    existing_company=existing_company,
                    preferred_assigned_by_id=inherited_assigned_by_id,
                    force_assigned_by=force_entity_assignment,
                )
                if company.record:
                    self._run_companies_by_bin[app.bin] = company.record
                if company.warning:
                    warnings.append(company.warning)
            except Exception as exc:  # noqa: BLE001 - lead must still be created
                company = EntityOutcome(None, "company_error", warning=f"Компания не сохранена: {exc}")
                warnings.append(company.warning)

            try:
                contact = self._ensure_director_contact(
                    app,
                    enrichment,
                    company.entity_id,
                    existing_contact=(assignment_contact if self.config.bitrix_robot_assignment else existing_contact),
                    # Use the same resolved contact for routing and linking in robot mode.
                    # For an existing contact the parser may use its factual
                    # owner for the new lead, but must not rewrite the contact
                    # itself. A newly created contact still receives the same
                    # owner as its lead.
                    preferred_assigned_by_id=(
                        None
                        if (
                            preserve_existing_package_owner
                            and existing_contact is not None
                        )
                        else inherited_assigned_by_id
                    ),
                    force_assigned_by=force_entity_assignment,
                )
                contact_key = self._director_cache_key(app, enrichment)
                if contact.record and contact_key:
                    self._run_contacts_by_key[contact_key] = contact.record
                if contact.warning:
                    warnings.append(contact.warning)
            except Exception as exc:  # noqa: BLE001 - lead must still be created
                contact = EntityOutcome(None, "contact_error", warning=f"Контакт руководителя не сохранён: {exc}")
                warnings.append(contact.warning)

            if enrichment.error:
                warnings.append(f"eGov: {enrichment.error}")

            lead_result = self._create_lead(
                app,
                enrichment,
                company.entity_id,
                contact.entity_id,
                assigned_by_id=inherited_assigned_by_id,
                assignment_reason=assignment_reason,
                status_id=lead_status_id,
                status_reason=status_reason,
                failure_reason=failure_reason,
                status_reference_lead_id=(
                    str((status_reference_lead or {}).get("ID") or "") or None
                ),
            )

            # Requisite belongs to the company, not to the lead. It is created
            # after the lead so a preset/address problem cannot erase the main
            # parser result.
            try:
                requisite = self._ensure_requisite(app, enrichment, company.entity_id)
                if requisite.record:
                    self._run_requisites_by_bin[app.bin] = requisite.record
                if requisite.warning:
                    warnings.append(requisite.warning)
            except Exception as exc:  # noqa: BLE001 - non-blocking by design
                requisite = EntityOutcome(
                    None,
                    "requisite_error",
                    warning=f"Реквизит компании не сохранён: {exc}",
                )
                warnings.append(requisite.warning)

            if lead_result.warning:
                warnings.append(lead_result.warning)
            lead_result.warning = self._join_warnings(warnings)
            lead_result.company_id = company.entity_id
            lead_result.contact_id = contact.entity_id
            lead_result.requisite_id = requisite.entity_id
            lead_result.company_action = company.action
            lead_result.contact_action = contact.action
            lead_result.requisite_action = requisite.action
            lead_result.address_action = requisite.address_action
            return lead_result
        except Exception as exc:  # noqa: BLE001 - report error per application
            if reserved_manager_id is not None:
                self._release_manager_load(reserved_manager_id)
            return ProcessResult(
                app,
                enrichment,
                action="error",
                company_id=company.entity_id,
                contact_id=contact.entity_id,
                requisite_id=requisite.entity_id,
                company_action=company.action,
                contact_action=contact.action,
                requisite_action=requisite.action,
                warning=self._join_warnings(warnings),
                error=str(exc),
            )

    def _find_existing_company(self, app: Application) -> dict[str, Any] | None:
        planned = self._run_companies_by_bin.get(app.bin)
        if planned and (not self.config.bitrix_robot_assignment or self.config.dry_run):
            return planned
        company = self.client.find_company_by_origin(
            app.bin,
            originator_id=self.config.company_originator_id,
        )
        if company is None:
            # The migrated box stores company BINs mainly in RQ_INN, while
            # newer e-Qazyna requisites can use RQ_BIN. Search every BIN field
            # that the box actually exposes before deciding the company is new.
            bin_fields = [self._requisite_bin_field]
            for candidate in ("RQ_INN", "RQ_BIN"):
                if (
                    candidate in self._available_requisite_fields
                    and candidate not in bin_fields
                ):
                    bin_fields.append(candidate)
            for bin_field in bin_fields:
                company = self.client.find_company_by_bin(
                    app.bin,
                    bin_field=bin_field,
                )
                if company is not None:
                    break
        if company is not None:
            return company

        legacy_lead = self.client.find_latest_lead_by_bin(
            app.bin,
            extra_select=[
                self.config.lead_generation_field,
                self.config.failure_reason_field,
            ],
        )
        lead_company_id = str((legacy_lead or {}).get("COMPANY_ID") or "")
        if lead_company_id.isdigit():
            return self.client.get_company(lead_company_id)
        return None

    def _find_existing_director_contact(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        cache_key = self._director_cache_key(app, enrichment)
        if cache_key and cache_key in self._run_contacts_by_key and (not self.config.bitrix_robot_assignment or self.config.dry_run):
            return self._run_contacts_by_key[cache_key]
        company_id = str((company or {}).get("ID") or "")
        person = self._split_director_name(enrichment.director)
        if not company_id.isdigit():
            return None
        if person is None:
            return self.client.find_company_director_contact(company_id) if self.config.bitrix_robot_assignment else None
        last_name, name, second_name = person
        return self.client.find_director_contact(
            company_id,
            last_name,
            name,
            second_name,
        )

    def _director_cache_key(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
    ) -> str | None:
        person = self._split_director_name(enrichment.director)
        if person is None:
            return None
        normalized = "|".join(self._normalise_label(value) for value in person)
        return f"{app.bin}|{normalized}"

    def _find_director_assignment_contact(
        self,
        enrichment: CompanyEnrichment,
        existing_contact: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Return the historical director card used only for assignment.

        A director may control several companies. The company-specific contact
        is preferred when it already has an approved owner. Otherwise we look
        for the same director FIO globally and inherit that historical owner.
        The global card is not re-linked or edited; it is only an assignment
        reference for the new company/contact/lead bundle. In sheet-driven
        mode an existing BIN is handled separately and keeps its factual owner
        without requiring that owner to be present in user_list.
        """
        if self.config.bitrix_robot_assignment:
            local_owner = self._record_assigned_by_id(existing_contact or {}) or 0
            if local_owner > 0 and local_owner != TECHNICAL_ASSIGNMENT_USER_ID:
                return existing_contact
            person = self._split_director_name(enrichment.director)
            finder = getattr(self.client, "find_director_contact_global", None)
            if person is not None and callable(finder):
                global_contact = finder(*person)
                global_owner = self._record_assigned_by_id(global_contact or {}) or 0
                if global_owner > 0 and (global_owner != TECHNICAL_ASSIGNMENT_USER_ID or not existing_contact):
                    return global_contact
            return existing_contact
        if self._distribution is not None:
            # For a new BIN an owner absent from user_list is meaningful: it
            # triggers routing to that branch's ROP, so it must not be erased
            # by the old hard-coded approved-manager filter. Existing BINs are
            # resolved before that fallback and keep the factual owner.
            if self._record_assigned_by_id(existing_contact or {}) is not None:
                return existing_contact
            person = self._split_director_name(enrichment.director)
            finder = getattr(self.client, "find_director_contact_global", None)
            if person is not None and callable(finder):
                global_contact = finder(*person)
                if self._record_assigned_by_id(global_contact or {}) is not None:
                    return global_contact
            return existing_contact
        if self._approved_record_assigned_by_id(existing_contact or {}) is not None:
            return existing_contact
        person = self._split_director_name(enrichment.director)
        if person is None:
            return existing_contact
        finder = getattr(self.client, "find_director_contact_global", None)
        if not callable(finder):
            return existing_contact
        last_name, name, second_name = person
        global_contact = finder(last_name, name, second_name)
        if self._approved_record_assigned_by_id(global_contact or {}) is not None:
            return global_contact
        return existing_contact

    def _find_contact_reference_lead(
        self,
        contact: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        contact_id = str((contact or {}).get("ID") or "")
        if not contact_id.isdigit():
            return None
        return self.client.find_latest_lead_for_contact(
            contact_id,
            extra_select=[
                self.config.lead_generation_field,
                self.config.failure_reason_field,
            ],
        )

    def _find_reference_lead(
        self,
        app: Application,
        company: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        company_id = str((company or {}).get("ID") or "")
        if company_id.isdigit():
            lead = self.client.find_latest_lead_for_company(
                company_id,
                extra_select=[
                    self.config.lead_generation_field,
                    self.config.failure_reason_field,
                ],
            )
            if lead:
                return lead
        return self.client.find_latest_lead_by_bin(
            app.bin,
            extra_select=[
                self.config.lead_generation_field,
                self.config.failure_reason_field,
            ],
        )

    def _resolve_assignment(
        self,
        contact: dict[str, Any] | None,
        app: Application | None = None,
        enrichment: CompanyEnrichment | None = None,
        *,
        existing_bin_owner_id: int | None = None,
    ) -> tuple[int | None, str | None]:
        """Resolve the lead owner from one unambiguous source.

        In sheet-driven mode an existing BIN keeps its factual contact owner,
        or its company owner when the contact has none. New BINs continue to
        use the configured distribution rules. In legacy mode the approved
        director-contact owner remains the only historical assignment source.
        """
        if self.config.bitrix_robot_assignment:
            owner = self._record_assigned_by_id(contact or {})
            if owner is not None and owner > 0 and owner != TECHNICAL_ASSIGNMENT_USER_ID:
                return owner, "director_contact_owner"
            return TECHNICAL_ASSIGNMENT_USER_ID, "technical_user_bitrix_robots"
        if self._distribution is not None:
            if app is None or enrichment is None:
                raise DistributionError("Для нового распределения не переданы данные заявки")
            return self._resolve_sheet_assignment(
                contact,
                app,
                enrichment,
                existing_bin_owner_id=existing_bin_owner_id,
            )

        manager_id = self._approved_record_assigned_by_id(contact or {})
        if manager_id is not None:
            self._reserve_manager_load(manager_id)
            return manager_id, "director_contact_owner"

        if self._manager_ids:
            return self._select_least_loaded_manager(), "least_loaded_random"

        configured = self._configured_assigned_by_id()
        if configured:
            return configured, "configured_default_no_manager_pool"
        return None, None

    def _resolve_sheet_assignment(
        self,
        contact: dict[str, Any] | None,
        app: Application,
        enrichment: CompanyEnrichment,
        *,
        existing_bin_owner_id: int | None = None,
    ) -> tuple[int, str]:
        fixed = self._distribution.company_assignments.get(normalise_bin(app.bin))
        if fixed is not None:
            # Company_fix is an explicit manual decision. It overrides branch,
            # historical ownership and the one-new-founder capacity.
            self._founder_assignments.setdefault(self._founder_key(app, enrichment), fixed)
            return fixed, "company_fix"

        # An existing BIN is not redistributed. Its factual owner is valid for
        # the new lead even when that employee is absent from user_list. The
        # sheet pool and ROP fallbacks are exclusively for newly encountered
        # BINs. Do not bind this historical ID to other, new BINs of the same
        # founder within the run.
        if existing_bin_owner_id is not None:
            return existing_bin_owner_id, "existing_bin_current_owner"

        owner_id = self._record_assigned_by_id(contact or {})
        founder_key = self._founder_key(app, enrichment)

        # A director/contact owner is the founder binding and therefore wins
        # even when the company's address contains Astana.
        if owner_id is not None:
            if owner_id in self._assignment_users:
                self._founder_assignments[founder_key] = owner_id
                return owner_id, "active_director_owner"
            owner_departments = self._owner_department_ids(owner_id)
            for department_id in owner_departments:
                if (
                    department_id in self._users_by_department
                    or department_id in self._astana_department_ids
                ):
                    selected, reason = self._department_fallback(department_id)
                    self._founder_assignments[founder_key] = selected
                    return selected, reason
            raise DistributionError(
                f"Ответственного учредителя ID={owner_id} нет в user_list, "
                "а его подразделение нельзя сопоставить с актуальным РОПом"
            )

        if founder_key in self._founder_assignments:
            return self._founder_assignments[founder_key], "same_founder_in_run"

        address = " ".join(
            value
            for value in (
                enrichment.legal_address,
                enrichment.region,
                enrichment.city,
            )
            if value
        )
        is_astana = branch_key(address) == "astana"
        if is_astana:
            scope_users = self._astana_scope_users()
            scope_label = (
                "подразделения Астаны DepartmentID="
                + ",".join(map(str, self._active_astana_scope_department_ids()))
            )
        else:
            # Outside Astana the existing behaviour remains global: choose
            # between all current managers from user_list by current load.
            scope_users = sorted(self._assignment_users)
            scope_label = "весь user_list"

        if not scope_users:
            raise DistributionError(
                f"В user_list нет участников для {scope_label} (БИН {app.bin})"
            )

        if len(scope_users) == 1:
            selected = scope_users[0]
            self._founder_assignments[founder_key] = selected
            self._manager_loads[selected] = self._manager_loads.get(selected, 0) + 1
            return selected, "single_scope_user_no_limit"

        regular_users = [
            user_id
            for user_id in scope_users
            if not is_branch_head(self._assignment_users[user_id].role)
        ]
        if not is_astana:
            # The one-founder limit and overflow to a ROP are Astana-specific.
            # Other branches participate through their current managers as-is.
            if not regular_users:
                raise DistributionError(
                    "В user_list нет менеджеров для распределения вне Астаны"
                )
            selected = self._select_sheet_least_loaded(regular_users)
            self._founder_assignments[founder_key] = selected
            return selected, "non_astana_least_loaded_no_rop_limit"

        available = [
            user_id
            for user_id in regular_users
            if not self._new_founders_by_manager.get(user_id)
        ]
        if available:
            selected = self._select_sheet_least_loaded(available)
            self._founder_assignments[founder_key] = selected
            self._new_founders_by_manager.setdefault(selected, set()).add(founder_key)
            return selected, (
                "astana_new_founder_least_loaded"
                if is_astana
                else "new_founder_least_loaded"
            )

        heads = [
            user_id
            for user_id in scope_users
            if is_branch_head(self._assignment_users[user_id].role)
        ]
        if not heads:
            raise DistributionError(
                f"Для {scope_label} исчерпан лимит менеджеров, но в user_list не указан РОП"
            )
        selected = self._select_sheet_least_loaded(heads)
        self._founder_assignments[founder_key] = selected
        return selected, (
            "astana_overflow_to_rop" if is_astana else "overflow_to_rop"
        )

    def _existing_bin_owner_id(
        self,
        company: dict[str, Any] | None,
        contact: dict[str, Any] | None,
    ) -> int | None:
        """Return the factual owner for an already known BIN.

        The company-specific director contact is the strongest binding. If it
        has no owner, preserve the current company owner for the new lead.
        This helper deliberately ignores global same-FIO contacts: they may
        belong to another BIN and therefore remain subject to normal routing.
        """
        if company is None:
            return None
        return (
            self._record_assigned_by_id(contact or {})
            or self._record_assigned_by_id(company)
        )

    def _owner_department_ids(self, owner_id: int) -> list[int]:
        record = self._get_user_record(owner_id)
        if not record:
            return []
        raw = record.get("UF_DEPARTMENT")
        department_ids = raw if isinstance(raw, list) else [raw]
        return [
            int(str(value))
            for value in department_ids
            if str(value or "").strip().isdigit() and int(str(value)) > 0
        ]

    def _department_fallback(self, department_id: int) -> tuple[int, str]:
        members = sorted(set(self._users_by_department.get(department_id, [])))
        is_astana_department = department_id in self._astana_department_ids
        if is_astana_department and (
            department_id == self.config.astana_department_id or not members
        ):
            # A former employee can still belong to parent DepartmentID=46,
            # while all active sales participants live in child departments
            # 65 and 66. Fall back to the whole Astana scope in that case.
            members = self._astana_scope_users()
        if len(members) == 1:
            selected = members[0]
            reason = "missing_owner_to_single_department_user"
        elif not is_astana_department:
            regular_members = [
                user_id
                for user_id in members
                if not is_branch_head(self._assignment_users[user_id].role)
            ]
            if not regular_members:
                raise DistributionError(
                    f"Для DepartmentID={department_id} в user_list нет менеджеров"
                )
            selected = self._select_sheet_least_loaded(regular_members)
            return selected, "missing_owner_to_department_least_loaded"
        else:
            heads = [
                user_id
                for user_id in members
                if is_branch_head(self._assignment_users[user_id].role)
            ]
            if not heads:
                raise DistributionError(
                    f"Для Астаны DepartmentID={department_id} не указан РОП в user_list"
                )
            selected = self._select_sheet_least_loaded(heads)
            return selected, "missing_owner_to_department_head"
        self._manager_loads[selected] = self._manager_loads.get(selected, 0) + 1
        return selected, reason

    def _astana_scope_users(self) -> list[int]:
        return sorted(
            {
                user_id
                for department_id in self._active_astana_scope_department_ids()
                for user_id in self._users_by_department.get(department_id, [])
            }
        )

    def _active_astana_scope_department_ids(self) -> list[int]:
        child_departments = sorted(
            department_id
            for department_id in self._astana_sales_department_ids
            if self._users_by_department.get(department_id)
        )
        return child_departments or [self.config.astana_department_id]

    def _select_sheet_least_loaded(self, user_ids: list[int]) -> int:
        minimum = min(self._manager_loads.get(user_id, 0) for user_id in user_ids)
        candidates = sorted(
            user_id
            for user_id in user_ids
            if self._manager_loads.get(user_id, 0) == minimum
        )
        selected = int(self._random.choice(candidates))
        self._manager_loads[selected] = self._manager_loads.get(selected, 0) + 1
        return selected

    def _founder_key(self, app: Application, enrichment: CompanyEnrichment) -> str:
        person = self._split_director_name(enrichment.director)
        if person:
            return "fio:" + "|".join(self._normalise_label(value) for value in person)
        # Without a reliable FIO, do not merge unrelated companies into one
        # founder merely because the source has an empty director field.
        return "bin:" + normalise_bin(app.bin)

    def _resolve_status(
        self,
        contact_reference_lead: dict[str, Any] | None,
        company_reference_lead: dict[str, Any] | None,
    ) -> tuple[str, str, str | None, dict[str, Any] | None]:
        reference = self._newest_lead(contact_reference_lead, company_reference_lead)
        if (
            reference
            and self._is_failed_lead(reference)
            and self._is_existing_eurasia_client(reference)
        ):
            return (
                DEFAULT_EXISTING_CLIENT_FAILURE_STATUS_ID,
                "existing_eurasia_client_exception",
                self._existing_client_failure_reason_for_write(reference),
                reference,
            )
        return (
            DEFAULT_NEW_LEAD_STATUS_ID,
            "default_new",
            None,
            reference,
        )

    def _is_existing_eurasia_client(self, lead: dict[str, Any]) -> bool:
        return any(
            self._normalise_label(reason) in self._existing_client_failure_reason_values
            for reason in self._record_failure_reason_values(lead)
        )

    def _existing_client_failure_reason_for_write(self, lead: dict[str, Any]) -> str:
        raw_values = self._record_failure_reason_values(lead)
        matching = next(
            (
                value
                for value in raw_values
                if self._normalise_label(value)
                in self._existing_client_failure_reason_values
            ),
            None,
        )
        if self._existing_client_failure_reason_encoded_value:
            return self._existing_client_failure_reason_encoded_value
        if self._failure_reason_field_type == "enumeration":
            raise BitrixError(
                f"Нельзя создать исключение «{self.config.existing_client_failure_reason}»: "
                f"для enum-поля {self.config.failure_reason_field} не определён ID значения."
            )
        return matching or self.config.existing_client_failure_reason

    def _is_failed_lead(self, lead: dict[str, Any]) -> bool:
        semantic = str(lead.get("STATUS_SEMANTIC_ID") or "").strip().upper()
        if semantic == "F":
            return True
        return str(lead.get("STATUS_ID") or "").strip() in self._failed_status_ids

    def _newest_lead(
        self,
        *leads: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        valid = [lead for lead in leads if isinstance(lead, dict) and lead]
        if not valid:
            return None
        return max(valid, key=self._lead_sort_key)

    @staticmethod
    def _lead_sort_key(lead: dict[str, Any]) -> tuple[float, int]:
        raw = str(lead.get("DATE_MODIFY") or lead.get("DATE_CREATE") or "").strip()
        timestamp = 0.0
        if raw:
            try:
                timestamp = datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
            except ValueError:
                timestamp = 0.0
        raw_id = str(lead.get("ID") or "").strip()
        return timestamp, int(raw_id) if raw_id.isdigit() else 0

    def _select_least_loaded_manager(self) -> int:
        if not self._manager_loads:
            self._manager_loads = {manager_id: 0 for manager_id in self._manager_ids}
        minimum = min(self._manager_loads.values())
        least_loaded = sorted(
            manager_id
            for manager_id, load in self._manager_loads.items()
            if load == minimum
        )
        selected = int(self._random.choice(least_loaded))
        self._reserve_manager_load(selected)
        return selected

    def _reserve_manager_load(self, manager_id: int) -> None:
        if manager_id in self._manager_ids:
            self._manager_loads[manager_id] = self._manager_loads.get(manager_id, 0) + 1

    def _release_manager_load(self, manager_id: int) -> None:
        if manager_id in self._manager_loads and self._manager_loads[manager_id] > 0:
            self._manager_loads[manager_id] -= 1

    def _approved_record_assigned_by_id(self, record: dict[str, Any]) -> int | None:
        manager_id = self._record_assigned_by_id(record)
        if manager_id is None:
            return None
        if self._manager_ids and manager_id not in self._manager_ids:
            return None
        return manager_id

    @staticmethod
    def _flatten_scalar_values(value: Any) -> list[str]:
        if isinstance(value, (list, tuple, set)):
            result: list[str] = []
            for item in value:
                result.extend(LeadPipeline._flatten_scalar_values(item))
            return result
        if value in (None, ""):
            return []
        text = str(value).strip()
        return [text] if text else []

    def _record_failure_reason_values(self, record: dict[str, Any]) -> list[str]:
        values = self._flatten_scalar_values(record.get(self.config.failure_reason_field))
        if values:
            return values
        return self._flatten_scalar_values(record.get("STATUS_DESCRIPTION"))

    def _record_failure_reason(self, record: dict[str, Any]) -> str | None:
        values = self._record_failure_reason_values(record)
        return values[0] if values else None

    # ---------- company ----------

    def _ensure_company(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        *,
        existing_company: dict[str, Any] | None,
        preferred_assigned_by_id: int | None,
        force_assigned_by: bool = False,
    ) -> EntityOutcome:
        company = existing_company
        desired = self._company_fields(app, enrichment, company)
        # In workflow 30 robot-routing mode the current package is aligned with
        # the resolved contact owner or ID 4. Legacy callers retain their old
        # policy of not overwriting existing company owners.
        if preferred_assigned_by_id and (company is None or (self.config.bitrix_robot_assignment and force_assigned_by)):
            desired["ASSIGNED_BY_ID"] = preferred_assigned_by_id

        if company:
            company_id = str(company.get("ID") or "")
            if not company_id:
                raise BitrixError("crm.company.list вернул компанию без ID")
            if company.get("_EQAZYNA_PLANNED"):
                return EntityOutcome(company_id, "dry_run_reuse_planned_company", company)
            changed = self._only_changed_fields(company, desired)
            if self.config.dry_run:
                return EntityOutcome(
                    company_id,
                    "dry_run_update_company" if changed else "company_unchanged",
                    company,
                )
            if changed:
                self.client.update_company(company_id, changed)
                company = {**company, **changed}
                return EntityOutcome(company_id, "updated_company", company)
            return EntityOutcome(company_id, "company_unchanged", company)

        if self.config.dry_run:
            company_id = f"DRY_RUN_COMPANY:{app.bin}"
            record = {"ID": company_id, "_EQAZYNA_PLANNED": True, **desired}
            return EntityOutcome(company_id, "dry_run_create_company", record)

        company_id = self.client.create_company(desired)
        return EntityOutcome(company_id, "created_company", {"ID": company_id, **desired})

    def _company_fields(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        current: dict[str, Any] | None,
    ) -> dict[str, object]:
        short_name = short_organization_name(enrichment.name or app.applicant_name)
        current_comments = str((current or {}).get("COMMENTS") or "")
        comments = self._append_marked_comment_once(
            current_comments,
            f"EQAZYNA_MASTER_DATA:{app.bin}",
            build_company_summary(app, enrichment),
        )
        fields: dict[str, object] = {
            "TITLE": short_name,
            "OPENED": "Y",
            "COMMENTS": comments,
            "ORIGINATOR_ID": self.config.company_originator_id,
            "ORIGIN_ID": app.bin,
        }
        phone = self._merge_multifield((current or {}).get("PHONE"), enrichment.phone)
        if phone:
            fields["PHONE"] = phone
        if enrichment.legal_address:
            fields["ADDRESS"] = enrichment.legal_address
        if enrichment.city:
            fields["ADDRESS_CITY"] = enrichment.city
        if enrichment.region:
            fields["ADDRESS_REGION"] = enrichment.region
            fields["ADDRESS_PROVINCE"] = enrichment.region
        fields["ADDRESS_COUNTRY"] = "Казахстан"
        return fields

    # ---------- requisite and address ----------

    def _ensure_requisite(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company_id: str | None,
    ) -> EntityOutcome:
        planned = self._run_requisites_by_bin.get(app.bin)
        if planned:
            return EntityOutcome(
                str(planned.get("ID") or "") or None,
                "dry_run_reuse_planned_requisite" if self.config.dry_run else "reused_run_requisite",
                planned,
                address_action="address_reused_in_run",
            )
        if not company_id:
            return EntityOutcome(None, "requisite_skipped", warning="Реквизит не создан: отсутствует компания")
        if company_id.startswith("DRY_RUN_COMPANY"):
            requisite_id = f"DRY_RUN_REQUISITE:{app.bin}"
            record = {"ID": requisite_id, "_EQAZYNA_PLANNED": True}
            return EntityOutcome(
                requisite_id,
                "dry_run_create_requisite",
                record,
                address_action=(
                    "dry_run_create_address" if enrichment.legal_address else "address_skipped_no_value"
                ),
            )

        requisite = self.client.find_company_requisite(
            company_id,
            app.bin,
            bin_field=self._requisite_bin_field,
        )
        desired = self._requisite_fields(app, enrichment, company_id)
        if requisite:
            requisite_id = str(requisite.get("ID") or "")
            if not requisite_id:
                raise BitrixError("crm.requisite.list вернул реквизит без ID")
            changed = self._only_changed_fields(requisite, desired)
            if self.config.dry_run:
                action = "dry_run_update_requisite" if changed else "requisite_unchanged"
            else:
                if changed:
                    self.client.update_requisite(requisite_id, changed)
                    action = "updated_requisite"
                else:
                    action = "requisite_unchanged"
        else:
            if self.config.dry_run:
                requisite_id = "DRY_RUN_REQUISITE"
                action = "dry_run_create_requisite"
            else:
                requisite_id = self.client.create_requisite(desired)
                action = "created_requisite"

        address_action: str | None = None
        warning: str | None = None
        if enrichment.legal_address:
            try:
                address_action = self._ensure_requisite_address(requisite_id, enrichment)
            except Exception as exc:  # noqa: BLE001 - requisite remains valid
                warning = f"Адрес реквизита не сохранён: {exc}"
        else:
            address_action = "address_skipped_no_value"

        return EntityOutcome(
            requisite_id,
            action,
            requisite,
            warning=warning,
            address_action=address_action,
        )

    def _requisite_fields(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company_id: str,
    ) -> dict[str, object]:
        preset_id = int(self._requisite_preset_id or 1)
        full_name = str(enrichment.name or app.applicant_name or "").strip()
        short_name = short_organization_name(full_name)
        fields: dict[str, object] = {
            "ENTITY_TYPE_ID": 4,
            "ENTITY_ID": int(company_id),
            "PRESET_ID": preset_id,
            "NAME": f"БИН {app.bin}. {full_name or short_name}",
            "ACTIVE": "Y",
            "ADDRESS_ONLY": "N",
            "SORT": 500,
            "XML_ID": f"EQAZYNA-REQ-{app.bin}",
            "ORIGINATOR_ID": self.config.company_originator_id,
            self._requisite_bin_field: app.bin,
        }
        optional = {
            "RQ_COMPANY_NAME": short_name,
            "RQ_COMPANY_FULL_NAME": full_name,
            "RQ_DIRECTOR": enrichment.director,
            "RQ_OKED": enrichment.oked,
        }
        for field_name, value in optional.items():
            if value and field_name in self._available_requisite_fields:
                fields[field_name] = value
        return fields

    def _ensure_requisite_address(
        self,
        requisite_id: str,
        enrichment: CompanyEnrichment,
    ) -> str:
        if requisite_id == "DRY_RUN_REQUISITE":
            return "dry_run_create_address"
        existing = self.client.find_requisite_address(requisite_id, 1)
        fields: dict[str, object] = {
            "ENTITY_TYPE_ID": 8,
            "ENTITY_ID": int(requisite_id),
            "TYPE_ID": 1,
            "ADDRESS_1": enrichment.legal_address or "",
            "CITY": enrichment.city or "",
            "REGION": enrichment.region or "",
            "PROVINCE": enrichment.region or "",
            "COUNTRY": "Казахстан",
            "COUNTRY_CODE": "KZ",
        }
        if self.config.dry_run:
            return "dry_run_update_address" if existing else "dry_run_create_address"
        if existing:
            self.client.update_address(fields)
            return "updated_address"
        self.client.create_address(fields)
        return "created_address"

    # ---------- director contact ----------

    def _ensure_director_contact(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company_id: str | None,
        *,
        existing_contact: dict[str, Any] | None = None,
        preferred_assigned_by_id: int | None = None,
        force_assigned_by: bool = False,
    ) -> EntityOutcome:
        person = self._split_director_name(enrichment.director)
        if person is None:
            if self.config.bitrix_robot_assignment and existing_contact:
                contact_id = str(existing_contact.get("ID") or "")
                if not contact_id.isdigit():
                    raise BitrixError("Контакт руководителя компании не содержит корректного ID")
                changed = {}
                if preferred_assigned_by_id:
                    changed = self._only_changed_fields(
                        existing_contact, {"ASSIGNED_BY_ID": preferred_assigned_by_id},
                    )
                if not changed:
                    return EntityOutcome(contact_id, "contact_unchanged", existing_contact)
                if self.config.dry_run:
                    return EntityOutcome(contact_id, "dry_run_update_contact", existing_contact)
                self.client.update_contact(contact_id, changed)
                return EntityOutcome(contact_id, "updated_contact", {**existing_contact, **changed})
            return EntityOutcome(
                None,
                "contact_skipped_no_valid_fio",
                warning=(
                    "Контакт руководителя не создан: eGov не вернул полноценное ФИО"
                    if enrichment.director
                    else None
                ),
            )
        if existing_contact and existing_contact.get("_EQAZYNA_PLANNED"):
            contact_id = str(existing_contact.get("ID") or "")
            return EntityOutcome(contact_id or None, "dry_run_reuse_planned_contact", existing_contact)
        if not company_id:
            return EntityOutcome(None, "contact_skipped", warning="Контакт не создан: отсутствует компания")
        if company_id.startswith("DRY_RUN_COMPANY"):
            if self.config.bitrix_robot_assignment and existing_contact:
                contact_id = str(existing_contact.get("ID") or "")
                if contact_id:
                    return EntityOutcome(contact_id, "dry_run_update_contact", existing_contact)
            desired = self._contact_fields(
                app,
                enrichment,
                "0",
                person,
                None,
            )
            desired["COMPANY_ID"] = company_id
            if preferred_assigned_by_id:
                desired["ASSIGNED_BY_ID"] = preferred_assigned_by_id
            contact_key = self._director_cache_key(app, enrichment) or app.bin
            contact_id = f"DRY_RUN_CONTACT:{contact_key}"
            record = {"ID": contact_id, "_EQAZYNA_PLANNED": True, **desired}
            return EntityOutcome(contact_id, "dry_run_create_contact", record)

        last_name, name, second_name = person
        contact = existing_contact or self.client.find_director_contact(
            company_id,
            last_name,
            name,
            second_name,
        )
        if contact is None:
            # Flow 35 keeps one canonical director contact even when the same
            # person controls several companies. Reuse that contact instead of
            # creating a second card for the next BIN.
            finder = getattr(self.client, "find_director_contact_global", None)
            if callable(finder):
                contact = finder(last_name, name, second_name)
        desired = self._contact_fields(app, enrichment, company_id, person, contact)
        current_owner = self._record_assigned_by_id(contact or {})
        if preferred_assigned_by_id and (
            contact is None
            or current_owner is None
            or force_assigned_by
        ):
            desired["ASSIGNED_BY_ID"] = preferred_assigned_by_id

        if contact:
            contact_id = str(contact.get("ID") or "")
            if not contact_id:
                raise BitrixError("crm.contact.list вернул контакт без ID")
            if contact.get("_EQAZYNA_PLANNED"):
                return EntityOutcome(contact_id, "dry_run_reuse_planned_contact", contact)
            changed = self._only_changed_fields(contact, desired)
            if self.config.dry_run:
                return EntityOutcome(
                    contact_id,
                    "dry_run_update_contact" if changed else "contact_unchanged",
                    contact,
                )

            link_warning: str | None = None
            linker = getattr(self.client, "ensure_contact_company_link", None)
            if callable(linker):
                try:
                    linker(contact_id, company_id)
                except Exception as exc:  # noqa: BLE001 - lead/contact reuse must continue
                    link_warning = (
                        f"Контакт {contact_id} найден, но не удалось добавить связь "
                        f"с компанией {company_id}: {exc}"
                    )

            if changed:
                self.client.update_contact(contact_id, changed)
                return EntityOutcome(
                    contact_id,
                    "updated_contact",
                    {**contact, **changed},
                    warning=link_warning,
                )
            return EntityOutcome(
                contact_id,
                "contact_unchanged",
                contact,
                warning=link_warning,
            )

        if self.config.dry_run:
            contact_key = self._director_cache_key(app, enrichment) or app.bin
            contact_id = f"DRY_RUN_CONTACT:{contact_key}"
            record = {"ID": contact_id, "_EQAZYNA_PLANNED": True, **desired}
            return EntityOutcome(contact_id, "dry_run_create_contact", record)
        contact_id = self.client.create_contact(desired)
        return EntityOutcome(contact_id, "created_contact", {"ID": contact_id, **desired})

    def _contact_fields(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company_id: str,
        person: tuple[str, str, str],
        current: dict[str, Any] | None,
    ) -> dict[str, object]:
        last_name, name, second_name = person
        current_comments = str((current or {}).get("COMMENTS") or "")
        contact_comment = "\n".join(
            [
                "Руководитель организации из data.egov.kz",
                f"Исходное ФИО: {enrichment.director}",
                f"БИН компании: {app.bin}",
                "Источник: e-Qazyna / eGov",
            ]
        )
        comments = self._append_marked_comment_once(
            current_comments,
            f"EQAZYNA_DIRECTOR:{app.bin}",
            contact_comment,
        )
        current_primary_company_id = str((current or {}).get("COMPANY_ID") or "").strip()
        primary_company_id = (
            int(current_primary_company_id)
            if current_primary_company_id.isdigit()
            else int(company_id)
        )
        fields: dict[str, object] = {
            "LAST_NAME": last_name,
            "NAME": name,
            "POST": "Руководитель",
            # Never move an existing canonical director contact away from its
            # primary company. Additional companies are attached through
            # crm.contact.company.add.
            "COMPANY_ID": primary_company_id,
            "OPENED": "Y",
            "COMMENTS": comments,
        }
        if second_name:
            fields["SECOND_NAME"] = second_name
        return fields

    # ---------- lead ----------

    def _create_lead(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company_id: str | None,
        contact_id: str | None,
        *,
        assigned_by_id: int | None,
        assignment_reason: str | None,
        status_id: str,
        status_reason: str,
        failure_reason: str | None,
        status_reference_lead_id: str | None,
    ) -> ProcessResult:
        fields = self._create_fields(
            app,
            enrichment,
            company_id,
            contact_id,
            assigned_by_id=assigned_by_id,
            status_id=status_id,
            failure_reason=failure_reason,
        )

        if self.config.dry_run:
            return ProcessResult(
                app,
                enrichment,
                action="dry_run_create_lead",
                lead_id="DRY_RUN_LEAD",
                assigned_by_id=assigned_by_id,
                assignment_reason=assignment_reason,
                status_id=status_id,
                status_reason=status_reason,
                failure_reason=failure_reason,
                status_reference_lead_id=status_reference_lead_id,
            )

        lead_id = self.client.create_lead(fields)
        warning = self._safe_add_timeline_comment(lead_id, app, enrichment)
        return ProcessResult(
            app,
            enrichment,
            action="created_lead",
            lead_id=lead_id,
            assigned_by_id=assigned_by_id,
            assignment_reason=assignment_reason,
            status_id=status_id,
            status_reason=status_reason,
            failure_reason=failure_reason,
            status_reference_lead_id=status_reference_lead_id,
            warning=warning,
        )

    def _create_fields(
        self,
        app: Application,
        enrichment: CompanyEnrichment,
        company_id: str | None,
        contact_id: str | None,
        *,
        assigned_by_id: int | None,
        status_id: str,
        failure_reason: str | None,
    ) -> dict[str, object]:
        fields: dict[str, object] = {
            "TITLE": build_lead_title(app, enrichment),
            "COMPANY_TITLE": short_organization_name(enrichment.name or app.applicant_name),
            "STATUS_ID": status_id or "NEW",
            "OPENED": "Y",
            "COMMENTS": build_lead_comment(app, enrichment),
            "ORIGINATOR_ID": self.config.originator_id,
            "ORIGIN_ID": app.doc_number,
            "SOURCE_ID": self.config.source_id,
            "SOURCE_DESCRIPTION": self.config.source_description,
            self.config.lead_generation_field: self._lead_generation_encoded_value,
        }
        if failure_reason:
            fields[self.config.failure_reason_field] = failure_reason
        self._add_lead_master_links(fields, enrichment, company_id, contact_id)
        if assigned_by_id:
            fields["ASSIGNED_BY_ID"] = assigned_by_id
        return fields

    def _add_lead_master_links(
        self,
        fields: dict[str, object],
        enrichment: CompanyEnrichment,
        company_id: str | None,
        contact_id: str | None,
        current: dict[str, Any] | None = None,
    ) -> None:
        if company_id and company_id.isdigit():
            fields["COMPANY_ID"] = int(company_id)
        if contact_id and contact_id.isdigit():
            fields["CONTACT_ID"] = int(contact_id)
        person = self._split_director_name(enrichment.director)
        if person:
            last_name, name, second_name = person
            fields["LAST_NAME"] = last_name
            fields["NAME"] = name
            if second_name:
                fields["SECOND_NAME"] = second_name
        phone = self._merge_multifield((current or {}).get("PHONE"), enrichment.phone)
        if phone:
            fields["PHONE"] = phone
        if enrichment.legal_address:
            fields["ADDRESS"] = enrichment.legal_address
        if enrichment.city:
            fields["ADDRESS_CITY"] = enrichment.city
        if enrichment.region:
            fields["ADDRESS_REGION"] = enrichment.region

    # ---------- generic helpers ----------

    def _only_changed_fields(
        self,
        current: dict[str, Any],
        desired: dict[str, object],
    ) -> dict[str, object]:
        changed: dict[str, object] = {}
        for field_name, value in desired.items():
            current_value = current.get(field_name)
            if field_name in {"PHONE", "EMAIL", "WEB", "IM"}:
                if self._normalise_multifield(current_value) != self._normalise_multifield(value):
                    changed[field_name] = value
                continue
            if str(current_value or "") != str(value or ""):
                changed[field_name] = value
        return changed

    @staticmethod
    def _normalise_multifield(value: Any) -> list[tuple[str, str]]:
        if not isinstance(value, list):
            return []
        result: list[tuple[str, str]] = []
        for item in value:
            if not isinstance(item, dict):
                continue
            field_value = str(item.get("VALUE") or "").strip()
            value_type = str(item.get("VALUE_TYPE") or "WORK").strip().upper()
            if field_value:
                result.append((field_value, value_type))
        return sorted(set(result))

    def _merge_multifield(
        self,
        current: Any,
        new_value: str | None,
    ) -> list[dict[str, str]] | None:
        values = self._normalise_multifield(current)
        candidate = str(new_value or "").strip()
        if candidate and all(value != candidate for value, _ in values):
            values.append((candidate, "WORK"))
        if not values:
            return None
        return [
            {"VALUE": value, "VALUE_TYPE": value_type or "WORK"}
            for value, value_type in sorted(set(values))
        ]

    @staticmethod
    def _append_marked_comment_once(
        current: str,
        marker: str,
        block: str,
    ) -> str:
        marker_line = f"[[{marker}]]"
        current = str(current or "").strip()
        if marker_line in current:
            return current[:65000]
        addition = f"{block.rstrip()}\n{marker_line}"
        if current:
            return f"{current}\n\n{addition}"[:65000]
        return addition[:65000]

    @staticmethod
    def _split_director_name(value: str | None) -> tuple[str, str, str] | None:
        raw = re.sub(r"\s+", " ", str(value or "")).strip(" .,-")
        if not raw:
            return None
        lowered = raw.casefold().replace("ё", "е")
        invalid = {
            "не найден",
            "не найдено",
            "нет данных",
            "без имени",
            "руководитель",
            "директор",
            "null",
            "none",
        }
        if lowered in invalid:
            return None
        parts = [part for part in raw.split(" ") if part]
        if len(parts) < 2:
            return None
        return parts[0], parts[1], " ".join(parts[2:])

    def _safe_add_timeline_comment(
        self,
        lead_id: str,
        app: Application,
        enrichment: CompanyEnrichment,
    ) -> str | None:
        try:
            self.client.add_timeline_comment("lead", lead_id, build_timeline_comment(app, enrichment))
            return None
        except Exception as exc:  # noqa: BLE001 - lead write remains successful
            return f"Лид сохранён, но комментарий таймлайна не добавлен: {exc}"

    def _configured_assigned_by_id(self) -> int | None:
        if self.config.assigned_by_id in (None, ""):
            return None
        try:
            return int(self.config.assigned_by_id)
        except (TypeError, ValueError) as exc:
            raise BitrixError(
                f"BITRIX_ASSIGNED_BY_ID должен быть числовым ID, получено: {self.config.assigned_by_id!r}"
            ) from exc

    @staticmethod
    def _record_assigned_by_id(record: dict[str, Any]) -> int | None:
        value = record.get("ASSIGNED_BY_ID")
        if value in (None, ""):
            return None
        try:
            return int(value)
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _join_warnings(values: list[str]) -> str | None:
        unique: list[str] = []
        for value in values:
            cleaned = str(value or "").strip()
            if cleaned and cleaned not in unique:
                unique.append(cleaned)
        return " | ".join(unique) if unique else None
