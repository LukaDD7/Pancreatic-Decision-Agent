"""Engineering-only records: never serialize these as a model's task input."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_serializer, model_validator

from . import PROTOCOL_VERSION, SCHEMA_VERSION
from .semantic import CPAdjudication, DiscoveryStatement, DiscoveryStatementV12, Trigger


def canonical(value: Any) -> str:
    if isinstance(value, BaseModel):
        value = value.model_dump(mode="json")
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    )


def digest(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def identity(prefix: str, *parts: Any) -> str:
    return prefix + "-" + digest(parts)[:24]


class RuntimeModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, allow_inf_nan=False)


class BoundAnchor(RuntimeModel):
    anchor_id: str
    patient_id: str
    source_id: str
    source_version: str
    source_sha256: str
    coordinate_unit: Literal["UNICODE_CODEPOINT"] = "UNICODE_CODEPOINT"
    start: int
    end: int
    exact_quote: str


class VerifiedTime(RuntimeModel):
    status: Literal["VERIFIED", "UNKNOWN", "REVIEW_REQUIRED"] = "UNKNOWN"
    value: str | None = None
    precision: Literal["SECOND", "MINUTE", "DAY", "MONTH", "UNKNOWN"] = "UNKNOWN"
    role: Literal["CLINICAL_AVAILABLE", "DECISION_BOUNDARY", "ACQUISITION"]
    verification_origin: Literal[
        "SYNTHETIC_CONTROL", "INDEPENDENT_SOURCE_REVIEW", "MISSING"
    ] = "MISSING"
    basis: str = "MISSING"
    supporting_source_ids: list[str] = Field(default_factory=list)
    supporting_anchors: list[BoundAnchor] = Field(default_factory=list)

    @model_validator(mode="after")
    def no_proxy(self):
        if self.status == "VERIFIED":
            if (
                self.value is None
                or self.precision not in {"SECOND", "MINUTE"}
                or self.verification_origin == "MISSING"
                or self.basis == "MISSING"
                or not self.supporting_source_ids
            ):
                raise ValueError(
                    "DEEP-B01: verified time needs independent basis and original precision"
                )
            parsed = datetime.fromisoformat(self.value)
            if parsed.tzinfo is None or "T" not in self.value:
                raise ValueError("DEEP-B01: timezone-aware instant required")
            if (
                self.verification_origin == "INDEPENDENT_SOURCE_REVIEW"
                and not self.supporting_anchors
            ):
                raise ValueError(
                    "DEEP-B01: independently verified real time needs exact source/version anchors"
                )
        return self


class SourceRecord(RuntimeModel):
    patient_id: str
    source_id: str
    source_version: str
    text: str
    source_type: str = "UNKNOWN"  # Legacy serialized field with ambiguous semantics.
    source_channel: str | None = None
    clinical_source_type: str | None = None
    source_title: str | None = None
    text_sha256: str | None = None
    authorized: bool = False
    authorization_basis: str = "MISSING"
    availability: VerifiedTime = Field(
        default_factory=lambda: VerifiedTime(role="CLINICAL_AVAILABLE")
    )
    clocks: list[dict] = Field(default_factory=list)
    file_handle: str | None = None

    def model_metadata(self, source_handle: str) -> dict:
        metadata = {
            "source_handle": source_handle,
            "clinical_source_type": self.clinical_source_type,
            "document_clock_hints": [
                {"label": clock.get("field_label"), "value": clock["parsed_value"], "role": clock.get("role")}
                for clock in self.clocks if clock.get("parsed_value")
            ][:4],
            "clock_meaning": "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY",
        }
        if self.source_title:
            metadata["source_title"] = self.source_title
        return metadata

    @model_validator(mode="after")
    def source_contract(self):
        if (
            self.text_sha256 is not None
            and self.text_sha256 != hashlib.sha256(self.text.encode()).hexdigest()
        ):
            raise ValueError("DEEP-B02: source body hash mismatch")
        if self.availability.role != "CLINICAL_AVAILABLE":
            raise ValueError("DEEP-B01: report/create/exam clock is not availability")
        if self.authorized and self.authorization_basis == "MISSING":
            raise ValueError("DEEP-B03: authorization basis required")
        return self


class Receipt(RuntimeModel):
    classification: Literal["ENGINEERING"] = "ENGINEERING"
    status: Literal["PASS", "FAIL", "REVIEW_REQUIRED"]
    issues: list[str] = Field(default_factory=list)


class BoundStatement(RuntimeModel):
    event_id: str
    candidate_handle: str
    semantic: DiscoveryStatement | DiscoveryStatementV12
    anchors: list[BoundAnchor]
    mechanical_receipt: Receipt
    input_occurrences: int = 1


class Opportunity(RuntimeModel):
    checkpoint_id: str
    candidate_handle: str
    patient_id: str
    opportunity_type: str
    cp_origin: str
    clinical_phase: str
    decision_domain: str
    decision_question: str | None
    trigger: Trigger
    event_handles: list[str]
    anchors: list[BoundAnchor]
    rule_ids: list[str]
    projection_status: str
    uncertainties: list[str]
    problem_track_id: str | None = None
    problem_track: str | None = None
    semantic_disposition: str = "UNRESOLVED"
    agent_semantic_status: str = "MISSING"
    adjudication: CPAdjudication | None = None
    semantic_review_status: str = "REVIEW_REQUIRED"
    rule_applications: list[dict] = Field(default_factory=list)
    evidence_change_status: str = "UNKNOWN"
    management_change_status: str = "UNKNOWN"
    boundary: VerifiedTime = Field(
        default_factory=lambda: VerifiedTime(role="DECISION_BOUNDARY")
    )
    required_source_ids: list[str] = Field(default_factory=list)
    mechanical_receipt: Receipt = Field(default_factory=lambda: Receipt(status="PASS"))
    independent_research_eligibility: Literal["NOT_GRANTED"] = "NOT_GRANTED"
    independent_clinical: Literal["MISSING"] = "MISSING"
    migration: list[dict] = Field(default_factory=list)

    @field_serializer("adjudication")
    def preserve_adjudication_presence(self, proposal):
        # Omitted revision fields inherit candidate values. Serializing defaults
        # would falsely turn inheritance into an explicit Agent revision.
        return proposal.model_dump(mode="json", exclude_unset=True) if proposal else None


class RecordedResponse(RuntimeModel):
    stage: Literal["source-inventory", "discovery", "domain-projection", "cp-adjudication", "episode-lifecycle", "transition", "temporal-eligibility", "research-material-projection"]
    response_text: str = Field(
        description="阶段数组；representation区分原始录制数组与适配后的Live条目，Gateway另存原始模型message.content文本。"
    )
    representation: Literal["RAW_RECORDED_ARRAY", "ADAPTER_NORMALIZED_STAGE_ITEMS"] = "RAW_RECORDED_ARRAY"
    source_calls: list[dict] = Field(default_factory=list)
    normalized_input_sha256: str | None = None
    origin: Literal["LIVE_MODEL", "RECORDED_AGENT", "SYNTHETIC", "HISTORICAL_IMPORT"]
    model: str = "MISSING"
    prompt_sha256: str = "MISSING"
    run_id: str = "MISSING"
    replaces_response_sha256: str | None = None
    target_handles: list[str] = Field(default_factory=list)


class LegacySeed(RuntimeModel):
    legacy_id: str
    opportunity_type: str
    cp_origin: str
    clinical_phase: str = "UNKNOWN"
    decision_question: str | None = None
    citations: list[dict] = Field(default_factory=list)
    historical_status: str = "MISSING"
    historical_reason: str = "MISSING"
    input_sha256: str


class ConstructionInput(RuntimeModel):
    schema_version: Literal[SCHEMA_VERSION] = SCHEMA_VERSION
    protocol_version: Literal[PROTOCOL_VERSION] = PROTOCOL_VERSION
    patient_alias: str = Field(pattern=r"^(SCALE-\d{2}|SYNTHETIC-[A-Za-z0-9_-]+)$")
    data_origin: Literal["SYNTHETIC", "HISTORICAL_REAL_CLINICAL"]
    sources: list[SourceRecord]
    responses: list[RecordedResponse] = Field(default_factory=list)
    clinical_context: list[dict] = Field(default_factory=list)
    legacy_seeds: list[LegacySeed] = Field(default_factory=list)
    legacy_containers: list[dict] = Field(default_factory=list)
    legacy_transitions: list[dict] = Field(default_factory=list)
    checkpoint_boundaries: dict[str, VerifiedTime] = Field(default_factory=dict)
    acquisition_boundaries: dict[str, VerifiedTime] = Field(default_factory=dict)
    input_provenance: list[dict] = Field(default_factory=list)

    @model_validator(mode="after")
    def patient_isolation(self):
        if any(source.patient_id != self.patient_alias for source in self.sources):
            raise ValueError("DEEP-B04: cross-patient source")
        if any(
            c.role != "DECISION_BOUNDARY" for c in self.checkpoint_boundaries.values()
        ):
            raise ValueError("DEEP-B01: decision boundary role mismatch")
        if any(c.role != "ACQUISITION" for c in self.acquisition_boundaries.values()):
            raise ValueError("DEEP-B01: acquisition boundary role mismatch")
        for clock in (
            [s.availability for s in self.sources]
            + list(self.checkpoint_boundaries.values())
            + list(self.acquisition_boundaries.values())
        ):
            if (
                self.data_origin != "SYNTHETIC"
                and clock.verification_origin == "SYNTHETIC_CONTROL"
            ):
                raise ValueError("DEEP-B05: synthetic time cannot certify real source")
        return self
