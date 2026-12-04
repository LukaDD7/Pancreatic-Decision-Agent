"""v1.2 adapter for the frozen CP normalization package; no clinical classifier.

The package owns vocabulary, instance validation and study-scope resolution.
This adapter owns exact quote handles, identities and runtime provenance.
"""

from __future__ import annotations

from copy import deepcopy
from functools import lru_cache
import hashlib
import importlib.util
from pathlib import Path
from typing import Literal

from pydantic import Field

from . import NORMALIZATION_PROTOCOL, NORMALIZATION_SCHEMA
from .binding import BindingError
from .runtime import ConstructionInput, Opportunity, digest, identity
from .semantic import Citation, CPAdjudication, SemanticModel, Trigger

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = ROOT / "configs/pdac_cp_normalization/v0.1"
FROZEN_COMMIT = "d58fa64ae133ef8fa4b4a9c88375586913c52e88"
CPDisposition = CPAdjudication.model_fields["semantic_disposition"].annotation
CPOpportunityTest = CPAdjudication.model_fields["opportunity_test"].annotation


@lru_cache(maxsize=1)
def package_validator():
    spec = importlib.util.spec_from_file_location(
        "pdac_frozen_cp_normalization", PACKAGE / "validate_contract_assets.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.validate_package()
    return module


class NormalizationRegistry:
    """One registry/profile authority, loaded from the audited assets unchanged."""

    normalization = True
    version = NORMALIZATION_SCHEMA
    protocol_version = NORMALIZATION_PROTOCOL
    skill_prefix = "episode-protocol-v12-"
    skills_root = (
        ROOT
        / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1.2"
    )

    def __init__(self, *, profile_path=None):
        self.validator = package_validator()
        self.document = self.validator.load_json(
            PACKAGE / "decision_question_registry.json"
        )
        self.phases = self.validator.load_json(PACKAGE / "clinical_phase_registry.json")
        profile_path = (
            Path(profile_path)
            if profile_path
            else PACKAGE / "research_scope_profile_pdac_curative_resection_v0.1.1.json"
        )
        self.profile = self.validator.load_json(profile_path)
        roles = set(self.profile["roles"])
        used = (
            set(self.profile["question_defaults"].values())
            | {r["resolved_role"] for r in self.profile["conditional_rules"]}
            | {self.profile["primary_candidate_guard"]["otherwise"]}
        )
        if not used <= roles or not self.profile.get("version"):
            raise ValueError("EP12-N01: invalid versioned Scope Profile")
        self.schema = self.validator.load_json(
            PACKAGE / "cp_normalization_output.schema.json"
        )
        self.prompt = (PACKAGE / "cp_normalization_prompt.txt").read_text()
        self.asset_hashes = {
            p.name: hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(PACKAGE.iterdir())
            if p.is_file()
        }
        self.sha256 = digest(self.asset_hashes)
        self.profile_sha256 = hashlib.sha256(profile_path.read_bytes()).hexdigest()
        self.rule_ids = set()  # v1.1 guideline rule IDs are not DQ IDs.
        self.source_receipts = self.validator.load_json(
            PACKAGE / "source_registry.json"
        )["sources"]

    def model_rules(self):
        # Study-purpose roles cannot prime normalization or CP independence.
        return {
            "questions": [
                {k: v for k, v in q.items() if k != "default_current_study_role"}
                for q in self.document["questions"]
            ],
            "phases": self.phases["phases"],
            "instructions": "Normalize the represented question. Domain and study scope are derived by software; no CP, Episode or temporal decision is made here.",
        }

    def model_prompt(self):
        # Only the transport envelope changes; the frozen item contract does not.
        return self.prompt.replace(
            "TASK Return exactly one JSON object conforming to",
            "TASK For each supplied candidate return one item conforming to",
        ).replace(
            "OUTPUT Strict JSON only. No markdown or commentary.",
            'OUTPUT Strict JSON: {"final": {"items": [one normalization object per supplied candidate]}}. No markdown or commentary.',
        )

    def scope(self, unit, *, related_questions=()):
        return {
            "role": self.validator.resolve_scope_role(
                unit, self.profile, related_question_ids=related_questions
            ),
            "profile_id": self.profile["profile_id"],
            "profile_version": self.profile["version"],
            "profile_sha256": self.profile_sha256,
            "profile_status": self.profile["status"],
            "effect": "STUDY_PURPOSE_ONLY_NO_CANDIDATE_OR_EPISODE_GATE",
        }


class CPNormalization:
    """Existing stage adapter API backed by the canonical JSON Schema."""

    def __init__(self, value):
        self.value = deepcopy(value)

    @classmethod
    def model_json_schema(cls):
        return package_validator().load_json(
            PACKAGE / "cp_normalization_output.schema.json"
        )

    @classmethod
    def model_validate(cls, value):
        # Request-specific entitlement is checked separately, per parent.
        package_validator().validate_instance(
            value,
            supplied_evidence_handles=value.get("evidence_refs", [])
            if isinstance(value, dict)
            else [],
        )
        return cls(value)

    def model_dump(self, **kwargs):
        return deepcopy(self.value)


class CPAdjudicationV12(SemanticModel):
    """CP independence plus the opportunity's acquisition position, not DQ taxonomy."""

    candidate_handle: str
    semantic_disposition: CPDisposition
    cp_origin: CPAdjudication.model_fields["cp_origin"].annotation = "UNRESOLVED"
    decision_question: str | None = None
    problem_track: str | None = None
    trigger: Trigger = Field(default_factory=Trigger)
    opportunity_test: CPOpportunityTest
    opportunity_type: Literal[
        "BEFORE_ACQUISITION",
        "AFTER_EVIDENCE_ARRIVAL",
        "MANAGEMENT_REASSESSMENT",
        "UNKNOWN",
    ] = "UNKNOWN"
    preacquisition_basis_status: Literal[
        "SUPPORTED", "UNRESOLVED", "NOT_APPLICABLE"
    ] = "UNRESOLVED"
    evidence_change_status: CPAdjudication.model_fields[
        "evidence_change_status"
    ].annotation = "UNKNOWN"
    management_change_status: CPAdjudication.model_fields[
        "management_change_status"
    ].annotation = "UNKNOWN"
    related_candidate_handle: str | None = None
    comparator_candidate_handle: str | None = None
    citations: list[Citation] = Field(default_factory=list)
    reason: str = Field(min_length=1)
    uncertainties: list[str] = Field(default_factory=list)


class ConstructionInputV12(ConstructionInput):
    schema_version: Literal[NORMALIZATION_SCHEMA] = NORMALIZATION_SCHEMA
    protocol_version: Literal[NORMALIZATION_PROTOCOL] = NORMALIZATION_PROTOCOL
    # Additional exact quotes explicitly bound within each Discovery parent.
    normalization_evidence: dict[str, list[Citation]] = Field(default_factory=dict)
    enable_transition_analysis: bool = False


class NormalizedOpportunity(Opportunity):
    normalization: dict | None = None
    normalization_provenance: dict = Field(default_factory=dict)
    domain_id: str | None = None
    research_scope: dict = Field(default_factory=dict)
    preacquisition_basis_status: str = "UNRESOLVED"
    adjudication: CPAdjudicationV12 | None = None


class NormalizationEvidence:
    """Exact quote catalogue scoped to the discovered parent, never a clinical split."""

    def __init__(self, events, binding, additional=None):
        self.binding = binding
        self.events = {e.candidate_handle: e for e in events}
        self.public = {h: f"E{i:04d}" for i, h in enumerate(self.events, 1)}
        self.anchors = {h: list(e.anchors) for h, e in self.events.items()}
        for h, citations in (additional or {}).items():
            for citation in citations:
                self.add(
                    h,
                    Citation.model_validate(citation)
                    if isinstance(citation, dict)
                    else citation,
                )

    def add(self, parent, citation):
        if parent not in self.events:
            raise BindingError("EP12-N02: evidence parent unknown")
        anchor = self.binding.bind_many([citation])[0]
        if not any(
            a.source_id == anchor.source_id
            and a.source_version == anchor.source_version
            and a.start <= anchor.start
            and anchor.end <= a.end
            for a in self.events[parent].anchors
        ):
            raise BindingError("EP12-N03: quote outside supplied candidate evidence")
        if anchor.anchor_id not in {a.anchor_id for a in self.anchors[parent]}:
            self.anchors[parent].append(anchor)
        return next(
            ref
            for ref, a in self.refs(parent).items()
            if a.anchor_id == anchor.anchor_id
        )

    def refs(self, parent):
        return {
            f"{self.public[parent]}-Q{i:04d}": a
            for i, a in enumerate(self.anchors[parent], 1)
        }

    def validate(self, row):
        parent = row.get("candidate_handle")
        if parent not in self.events or self.events[parent].semantic.scope == "NO":
            raise BindingError(
                "EP12-N02: normalization parent outside environment request"
            )
        package_validator().validate_instance(
            row,
            supplied_candidate_handles=[parent],
            supplied_evidence_handles=self.refs(parent),
        )

    def inputs(self, *, initial_only=False):
        return [
            {
                "candidate_handle": h,
                "discovery_statement": e.semantic.model_dump(mode="json"),
                "evidence": [
                    {
                        "evidence_ref": ref,
                        **self.binding.cite_anchor(
                            a.model_dump(mode="json")
                        ).model_dump(mode="json"),
                    }
                    for ref, a in self.refs(h).items()
                    if not initial_only or a in e.anchors
                ],
            }
            for h, e in self.events.items()
            if e.semantic.scope != "NO"
        ]


def normalize_candidates(events, rows, binding, registry, issues, additional=None):
    catalog = NormalizationEvidence(events, binding, additional)
    by_parent = {}
    for raw in rows:
        try:
            row = CPNormalization.model_validate(raw).model_dump()
            catalog.validate(row)
            by_parent[row["candidate_handle"]] = row
        except (ValueError, BindingError) as exc:
            issues.append(
                {"stage": "domain-projection", "code": str(exc), "retained_raw": raw}
            )
    candidates = []
    for event in events:
        if event.semantic.scope == "NO":
            continue
        row = by_parent.get(event.candidate_handle)
        split = bool(row and row.get("split_proposal"))
        components = row["split_proposal"]["components"] if split else [None]
        for component in components:
            unit = deepcopy(row)
            if split:
                unit.pop("split_proposal")
                unit.update(
                    component,
                    secondary_question_ids=[],
                    unitization_recommendation="ONE_CANDIDATE",
                )
            refs = unit["evidence_refs"] if unit else []
            anchors = (
                [catalog.refs(event.candidate_handle)[r] for r in refs]
                if unit
                else event.anchors
            )
            question = unit["primary_question_id"] if unit else None
            # Position, role, scope version and rationale never allocate identity.
            key = identity(
                "opportunity-v12",
                binding.patient_id,
                event.event_id,
                question,
                sorted(a.anchor_id for a in anchors),
            )
            related = (
                set([row["primary_question_id"], *row["secondary_question_ids"]])
                - {question}
                if row
                else set()
            )
            domain = registry.validator.derive_domain_id(question, registry.document)
            scope = (
                registry.scope(unit, related_questions=related)
                if unit
                else {
                    "role": "REVIEW_REQUIRED",
                    "effect": "NORMALIZATION_MISSING_OR_REJECTED",
                }
            )
            candidates.append(
                NormalizedOpportunity(
                    checkpoint_id=identity("cp", key),
                    candidate_handle=key,
                    patient_id=binding.patient_id,
                    opportunity_type="UNKNOWN",
                    cp_origin="UNRESOLVED",
                    clinical_phase=unit["clinical_phase_id"] if unit else "UNKNOWN",
                    decision_domain=domain or "UNKNOWN",
                    decision_question=None,
                    trigger=Trigger(),
                    event_handles=[event.candidate_handle],
                    anchors=anchors,
                    rule_ids=[],
                    projection_status="NORMALIZED_ENVIRONMENT_CANDIDATE"
                    if unit
                    else "REVIEW_REQUIRED",
                    uncertainties=list(event.semantic.uncertainties)
                    + ([] if unit else ["MISSING_CP_NORMALIZATION"]),
                    required_source_ids=sorted({a.source_id for a in anchors}),
                    normalization=unit,
                    domain_id=domain,
                    research_scope=scope,
                    normalization_provenance={
                        "parent_event_handle": event.candidate_handle,
                        "source_unitization": row["unitization_recommendation"]
                        if row
                        else None,
                        "split_component": component,
                        "component_metadata_basis": "PARENT_CLASSIFICATION_INHERITED_NOT_REJUDGED"
                        if split
                        else "DIRECT_NORMALIZATION",
                        "scoped_anchor_ids": [a.anchor_id for a in anchors],
                        "package_commit": FROZEN_COMMIT,
                        "package_version": "0.1.1",
                        "registry_sha256": registry.sha256,
                    },
                )
            )
    return sorted(candidates, key=lambda c: c.candidate_handle), catalog
