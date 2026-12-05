"""SCALE-01's append-only adjudication draft and independent source binding."""

import json
import os
import tempfile
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from pydantic import AwareDatetime, Field

from pancreatic_agent.episode_construction.binding import BindingError
from pancreatic_agent.episode_construction.normalization import NormalizationEvidence
from pancreatic_agent.episode_construction.runtime import (
    BoundAnchor,
    BoundStatement,
    RuntimeModel,
    digest,
    identity,
)
from pancreatic_agent.episode_construction.semantic import (
    Citation,
    DiscoveryStatementV12,
)

from .episode_overlay_preflight import (
    ALIAS,
    RUN_ID,
    PreflightError,
    read,
    read_bytes,
    require,
)

DRAFT_NAME = "pi_adjudication_overlay.v2.json"
ARCHIVE_NAME = "pi_adjudication_overlay.v1.json"
ARCHIVE_SHA256 = "f401baaa9fd13d4beab0871a7b03015bc6467e0976bd1ba2ce0c2f10872f2637"
BASELINE_KEYS = (
    "config_sha256", "source_scope_sha256", "source_delivery_sha256", "source_manifest_sha256",
    "discovery_snapshot_file_sha256", "discovery_snapshot_content_sha256", "authorization_file_sha256",
    "budget_sha256",
)
GROUP_IDS = ("E0028", "E0047", "E0111")
LEAD = "E0047"
CONSENT = "E0082"
NEW_CORE = "E0124"
PHASES = {
    "PREOPERATIVE": {"PH01", "PH02", "PH03", "PH04", "PH05", "PH06", "PH07"},
    "INTRAOPERATIVE": {"PH08"},
    "POSTOPERATIVE": {"PH09"},
}


def json_bytes(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n").encode()


def write_once(path, data):
    """Publish locally with an atomic link and no replacement, including on retry."""
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent) as temp:
        temp.write(data)
        temp.flush()
        os.fsync(temp.fileno())
        os.fchmod(temp.fileno(), 0o400)
        try:
            os.link(temp.name, path, follow_symlinks=False)
        except FileExistsError:
            require(not path.is_symlink() and read_bytes(path) == data, f"IMMUTABLE_FILE_CONFLICT:{path.name}")


def build_draft(state, archive_path):
    """Migrate the frozen local record without carrying its approval labels forward."""
    archive_bytes = read_bytes(archive_path)
    require(sha256(archive_bytes).hexdigest() == ARCHIVE_SHA256, "OVERLAY_V1_ARCHIVE_HASH")
    archived = json.loads(archive_bytes)
    require(archived["run_id"] == RUN_ID and archived["case_alias"] == ALIAS, "OVERLAY_V1_RUN_ID")
    baseline = {key: state.receipt[key] for key in BASELINE_KEYS}
    baseline["historical_artifact_manifest_sha256"] = digest(state.hashes)
    require(archived["baseline"] == baseline, "OVERLAY_V1_BASELINE")

    sma = deepcopy(archived["sma"])
    core = sma.pop("accepted_core")
    core["basis"] = "EXACT_UNIQUE_SOURCE_MATCH"
    sma["proposed_core"] = core
    group = deepcopy(archived["preoperative_candidate_cp"])
    group["status"] = "ONE_CANDIDATE_CP_PROPOSED"
    for member in group["evidence"]:
        member["clinical_role"] = member.pop("pi_role")
    payload = {
        "adjudication_version": "2",
        "run_id": RUN_ID,
        "case_alias": ALIAS,
        "preparation": {"actor": "AGENT", "status": "DRAFT_PREPARED"},
        "prior_local_overlay_file_sha256": ARCHIVE_SHA256,
        "baseline": baseline | {"historical_index_file_sha256": state.receipt["historical_index_file_sha256"]},
        "sma": sma,
        "preoperative_candidate_cp": group,
        "consent": archived["consent"],
        "safeguards": archived["safeguards"],
    }
    return payload | {"overlay_content_sha256": digest(payload)}


