"""Saved dated cases on Postgres: owner-scoped immutable history, atomic writes, original retry receipts."""

from __future__ import annotations

import base64
import os
import platform
import re
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from uuid import UUID, uuid4

from pydantic import JsonValue, ValidationError

from .assessment import assess_commercial
from .assessment_contracts import SCHEMA_VERSION as ASSESSMENT_SCHEMA_VERSION
from .assessment_contracts import SERIALIZATION_VERSION as ASSESSMENT_SERIALIZATION_VERSION
from .assessment_contracts import CommercialAssessment, CommercialAssessmentRequest
from .authentication import valid_actor
from .case_contracts import (
    STORAGE_VERSION,
    CaseCreate,
    CaseEdit,
    CaseEvent,
    CasePage,
    CaseSnapshot,
    CaseSummary,
    EventContext,
    RecordingMetadata,
    RevisionPage,
    RevisionSummary,
)
from .case_errors import CaseStoreError as CaseStoreError
from .case_replay import replay_snapshot
from .config import DEFAULT_POLICY, PolicyConfig
from .contract_errors import validation_field_errors
from .core import CALCULATION_VERSION
from .database import Connection, Database, database_for
from .db_migrations import migrations
from .finance import as_decimal, decimal_text
from .ingestion import parse_structured
from .json_values import JsonObject, canonical_json, json_array, json_integer, json_object, json_string

if TYPE_CHECKING:
    from .case_contracts import ReplayResult
    from .comparison_contracts import ComparisonCreate, ComparisonPage, ComparisonRecord
    from .comparison_storage import ComparisonReceipt

AssessmentOperation = Callable[[CommercialAssessmentRequest, PolicyConfig], CommercialAssessment]


def _default_policy() -> PolicyConfig:
    return DEFAULT_POLICY


ANNUAL_FIELDS = frozenset(
    (
        "gross_receipts",
        "cogs",
        "operating_expense_excl_dna_interest_comp",
        "officer_compensation",
        "depreciation",
        "amortization",
        "interest_expense",
        "section_179",
        "k1_distribution",
    )
)
EDIT_FIELDS = {
    "existing_debt": frozenset(("cpltd_annual", "operating_lease_annual")),
    "proposed_loan": frozenset(("amount", "annual_rate", "term_months")),
    "guarantors": frozenset(
        (
            "ownership_percentage",
            "wages",
            "interest_dividend_income",
            "mortgage_pi_annual",
            "auto_loan_annual",
            "credit_card_min_annual",
        )
    ),
    "working_capital": frozenset(("ar_increase", "inventory_increase", "ap_increase", "cash_taxes_paid")),
}


SUPPORTED_DEFINITION = (ASSESSMENT_SCHEMA_VERSION, CALCULATION_VERSION, ASSESSMENT_SERIALIZATION_VERSION)
# Payload columns stay exact text (hashes and receipts compare bytes); listings read them as jsonb.
SUMMARY_COLUMNS = """c.case_id,c.borrower_name,c.created_at,c.head_revision AS revision,
    c.head_run_id AS run_id,c.recorded_at,
    j.a #>> '{schema_version}' AS a_schema,
    j.a #>> '{calculation_version}' AS a_calculation,
    j.a #>> '{serialization_version}' AS a_serialization,
    j.a #>> '{decision,outcome}' AS a_outcome,
    j.a #>> '{current_facts,dscr,reported_value}' AS a_dscr,
    jsonb_typeof(j.a #> '{current_facts,dscr,reported_value}') AS a_dscr_type,
    j.a #>> '{normalized_input,proposed_loan,amount}' AS a_amount,
    jsonb_typeof(j.a #> '{normalized_input,proposed_loan,amount}') AS a_amount_type,
    j.a #>> '{normalized_input,assessment_as_of}' AS a_as_of"""
SUPPORTED_RUN = """j.a #>> '{schema_version}'=%s
    AND j.a #>> '{calculation_version}'=%s
    AND j.a #>> '{serialization_version}'=%s"""
SCHEMA_VERSION = len(migrations())
Row = Mapping[str, Any]


@dataclass(frozen=True)
class CaseQuery:
    """Optional listing search; the default query keeps the original order and v1 cursors."""

    q: str | None = None
    outcome: Literal["approve", "review", "decline"] | None = None
    sort: Literal["created", "updated"] = "created"

    @property
    def legacy(self) -> bool:
        return self.q is None and self.outcome is None and self.sort == "created"

    def binding(self) -> str:
        return sha256(_canonical({"outcome": self.outcome, "q": self.q, "sort": self.sort}).encode()).hexdigest()


LISTING_OUTCOMES: dict[str, Literal["approve", "review", "decline"]] = {
    "approve": "approve",
    "review": "review",
    "decline": "decline",
}