def source_reference(tools, handle):
    source = tools.source(handle)
    return {
        "source_handle": handle, "source_id": source.source_id, "source_version": source.source_version,
        "source_sha256": source.text_sha256, "source_channel": source.source_channel,
        "source_clocks": source.clocks, "availability": source.availability.model_dump(mode="json"),
    }


def positions(text, quote):
    offset = 0
    while (start := text.find(quote, offset)) != -1:
        yield [start, start + len(quote)]
        offset = start + 1


def bind_sma(state, overlay):
    sma = overlay["sma"]
    core, unresolved = sma["proposed_core"], sma["independent_unresolved_citation"]
    tools = state.source_tools
    source = tools.source("S0036")
    original = state.original[tuple(json.loads(source.source_id))]
    require(
        source.source_channel == original["channel"] == "ORIGINAL"
        and original["text"] == source.text
        and original["text_sha256"] == source.text_sha256
        and core["source"] == source_reference(tools, "S0036"),
        "OVERLAY_SMA_ORIGINAL_SOURCE",
    )
    citation = Citation.model_validate(core["citation"])
    require(citation.source_handle == tools.public["S0036"] and citation.occurrence is None,
            "OVERLAY_SMA_UNIQUE_CITATION_REQUIRED")
    anchor = tools.binding.bind(citation)
    require(
        anchor == BoundAnchor.model_validate(core["anchor"])
        and list(positions(original["text"], citation.quote)) == [[anchor.start, anchor.end]]
        and tools.binding.bind(tools.binding.cite_anchor(core["anchor"])) == anchor,
        "OVERLAY_SMA_ANCHOR_MISMATCH",
    )

    provenance = sma["provenance"]
    task = state.tasks["discovery-001"]
    require(provenance["task_file_sha256"] == state.hashes["tasks/discovery-001.json"]
            and provenance["task_artifact"] == "tasks/discovery-001.json", "OVERLAY_SMA_TASK_LINEAGE")
    for key, field in (("original_failed_binding_sha256", "raw"), ("failed_repair_binding_sha256", "repair_raw")):
        matching = [row for row in task["invalid"] if field in row and digest(row) == provenance[key]]
        require(len(matching) == 1 and "DEEP-B09" in matching[0]["code"], "OVERLAY_SMA_FAILED_BINDING_LINEAGE")
    require({row["kind"] for row in provenance["gateway_results"]} == {"ORIGINAL", "REPAIR"}
            and len(provenance["gateway_results"]) == 2, "OVERLAY_SMA_GATEWAY_LINEAGE")
    for entry in provenance["gateway_results"]:
        request, result = state.requests[entry["request_id"]]
        item = json.loads(result["raw_content"])["final"]["items"][entry["item_zero_based_index"]]
        require(
            (request["stage"], request["unit"]) == ("discovery", "001")
            and entry["invocation_id"] == result["invocation_id"]
            and entry["request_sha256"] == request["request_sha256"]
            and entry["raw_response_sha256"] == result["raw_content_sha256"]
            and entry["response_file_sha256"] == state.hashes[entry["response_artifact"]]
            and digest(item) == entry["item_sha256"],
            "OVERLAY_SMA_GATEWAY_LINEAGE",
        )
        if entry["kind"] == "ORIGINAL":
            quotes = {row["quote"] for row in item["citations"] if row["source_handle"] == "S0036"}
            require(citation.quote in quotes, "OVERLAY_SMA_QUOTE_NOT_IN_FAILED_PROPOSITION")
            repeated = [q for q in quotes if sha256(q.encode()).hexdigest() == unresolved["quote_sha256"]]
            require(len(repeated) == 1 and repeated[0] != citation.quote, "OVERLAY_LYMPH_NODE_LINEAGE")
            intervals = list(positions(original["text"], repeated[0]))
            require(
                len(intervals) == 2 and intervals == unresolved["candidate_intervals"]
                and unresolved["status"] == "UNRESOLVED_AMBIGUOUS"
                and unresolved["source_sha256"] == anchor.source_sha256 and unresolved["chosen_occurrence"] is None,
                "OVERLAY_LYMPH_NODE_MUST_REMAIN_UNRESOLVED",
            )

    core_semantics = core["semantic"]
    statement = DiscoveryStatementV12(
        statement=core_semantics["clinical_statement"],
        event_kind=core_semantics["event_kind"], scope=core_semantics["scope"], citations=[citation],
        reason="术前影像报告所见，保留报告使用的不确定措辞。",
        uncertainties=["组织学动脉侵犯、不可切除性及最终临床可切除性分层均未确立。"],
    )
    events = bind_discovery_core(statement, tools.binding)
    return events


def bind_discovery_core(statement, binding):
    # Reuse the ordinary Discovery identity/anchor contract for the new projected item.
    from pancreatic_agent.episode_construction.pipeline import bind_discovery

    issues = []
    events = bind_discovery([statement], binding, issues)
    require(len(events) == 1 and not issues, "OVERLAY_SMA_PROJECTED_EVENT_BINDING")
    return events[0]


def validate_existing_ref(state, events, reference):
    evidence_id = reference["evidence_id"]
    event = events[evidence_id]
    require(
        reference["event_id"] == event.event_id and reference["candidate_handle"] == event.candidate_handle
        and reference["historical_event_sha256"] == digest(event)
        and reference["historical_event_kind"] == event.semantic.event_kind
        and reference["historical_scope"] == event.semantic.scope,
        f"OVERLAY_HISTORICAL_EVENT_MISMATCH:{evidence_id}",
    )
    tools = state.source_tools
    handle = reference["source"]["source_handle"]
    require(reference["source"] == source_reference(tools, handle), f"OVERLAY_SOURCE_MISMATCH:{evidence_id}")
    locations = []
    for anchor in event.anchors:
        citation = tools.binding.cite_anchor(anchor.model_dump(mode="json"))
        require(tools.binding.bind(citation) == anchor and citation.source_handle == tools.public[handle],
                f"OVERLAY_HISTORICAL_ANCHOR_MISMATCH:{evidence_id}")
        locations.append({
            "anchor_id": anchor.anchor_id, "coordinate_unit": anchor.coordinate_unit,
            "start": anchor.start, "end": anchor.end, "quote_sha256": sha256(anchor.exact_quote.encode()).hexdigest(),
        })
    require(locations and locations == reference["anchor_refs"], f"OVERLAY_ANCHOR_INDEX_MISMATCH:{evidence_id}")


@dataclass(frozen=True)
class OverlayBinding:
    overlay_file_sha256: str
    document: dict
    events: tuple[BoundStatement, ...]
    evidence_ids: dict[str, str]
    context_only: frozenset[str]
    phases: dict[str, str]

    def catalog(self, binding, additional=None):
        return NormalizationEvidence(self.events, binding, additional)

    def validate_classification(self, row):
        parent = row["candidate_handle"]
        evidence_id = self.evidence_ids[parent]
        roles = [unit["candidate_role"] for unit in row["units"]]
        decision_units = roles.count("POTENTIAL_DECISION_OPPORTUNITY")
        if decision_units and (evidence_id in self.context_only or (evidence_id == LEAD and decision_units > 1)):
            raise BindingError("EP12-PI-003: use the documented evidentiary role and one surgical decision opportunity")
        if evidence_id == CONSENT and set(roles) - {"SUPPORTING_EVIDENCE_OR_EVENT", "UNCERTAIN"}:
            raise BindingError("EP12-PI-003: documented consent can support a clinical question or remain uncertain")
        if evidence_id in self.phases:
            allowed = PHASES[self.phases[evidence_id]] | {None, "PH99"}
            if any(unit.get("clinical_phase_id") not in allowed for unit in row["units"]):
                raise BindingError("EP12-PI-003: clinical phase conflicts with the documented time position")