def case_query(q: str | None = None, outcome: str | None = None, sort: str | None = None) -> CaseQuery:
    text = None
    if q is not None:
        text = q.strip()
        if not 1 <= len(text) <= 120 or not text.isprintable():
            raise CaseStoreError(400, "invalid_query", "Search text must contain 1 to 120 printable characters")
    if outcome is not None and outcome not in LISTING_OUTCOMES:
        raise CaseStoreError(400, "invalid_query", "Outcome must be approve, review or decline")
    if sort is not None and sort not in ("created", "updated"):
        raise CaseStoreError(400, "invalid_query", "Sort must be created or updated")
    return CaseQuery(
        q=text,
        outcome=LISTING_OUTCOMES[outcome] if outcome is not None else None,
        sort="updated" if sort == "updated" else "created",
    )


def _like_pattern(text: str) -> str:
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def _canonical(value: object) -> str:
    return canonical_json(value)


def _hash(value: object) -> str:
    return sha256(
        _canonical({"serialization_version": STORAGE_VERSION, "payload": value}).encode()
    ).hexdigest()


def _decode(value: str) -> JsonObject:
    try:
        return parse_structured(value, "json")
    except (ValueError, TypeError, OverflowError, RecursionError) as exc:
        raise CaseStoreError(503, "storage_integrity", "Stored JSON failed content verification") from exc


def require_uuid(value: str | None, name: str = "case ID") -> str:
    try:
        return str(UUID(value))
    except (ValueError, TypeError, AttributeError) as exc:
        raise CaseStoreError(400, "invalid_identifier", f"{name} must be a UUID") from exc


def require_etag(value: str | None) -> str:
    if value is None:
        raise CaseStoreError(428, "precondition_required", "One strong If-Match ETag is required")
    if not isinstance(value, str) or not re.fullmatch(r'"[!#-~\x80-\xff]+"', value):
        raise CaseStoreError(400, "invalid_precondition", "If-Match must contain one quoted strong ETag")
    return value


def etag_for(snapshot: CaseSnapshot) -> str:
    return f'"{STORAGE_VERSION}:{snapshot.case_id}:{snapshot.revision}:{snapshot.payload_hash}"'


def serialize_snapshot(snapshot: CaseSnapshot) -> str:
    """One representation for first response, reads, and the original receipt."""
    return _canonical(snapshot.model_dump(mode="json"))


@dataclass(frozen=True)
class WriteReceipt:
    snapshot: CaseSnapshot
    etag: str
    status: int = 201
    replayed: bool = False


def recording_metadata(database_version: str | None = None) -> RecordingMetadata:
    baseline = Path(__file__).resolve().parents[1] / "constraints-py312.txt"
    source = os.environ.get("SPREADLINE_BUILD_REVISION", "")
    source_revision = source.lower() if re.fullmatch(r"[0-9a-fA-F]{40}", source) else None
    return RecordingMetadata(
        python_version=platform.python_version(),
        database_version=f"PostgreSQL {database_version or 'unknown'}",
        packages={name: version(name) for name in ("fastapi", "psycopg", "pydantic", "starlette", "uvicorn")},
        dependency_baseline_sha256=sha256(baseline.read_bytes()).hexdigest(),
        source_revision=source_revision,
        source_status="build_reported" if source_revision else "development_unverified",
    )


def _count(connection: Connection, query: str, parameters: tuple[object, ...]) -> int:
    row = connection.execute(query.encode(), parameters).fetchone()
    return int(row["n"]) if row else 0