def bind_overlay(state, document, file_sha256):
    """Verify the source and event relations and derive the existing model contract."""
    historical = tuple(BoundStatement.model_validate(row) for row in state.snapshot["discovery"])
    events = {f"E{index:04d}": event for index, event in enumerate(historical, 1)}
    require(all(state.handles.get(event.candidate_handle) == label for label, event in events.items()),
            "OVERLAY_HISTORICAL_EVIDENCE_HANDLES")
    sma = bind_sma(state, document)
    require(f"E{len(events) + 1:04d}" == NEW_CORE and sma.event_id not in {e.event_id for e in historical},
            "OVERLAY_SMA_APPEND_COLLISION")
    group = document["preoperative_candidate_cp"]
    members = group["evidence"]
    require(
        tuple(ref["evidence_id"] for ref in members) == GROUP_IDS
        and group["candidate_group_id"] == identity("pi-candidate-cp", RUN_ID, [events[k].event_id for k in GROUP_IDS])
        and group["same_surgical_decision_opportunity"] == [LEAD, "E0111"]
        and group["earlier_evidence_same_management_trajectory"] == ["E0028"],
        "OVERLAY_PREOPERATIVE_GROUP_RELATION",
    )
    consent = document["consent"]
    safeguards = document["safeguards"]
    distinct = safeguards["distinct_intraoperative_evidence"]
    pathology = safeguards["shared_postoperative_pathology"]
    require(
        consent["evidence"]["evidence_id"] == CONSENT
        and consent["effective_meaning"] == "DOCUMENTED_PATIENT_SIDE_ACCEPTANCE_OF_SURGERY_AND_RISKS"
        and consent["speaker_or_signer_identity"] == "UNVERIFIED"
        and consent["independent_patient_preference"] == "NOT_ESTABLISHED"
        and consent["exact_consent_anchor"] in [a.model_dump(mode="json") for a in events[CONSENT].anchors]
        and consent["separate_family_request"]["evidence_id"] == LEAD
        and consent["separate_family_request"]["event_id"] == events[LEAD].event_id
        and consent["separate_family_request"]["anchor_id"] in {a.anchor_id for a in events[LEAD].anchors},
        "OVERLAY_CONSENT_OR_FAMILY_LINEAGE",
    )
    require(
        distinct["relationship"] == "DISTINCT_FINDING_AND_PERFORMED_INTERVENTION"
        and distinct["finding"]["evidence_id"] == "E0116"
        and distinct["venous_resection_and_reconstruction"]["evidence_id"] == "E0033"
        and pathology["relationship"] == "TWO_DOCUMENTS_OF_ONE_PATHOLOGY_RESULT"
        and pathology["direct_pathology_report"]["evidence_id"] == "E0003"
        and pathology["clinical_document_reporting_pathology"]["evidence_id"] == "E0022"
        and pathology["independent_confirmations"] == 1,
        "OVERLAY_INTRAOPERATIVE_OR_PATHOLOGY_RELATION",
    )
    refs = [*members, consent["evidence"], distinct["finding"], distinct["venous_resection_and_reconstruction"],
            pathology["direct_pathology_report"], pathology["clinical_document_reporting_pathology"]]
    for ref in refs:
        validate_existing_ref(state, events, ref)

    labs = [
        {"evidence_id": key, "event_id": event.event_id}
        for key, event in events.items()
        if event.semantic.scope == "UNCERTAIN" and event.anchors
        and all((state.source_tools.binding.require(state.source_tools.binding.handle(a.source_id, a.source_version))
                 .clinical_source_type or "").startswith("检验") for a in event.anchors)
    ]
    require(len(labs) == 87 and labs == safeguards["lab_only_uncertain"]["evidence"],
            "OVERLAY_UNCERTAIN_LAB_EVIDENCE_MISMATCH")

    # Reuse original identities, coordinates, and semantic schema. The overlay's
    # relations and provenance stay local while the model sees clinical meaning.
    reasons = {
        "E0028": "术前早期管理意向，属于 E0047 所记载的同一术前管理轨迹。",
        LEAD: "术前正式讨论与 E0111 记录同一次手术决定机会。另记载家属强烈要求手术。",
        "E0111": "术前小结重复记录 E0047 的同一次手术决定机会，保留本记录的沟通、同意和安排语义。",
        "E0116": "术中血管所见，与 E0033 记录的实际静脉切除和重建分别保留。",
        "E0033": "术中实际静脉切除和重建，与 E0116 记录的术中血管所见分别保留。",
        "E0003": "术后原始病理报告。E0022 转述同一病理结果。",
        "E0022": "术后临床文书转述 E0003 的同一病理结果。",
    }
    for evidence_id, reason in reasons.items():
        event = events[evidence_id]
        event_values = event.semantic.model_dump(mode="json")
        event_values["reason"] = " ".join(filter(None, [event.semantic.reason, reason]))
        events[evidence_id] = event.model_copy(update={"semantic": DiscoveryStatementV12.model_validate(event_values)})
    original_consent = events[CONSENT]
    consent_values = original_consent.semantic.model_dump(mode="json")
    consent_values.update(
        event_kind="UNKNOWN",
        statement="术前知情同意记录记载患方接受手术及其风险。",
        reason="属于知情同意记载。E0047 的家属请求属于另一条证据。",
        uncertainties=["表达或签署者身份待核。独立患者偏好、独立权衡替代方案、完整偏好引出和患者家属一致性均未确立。"],
    )
    events[CONSENT] = original_consent.model_copy(update={"semantic": DiscoveryStatementV12.model_validate(consent_values)})
    events[NEW_CORE] = sma
    return OverlayBinding(
        file_sha256, document, tuple(events.values()),
        {event.candidate_handle: key for key, event in events.items()},
        frozenset({NEW_CORE, CONSENT, "E0028", "E0111", "E0022", *(row["evidence_id"] for row in labs)}),
        {ref["evidence_id"]: ref["clinical_time_position"] for ref in refs} | {NEW_CORE: "PREOPERATIVE"},
    )


def read_overlay(path, state):
    """Validate an independently stored v2 draft against its pinned inputs."""
    expected = build_draft(state, path.with_name(ARCHIVE_NAME))
    raw = read_bytes(path)
    require(raw == json_bytes(expected), "OVERLAY_V2_FILE_OR_BASELINE_MISMATCH")
    return bind_overlay(state, json.loads(raw), sha256(raw).hexdigest())


class PIApprovalAttestation(RuntimeModel):
    # Trusted local input from the PI or the operator recording their explicit
    # decision in the existing review channel. The draft builder has no issuer.
    decision: Literal["APPROVE_EXACT_OVERLAY_FOR_NORMALIZATION"]
    run_id: Literal[RUN_ID]
    overlay_file_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    pi_identity: str = Field(min_length=1)
    approved_at: AwareDatetime
    approval_reference: str = Field(min_length=1)


def approval_payload(attestation, overlay_file_sha256):
    value = PIApprovalAttestation.model_validate(attestation)
    require(value.overlay_file_sha256 == overlay_file_sha256, "PI_APPROVAL_OVERLAY_HASH_MISMATCH")
    require(value.pi_identity.strip() and value.approval_reference.strip(), "PI_APPROVAL_HUMAN_PROVENANCE_REQUIRED")
    return {"receipt_version": "1", "approval": value.model_dump(mode="json")}


def record_approval(path, attestation_path, overlay_file_sha256):
    data = approval_payload(read(attestation_path), overlay_file_sha256)
    write_once(path, json_bytes(data))


def read_approval(path, overlay_file_sha256):
    if path is None or not path.is_file():
        raise PreflightError("EXPLICIT_PI_APPROVAL_RECEIPT_REQUIRED")
    require(not path.is_symlink(), "PI_APPROVAL_RECEIPT_MUST_BE_LOCAL_FILE")
    raw = read_bytes(path)
    try:
        data = json.loads(raw)
    except (ValueError, UnicodeError):
        raise PreflightError("PI_APPROVAL_RECEIPT_JSON_INVALID") from None
    require(isinstance(data, dict) and "approval" in data
            and raw == json_bytes(approval_payload(data["approval"], overlay_file_sha256)),
            "PI_APPROVAL_RECEIPT_INTEGRITY")
    return sha256(raw).hexdigest()