class CaseStore:
    """Every operation is one owner-scoped Postgres transaction; no connection crosses a worker thread."""

    def __init__(
        self,
        database: Database | str,
        *,
        owner_id: str,
        timeout: float = 2.0,
        assessment_operation: AssessmentOperation = assess_commercial,
        policy_provider: Callable[[], PolicyConfig] = _default_policy,
        recording: RecordingMetadata | None = None,
    ) -> None:
        self.database = database_for(database) if isinstance(database, str) else database
        try:
            owner = str(UUID(owner_id))
        except (ValueError, TypeError, AttributeError) as exc:
            raise ValueError("Case owner must be a UUID") from exc
        if owner != owner_id:
            raise ValueError("Case owner must be a canonical lowercase UUID")
        self.owner_id = owner
        # The recorded actor is the account that owns the write.
        self.actor = valid_actor(owner)
        self.timeout = timeout
        self.assessment_operation = assessment_operation
        self.policy_provider = policy_provider
        self._recording = recording

    @property
    def recording(self) -> RecordingMetadata:
        return self._recording or recording_metadata(self.database.server_version)

    @contextmanager
    def _db(self, write: bool = False) -> Iterator[Connection]:
        with self.database.transaction(self.owner_id, write=write, lock_timeout=self.timeout) as connection:
            yield connection

    @staticmethod
    def _serialize_operation(connection: Connection, owner_id: str, operation_id: str) -> None:
        """Concurrent writes that share one Idempotency-Key run one after another."""
        connection.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (f"{owner_id}:{operation_id}",)
        )

    @staticmethod
    def _snapshot(
        connection: Connection, owner_id: str, case_id: str, revision: int | None = None
    ) -> CaseSnapshot:
        selected_head = revision is None
        if revision is None:
            head = connection.execute(
                "SELECT head_revision FROM cases WHERE owner_id=%s AND case_id=%s", (owner_id, case_id)
            ).fetchone()
            if head is None:
                raise CaseStoreError(404, "case_not_found", "Case not found")
            revision = int(head["head_revision"])
        row = connection.execute(
            """SELECT v.case_id,v.revision,v.parent_revision,v.run_id,v.recorded_at,v.input_json,v.input_hash,
            r.assessment_json,r.recording_json,r.payload_hash,e.event_json
            FROM revisions v JOIN runs r ON r.run_id=v.run_id AND r.owner_id=v.owner_id
            JOIN events e ON e.case_id=v.case_id AND e.revision=v.revision AND e.owner_id=v.owner_id
            WHERE v.owner_id=%s AND v.case_id=%s AND v.revision=%s""",
            (owner_id, case_id, revision),
        ).fetchone()
        if row is None:
            if (
                selected_head
                or connection.execute(
                    "SELECT 1 FROM revisions WHERE owner_id=%s AND case_id=%s AND revision=%s",
                    (owner_id, case_id, revision),
                ).fetchone()
            ):
                raise CaseStoreError(503, "storage_integrity", "Stored revision is missing its run or event")
            raise CaseStoreError(404, "revision_not_found", "Revision not found")
        try:
            data = dict(
                storage_serialization_version=STORAGE_VERSION,
                case_id=row["case_id"],
                revision=row["revision"],
                parent_revision=row["parent_revision"],
                run_id=row["run_id"],
                recorded_at=row["recorded_at"],
                normalized_input=_decode(row["input_json"]),
                input_hash=row["input_hash"],
                assessment=_decode(row["assessment_json"]),
                event=_decode(row["event_json"]),
                recording=_decode(row["recording_json"]),
            )
            event = json_object(data["event"])
            if (
                _hash(data) != row["payload_hash"]
                or _hash(data["normalized_input"]) != data["input_hash"]
                or json_object(data["assessment"])["normalized_input"] != data["normalized_input"]
                or any(event[key] != data[key] for key in ("case_id", "revision", "run_id", "recorded_at"))
            ):
                raise ValueError("Stored snapshot hash/link mismatch")
            return CaseSnapshot.model_validate_json(_canonical({**data, "payload_hash": row["payload_hash"]}))
        except (ValueError, KeyError, TypeError, OverflowError, RecursionError) as exc:
            raise CaseStoreError(
                503, "storage_integrity", "Stored snapshot failed content verification"
            ) from exc

    def get(self, case_id: str, revision: int | None = None) -> CaseSnapshot:
        case_id = require_uuid(case_id)
        if revision is not None and (type(revision) is not int or revision < 1):
            raise CaseStoreError(400, "invalid_revision", "Revision must be a positive integer")
        with self._db() as connection:
            return self._snapshot(connection, self.owner_id, case_id, revision)

    @staticmethod
    def _retry(
        connection: Connection,
        owner_id: str,
        operation_id: str,
        command_hash: str,
        *,
        comparison_write: bool = False,
        command_data: JsonObject | None = None,
    ) -> WriteReceipt | None:
        if not comparison_write and connection.execute(
            "SELECT 1 FROM scenario_comparison_operations WHERE owner_id=%s AND operation_id=%s",
            (owner_id, operation_id),
        ).fetchone():
            from .comparison_storage import original_operation

            original_operation(connection, owner_id, operation_id)
            raise CaseStoreError(
                409, "operation_conflict", "Successful operation ID belongs to a comparison write"
            )
        row = connection.execute(
            """SELECT operation_id,command_json,command_hash,case_id,revision,run_id,status,etag,receipt_json
            FROM successful_operations WHERE owner_id=%s AND operation_id=%s""",
            (owner_id, operation_id),
        ).fetchone()
        if row is None:
            return None
        recorded_command = _decode(row["command_json"])
        if (
            not isinstance(recorded_command, dict)
            or recorded_command.get("action") not in ("create", "edit")
            or not isinstance(recorded_command.get("command"), dict)
            or _hash(recorded_command) != row["command_hash"]
        ):
            raise CaseStoreError(503, "storage_integrity", "Stored operation command failed verification")
        if comparison_write or (
            row["command_hash"] != command_hash
            and (command_data is None or CaseStore._normalized_command(recorded_command) != command_data)
        ):
            raise CaseStoreError(
                409, "operation_conflict", "Successful operation ID was reused with a different command"
            )
        snapshot = CaseStore._snapshot(connection, owner_id, row["case_id"], row["revision"])
        if (
            row["receipt_json"] != serialize_snapshot(snapshot)
            or row["etag"] != etag_for(snapshot)
            or row["run_id"] != snapshot.run_id
            or row["status"] != 201
        ):
            raise CaseStoreError(503, "storage_integrity", "Stored operation receipt failed verification")
        return WriteReceipt(snapshot, row["etag"], row["status"], replayed=True)

    def _accepted(
        self,
        request: CommercialAssessmentRequest,
        *,
        case_id: str,
        revision: int,
        parent_revision: int | None,
        event_fields: JsonObject,
    ) -> CaseSnapshot:
        try:
            assessment = self.assessment_operation(request, self.policy_provider()).model_dump(mode="json")
        except (ValueError, OverflowError, RecursionError) as exc:
            raise CaseStoreError(
                422, "assessment_invalid", "Input cannot produce a finite accepted assessment"
            ) from exc
        run_id, timestamp = str(uuid4()), datetime.now(UTC).isoformat(timespec="microseconds")
        event = CaseEvent.model_validate(
            {
                **event_fields,
                "case_id": case_id,
                "revision": revision,
                "run_id": run_id,
                "recorded_at": timestamp,
                "actor": self.actor,
            }
        )
        data = dict(
            storage_serialization_version=STORAGE_VERSION,
            case_id=case_id,
            revision=revision,
            parent_revision=parent_revision,
            run_id=run_id,
            recorded_at=timestamp,
            normalized_input=request.model_dump(mode="json"),
            assessment=assessment,
            event=event.model_dump(mode="json"),
            recording=self.recording.model_dump(mode="json"),
        )
        data["input_hash"] = _hash(data["normalized_input"])
        return CaseSnapshot.model_validate({**data, "payload_hash": _hash(data)})

    @staticmethod
    def _insert(
        connection: Connection, owner_id: str, snapshot: CaseSnapshot, operation_id: str, command: JsonObject
    ) -> None:
        connection.execute(
            """INSERT INTO runs (owner_id,run_id,case_id,revision,assessment_json,recording_json,payload_hash)
            VALUES (%s,%s,%s,%s,%s,%s,%s)""",
            (
                owner_id,
                snapshot.run_id,
                snapshot.case_id,
                snapshot.revision,
                _canonical(snapshot.assessment),
                _canonical(snapshot.recording.model_dump(mode="json")),
                snapshot.payload_hash,
            ),
        )
        connection.execute(
            """INSERT INTO revisions
            (owner_id,case_id,revision,parent_revision,run_id,recorded_at,input_json,input_hash)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                owner_id,
                snapshot.case_id,
                snapshot.revision,
                snapshot.parent_revision,
                snapshot.run_id,
                snapshot.recorded_at,
                _canonical(snapshot.normalized_input),
                snapshot.input_hash,
            ),
        )
        connection.execute(
            "INSERT INTO events (owner_id,case_id,revision,run_id,event_json) VALUES (%s,%s,%s,%s,%s)",
            (
                owner_id,
                snapshot.case_id,
                snapshot.revision,
                snapshot.run_id,
                _canonical(snapshot.event.model_dump(mode="json")),
            ),
        )
        connection.execute(
            """INSERT INTO successful_operations
            (owner_id,operation_id,command_json,command_hash,case_id,revision,run_id,status,etag,receipt_json)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
            (
                owner_id,
                operation_id,
                _canonical(command),
                _hash(command),
                snapshot.case_id,
                snapshot.revision,
                snapshot.run_id,
                201,
                etag_for(snapshot),
                serialize_snapshot(snapshot),
            ),
        )

    def create(self, command: CaseCreate, operation_id: str) -> WriteReceipt:
        operation_id = require_uuid(operation_id, "Idempotency-Key")
        command_data: JsonObject = {"action": "create", "command": command.model_dump(mode="json")}
        with self._db(write=True) as connection:
            self._serialize_operation(connection, self.owner_id, operation_id)
            retried = self._retry(
                connection, self.owner_id, operation_id, _hash(command_data), command_data=command_data
            )
            if retried:
                return retried
            case_id = str(uuid4())
            snapshot = self._accepted(
                command.input,
                case_id=case_id,
                revision=1,
                parent_revision=None,
                event_fields=dict(
                    kind="creation",
                    field_path=None,
                    before=None,
                    after=None,
                    rationale=command.rationale,
                    context=EventContext(
                        basis="case_creation", assessment_as_of=command.input.assessment_as_of.isoformat()
                    ).model_dump(mode="json"),
                ),
            )
            connection.execute(
                """INSERT INTO cases (owner_id,case_id,created_at,head_revision,head_run_id,borrower_name,recorded_at)
                VALUES (%s,%s,%s,%s,%s,%s,%s)""",
                (
                    self.owner_id,
                    case_id,
                    snapshot.recorded_at,
                    1,
                    snapshot.run_id,
                    snapshot.normalized_input["borrower_name"],
                    snapshot.recorded_at,
                ),
            )
            self._insert(connection, self.owner_id, snapshot, operation_id, command_data)
            return WriteReceipt(snapshot, etag_for(snapshot))

    @staticmethod
    def _normalized_command(recorded: JsonObject) -> JsonObject:
        """Compare an archived retry semantically without rewriting its receipt."""
        try:
            command = json_object(recorded["command"])
            if recorded["action"] == "create":
                normalized = CaseCreate.model_validate_json(_canonical(command)).model_dump(mode="json")
            else:
                edit = CaseEdit.model_validate_json(_canonical(command))
                normalized = edit.model_dump(mode="json")
                if edit.field_path != "/proposed_loan/term_months":
                    normalized["new_value"] = decimal_text(as_decimal(edit.new_value))
            return {**recorded, "command": normalized}
        except (ValueError, KeyError, TypeError) as exc:
            raise CaseStoreError(503, "storage_integrity", "Stored operation cannot be interpreted") from exc

    @staticmethod
    def _edit_data(
        base: CaseSnapshot, field_path: str, new_value: JsonValue, rationale: str
    ) -> tuple[JsonObject, JsonObject]:
        """Apply an allowed data edit without interpreting a calculation version."""
        data = _decode(_canonical(base.normalized_input))
        parts = field_path.split("/")[1:]
        context: JsonObject = {"basis": "current_assumptions", "assessment_as_of": data["assessment_as_of"]}
        unit = "USD dollars"
        if not field_path.startswith("/") or len(parts) not in (2, 3) or any(not part for part in parts):
            raise CaseStoreError(422, "invalid_edit_path", "Unsupported numeric input path")
        group, field = parts[0], parts[-1]
        if group in ("years", "guarantors") and len(parts) == 3:
            allowed = ANNUAL_FIELDS if group == "years" else EDIT_FIELDS[group]
            if not re.fullmatch(r"0|[1-9][0-9]{0,8}", parts[1]) or field not in allowed:
                raise CaseStoreError(422, "invalid_edit_path", "Unsupported numeric input path")
            index = int(parts[1])
            rows = json_array(data[group])
            if index >= len(rows):
                raise CaseStoreError(
                    422, "invalid_edit_path", "Input index does not exist in the base revision"
                )
            target = json_object(rows[index])
            if group == "years":
                context.update(
                    basis="annual_financials",
                    period_start=target["period_start"],
                    period_end=target["period_end"],
                )
            else:
                context.update(guarantor_index=index, guarantor_name=target["name"])
        elif (
            group in ("existing_debt", "proposed_loan", "working_capital")
            and len(parts) == 2
            and field in EDIT_FIELDS[group]
        ):
            target = json_object(data[group])
            if group == "working_capital":
                context.update(
                    basis="working_capital",
                    period_start=target["period_start"],
                    period_end=target["period_end"],
                )
        else:
            raise CaseStoreError(422, "invalid_edit_path", "Unsupported numeric input path")
        if field in ("annual_rate", "ownership_percentage"):
            unit = "decimal fraction"
        elif field == "term_months":
            unit = "months"
            json_integer(new_value)
        before = target[field]
        if as_decimal(before) == as_decimal(new_value):
            raise CaseStoreError(422, "unchanged_edit", "Edit must change the selected input")
        target[field] = new_value
        context["unit"] = unit
        return data, {
            "kind": "edit",
            "field_path": field_path,
            "before": before,
            "after": new_value,
            "rationale": rationale,
            "context": EventContext.model_validate(context).model_dump(mode="json"),
        }

    @staticmethod
    def _apply_edit(base: CaseSnapshot, command: CaseEdit) -> tuple[CommercialAssessmentRequest, JsonObject]:
        if base.normalized_input.get("schema_version") != ASSESSMENT_SCHEMA_VERSION:
            raise CaseStoreError(
                409,
                "baseline_unsupported",
                "Archived numeric assessments are read-only; create a new versioned assessment",
            )
        value: JsonValue = (
            command.new_value
            if command.field_path == "/proposed_loan/term_months" and type(command.new_value) is int
            else decimal_text(as_decimal(command.new_value))
        )
        data, event = CaseStore._edit_data(base, command.field_path, value, command.rationale)
        try:
            request = CommercialAssessmentRequest.model_validate_json(_canonical(data))
        except ValidationError as exc:
            # Pointers address the case input, the same namespace as the command's field_path.
            raise CaseStoreError(
                422,
                "invalid_edit_value",
                "Edit violates the dated assessment contract",
                errors=validation_field_errors(exc, data),
            ) from exc
        except (ValueError, OverflowError, RecursionError) as exc:
            raise CaseStoreError(
                422, "invalid_edit_value", "Edit violates the dated assessment contract"
            ) from exc
        return request, event

    def edit(
        self, case_id: str, command: CaseEdit, expected_etag: str | None, operation_id: str
    ) -> WriteReceipt:
        case_id = require_uuid(case_id)
        expected_etag = require_etag(expected_etag)
        operation_id = require_uuid(operation_id, "Idempotency-Key")
        normalized_command = command.model_dump(mode="json")
        if command.field_path != "/proposed_loan/term_months":
            normalized_command["new_value"] = decimal_text(as_decimal(command.new_value))
        command_data: JsonObject = dict(
            action="edit", case_id=case_id, expected_etag=expected_etag, command=normalized_command
        )
        with self._db(write=True) as connection:
            self._serialize_operation(connection, self.owner_id, operation_id)
            retried = self._retry(
                connection, self.owner_id, operation_id, _hash(command_data), command_data=command_data
            )
            if retried:
                return retried
            # Concurrent edits of one case queue here; the loser then sees a stale ETag.
            connection.execute(
                "SELECT 1 FROM cases WHERE owner_id=%s AND case_id=%s FOR UPDATE", (self.owner_id, case_id)
            )
            base = self._snapshot(connection, self.owner_id, case_id)
            if expected_etag != etag_for(base):
                raise CaseStoreError(
                    412, "stale_revision", "Case changed; read the current revision before editing"
                )
            request, event_fields = self._apply_edit(base, command)
            snapshot = self._accepted(
                request,
                case_id=case_id,
                revision=base.revision + 1,
                parent_revision=base.revision,
                event_fields=event_fields,
            )
            self._insert(connection, self.owner_id, snapshot, operation_id, command_data)
            changed = connection.execute(
                """UPDATE cases SET head_revision=%s,head_run_id=%s,recorded_at=%s
                WHERE owner_id=%s AND case_id=%s AND head_revision=%s""",
                (snapshot.revision, snapshot.run_id, snapshot.recorded_at, self.owner_id, case_id, base.revision),
            )
            if changed.rowcount != 1:
                raise CaseStoreError(412, "stale_revision", "Case changed before commit")
            return WriteReceipt(snapshot, etag_for(snapshot))

    @staticmethod
    def _page_limit(limit: int) -> None:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise CaseStoreError(400, "invalid_limit", "Page limit must be an integer from 1 to 100")

    @staticmethod
    def _cursor(data: JsonObject) -> str:
        return base64.urlsafe_b64encode(_canonical(data).encode()).decode().rstrip("=")

    @staticmethod
    def _read_cursor(
        cursor: str, kind: Literal["cases", "revisions"], case_id: str | None = None
    ) -> JsonObject:
        try:
            if (
                not isinstance(cursor, str)
                or not 1 <= len(cursor) <= 512
                or not re.fullmatch(r"[A-Za-z0-9_-]+", cursor)
            ):
                raise ValueError()
            data = _decode(
                base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True).decode()
            )
            expected = (
                {"kind", "version", "created_at", "case_id"}
                if kind == "cases"
                else {"kind", "version", "case_id", "revision"}
            )
            if (
                data.keys() != expected
                or data["kind"] != kind
                or type(data["version"]) is not int
                or data["version"] != 1
            ):
                raise ValueError()
            require_uuid(json_string(data["case_id"]))
            if kind == "cases":
                stamp = datetime.fromisoformat(json_string(data["created_at"]))
                if stamp.tzinfo is None:
                    raise ValueError()
            elif (
                data["case_id"] != case_id
                or type(data["revision"]) is not int
                or not 1 <= json_integer(data["revision"]) <= 2**63 - 1
            ):
                raise ValueError()
            return data
        except (ValueError, TypeError, KeyError, AttributeError, CaseStoreError, RecursionError) as exc:
            raise CaseStoreError(400, "invalid_cursor", "Invalid cursor for this listing") from exc

    @classmethod
    def _read_listing_cursor(cls, cursor: str, query: CaseQuery) -> JsonObject:
        """A filtered or re-sorted listing resumes only the query whose identity its cursor binds."""
        try:
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", cursor):
                raise ValueError()
            data = _decode(base64.b64decode(cursor + "=" * (-len(cursor) % 4), altchars=b"-_", validate=True).decode())
            if (
                data.keys() != {"kind", "version", "sort", "filters", "key", "case_id"}
                or data["kind"] != "cases"
                or type(data["version"]) is not int
                or data["version"] != 2
                or cls._cursor(data) != cursor
            ):
                raise ValueError()
            require_uuid(json_string(data["case_id"]))
            if datetime.fromisoformat(json_string(data["key"])).tzinfo is None:
                raise ValueError()
        except (ValueError, TypeError, KeyError, AttributeError, CaseStoreError, RecursionError) as exc:
            raise CaseStoreError(400, "invalid_cursor", "Invalid cursor for this listing") from exc
        if data["sort"] != query.sort or data["filters"] != query.binding():
            raise CaseStoreError(
                400, "invalid_cursor", "Cursor does not match this listing's search, filter or sort"
            )
        return data

    @staticmethod
    def _summary(row: Row) -> CaseSummary:
        values = {key: row[key] for key in ("case_id", "borrower_name", "created_at", "revision", "run_id", "recorded_at")}
        supported = (row["a_schema"], row["a_calculation"], row["a_serialization"]) == SUPPORTED_DEFINITION
        try:
            if supported and (row["a_dscr_type"] not in ("string", "null") or row["a_amount_type"] != "string"):
                raise ValueError("Stored summary values must be decimal strings")
            return CaseSummary.model_validate(
                {
                    **values,
                    "definition_supported": supported,
                    "outcome": row["a_outcome"] if supported else None,
                    "dscr": row["a_dscr"] if supported else None,
                    "requested_amount": row["a_amount"] if supported else None,
                    "assessment_as_of": row["a_as_of"] if supported else None,
                }
            )
        except (ValueError, TypeError) as exc:
            raise CaseStoreError(503, "storage_integrity", "Stored case summary failed verification") from exc

    def list_cases(self, limit: int = 25, after: str | None = None, query: CaseQuery | None = None) -> CasePage:
        self._page_limit(limit)
        query = query or CaseQuery()
        key = "created_at" if query.sort == "created" else "recorded_at"
        clauses: list[str] = ["c.owner_id=%s"]
        parameters: list[str | int] = [self.owner_id]
        if after is not None:
            if query.legacy:
                cursor = self._read_cursor(after, "cases")
                parameters += [json_string(cursor["created_at"]), json_string(cursor["case_id"])]
            else:
                cursor = self._read_listing_cursor(after, query)
                parameters += [json_string(cursor["key"]), json_string(cursor["case_id"])]
            clauses.append(f"(c.{key},c.case_id)<(%s,%s)")
        if query.q is not None:
            # ILIKE folds case beyond ASCII, unlike the earlier SQLite LIKE.
            clauses.append("c.borrower_name ILIKE %s ESCAPE '\\'")
            parameters.append(_like_pattern(query.q))
        if query.outcome is not None:
            clauses.append(f"{SUPPORTED_RUN} AND j.a #>> '{{decision,outcome}}'=%s")
            parameters += [*SUPPORTED_DEFINITION, query.outcome]
        where = "WHERE " + " AND ".join(clauses)
        with self._db() as connection:
            rows = connection.execute(
                f"""SELECT {SUMMARY_COLUMNS} FROM cases c
                JOIN runs r ON r.run_id=c.head_run_id AND r.owner_id=c.owner_id
                CROSS JOIN LATERAL (SELECT r.assessment_json::jsonb AS a) j {where}
                ORDER BY c.{key} DESC,c.case_id DESC LIMIT %s""",
                [*parameters, limit + 1],
            ).fetchall()
            items = [self._summary(row) for row in rows[:limit]]
            next_cursor = None
            if len(rows) > limit:
                last = items[-1]
                next_cursor = self._cursor(
                    dict(kind="cases", version=1, created_at=last.created_at, case_id=last.case_id)
                    if query.legacy
                    else dict(
                        kind="cases",
                        version=2,
                        sort=query.sort,
                        filters=query.binding(),
                        key=last.created_at if query.sort == "created" else last.recorded_at,
                        case_id=last.case_id,
                    )
                )
            return CasePage(items=items, next_cursor=next_cursor)

    def list_revisions(self, case_id: str, limit: int = 25, after: str | None = None) -> RevisionPage:
        case_id = require_uuid(case_id)
        self._page_limit(limit)
        cursor = self._read_cursor(after, "revisions", case_id) if after is not None else None
        with self._db() as connection:
            if (
                connection.execute(
                    "SELECT 1 FROM cases WHERE owner_id=%s AND case_id=%s", (self.owner_id, case_id)
                ).fetchone()
                is None
            ):
                raise CaseStoreError(404, "case_not_found", "Case not found")
            bound = cursor["revision"] if cursor else 2**63 - 1
            rows = connection.execute(
                """SELECT revision FROM revisions WHERE owner_id=%s AND case_id=%s AND revision<%s
                ORDER BY revision DESC LIMIT %s""",
                (self.owner_id, case_id, bound, limit + 1),
            ).fetchall()
            items = []
            for row in rows[:limit]:
                snapshot = self._snapshot(connection, self.owner_id, case_id, row["revision"])
                items.append(
                    RevisionSummary(
                        case_id=case_id,
                        revision=snapshot.revision,
                        parent_revision=snapshot.parent_revision,
                        run_id=snapshot.run_id,
                        recorded_at=snapshot.recorded_at,
                        rationale=snapshot.event.rationale,
                    )
                )
            next_cursor = (
                self._cursor(dict(kind="revisions", version=1, case_id=case_id, revision=items[-1].revision))
                if len(rows) > limit
                else None
            )
            return RevisionPage(items=items, next_cursor=next_cursor)

    def replay(self, case_id: str, revision: int) -> ReplayResult:
        return replay_snapshot(self.get(case_id, revision), self.assessment_operation)

    def retain_comparison(
        self, case_id: str, revision: int, command: ComparisonCreate, operation_id: str
    ) -> ComparisonReceipt:
        from .comparison_storage import retain

        case_id = require_uuid(case_id)
        if type(revision) is not int or not 1 <= revision <= 2**63 - 1:
            raise CaseStoreError(400, "invalid_revision", "Revision must be a supported positive integer")
        operation_id = require_uuid(operation_id, "Idempotency-Key")
        with self._db(write=True) as connection:
            self._serialize_operation(connection, self.owner_id, operation_id)
            return retain(self, connection, case_id, revision, command, operation_id)

    def get_comparison(self, case_id: str, comparison_id: str) -> ComparisonRecord:
        from .comparison_storage import get

        case_id = require_uuid(case_id)
        comparison_id = require_uuid(comparison_id, "Comparison ID")
        with self._db() as connection:
            return get(connection, self.owner_id, case_id, comparison_id)

    def list_comparisons(self, case_id: str, limit: int = 25, after: str | None = None) -> ComparisonPage:
        from .comparison_storage import list_page

        case_id = require_uuid(case_id)
        self._page_limit(limit)
        with self._db() as connection:
            return list_page(self, connection, case_id, limit, after)

    def verify(self) -> dict[str, int]:
        """Re-derive this owner's whole history: hashes, links, receipts and every edit."""
        with self._db() as connection:
            return self._verify(connection, self.owner_id)

    def _verify(self, connection: Connection, owner_id: str) -> dict[str, int]:
        cases = connection.execute(
            "SELECT case_id,head_run_id,borrower_name,recorded_at,created_at FROM cases WHERE owner_id=%s",
            (owner_id,),
        ).fetchall()
        revisions = connection.execute(
            "SELECT case_id,revision FROM revisions WHERE owner_id=%s ORDER BY case_id,revision", (owner_id,)
        ).fetchall()
        totals = {
            table: _count(connection, f"SELECT count(*) AS n FROM {table} WHERE owner_id=%s", (owner_id,))
            for table in ("revisions", "runs", "events", "successful_operations")
        }
        if len(set(totals.values())) != 1:
            raise CaseStoreError(
                503, "storage_integrity", "Each revision must have one run, event, and receipt"
            )
        for row in revisions:
            snapshot = self._snapshot(connection, owner_id, row["case_id"], row["revision"])
            op = connection.execute(
                """SELECT operation_id,command_json,command_hash FROM successful_operations
                WHERE owner_id=%s AND case_id=%s AND revision=%s""",
                (owner_id, row["case_id"], row["revision"]),
            ).fetchone()
            if op is None:
                raise CaseStoreError(503, "storage_integrity", "Missing successful operation")
            require_uuid(op["operation_id"], "Stored operation ID")
            self._retry(connection, owner_id, op["operation_id"], op["command_hash"])
            command = _decode(op["command_json"])
            if snapshot.revision == 1:
                valid = (
                    command
                    == {
                        "action": "create",
                        "command": {
                            "input": snapshot.normalized_input,
                            "rationale": snapshot.event.rationale,
                        },
                    }
                    and snapshot.event.kind == "creation"
                    and snapshot.event.field_path is None
                    and snapshot.event.before is None
                    and snapshot.event.after is None
                )
            else:
                parent = self._snapshot(connection, owner_id, snapshot.case_id, snapshot.parent_revision)
                try:
                    stored_edit = json_object(command["command"])
                    CaseEdit.model_validate_json(_canonical(stored_edit))
                    edited, event = self._edit_data(
                        parent,
                        json_string(stored_edit["field_path"]),
                        stored_edit["new_value"],
                        json_string(stored_edit["rationale"]),
                    )
                    expected = {
                        "action": "edit",
                        "case_id": snapshot.case_id,
                        "expected_etag": etag_for(parent),
                        "command": command["command"],
                    }
                    actual_event = snapshot.event.model_dump(mode="json")
                    valid = (
                        command == expected
                        and edited == snapshot.normalized_input
                        and all(
                            actual_event[key]
                            == (value.model_dump(mode="json") if isinstance(value, EventContext) else value)
                            for key, value in event.items()
                        )
                    )
                except (ValueError, KeyError, TypeError, CaseStoreError):
                    valid = False
            if not valid:
                raise CaseStoreError(
                    503, "storage_integrity", "Stored command/event does not explain its revision"
                )
        for case in cases:
            head = self._snapshot(connection, owner_id, case["case_id"])
            count = _count(
                connection,
                "SELECT count(*) AS n FROM revisions WHERE owner_id=%s AND case_id=%s",
                (owner_id, case["case_id"]),
            )
            first = self._snapshot(connection, owner_id, case["case_id"], 1)
            if (
                count != head.revision
                or case["head_run_id"] != head.run_id
                or case["borrower_name"] != head.normalized_input["borrower_name"]
                or case["recorded_at"] != head.recorded_at
                or case["created_at"] != first.recorded_at
            ):
                raise CaseStoreError(
                    503, "storage_integrity", "Case head or revision sequence failed verification"
                )
        from .comparison_storage import verify

        totals.update(verify(connection, owner_id))
        return {"schema_version": SCHEMA_VERSION, "cases": len(cases), **totals}
