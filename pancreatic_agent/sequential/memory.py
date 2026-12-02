from __future__ import annotations

from typing import Any, TypeVar

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, Producer
from pancreatic_agent.contracts.pdac_v21.memory_decision import (
    BeliefDimension,
    MemoryUpdate,
    ModelBelief,
    ModelEvidence,
    ModelUncertainty,
    PatientMemorySnapshot,
)

from .contracts import canonical_sha256, seal, validate_object
from .replay import ReplayBundle, formal_release_binding, release_episode


class MemoryUpdateError(ValueError):
    pass


MemoryObject = TypeVar("MemoryObject", ModelEvidence, ModelBelief, ModelUncertainty)
_COMPONENTS = {
    "E": ("evidence", ModelEvidence, "model_evidence_id"),
    "B": ("beliefs", ModelBelief, "belief_id"),
    "U": ("uncertainties", ModelUncertainty, "uncertainty_id"),
}


def _objects(model: type[MemoryObject], values: Any, label: str) -> tuple[MemoryObject, ...]:
    if not isinstance(values, list):
        raise MemoryUpdateError("MODEL_" + label + "_MUST_BE_ARRAY")
    return tuple(validate_object(model, value, external=True) for value in values)


def _by_id(values: tuple[MemoryObject, ...], id_field: str, label: str) -> dict[str, MemoryObject]:
    result = {getattr(value, id_field): value for value in values}
    if len(result) != len(values):
        raise MemoryUpdateError("DUPLICATE_MODEL_" + label + "_ID")
    return result


def _updates(values: Any) -> tuple[MemoryUpdate, ...]:
    if not isinstance(values, list):
        raise MemoryUpdateError("MODEL_UPDATE_LOG_MUST_BE_ARRAY")
    result = tuple(validate_object(MemoryUpdate, value, external=True) for value in values)
    if len({item.update_id for item in result}) != len(result):
        raise MemoryUpdateError("DUPLICATE_MEMORY_UPDATE_ID")
    return result


def _validate_evidence(evidence: ModelEvidence, citations: dict[str, Any]) -> None:
    citation = citations.get(evidence.permitted_citation_id)
    if citation is None:
        raise MemoryUpdateError("EVIDENCE_CITATION_NOT_PERMITTED")
    if not evidence.exact_quote or evidence.exact_quote not in citation.exact_quote:
        raise MemoryUpdateError("EVIDENCE_QUOTE_DIFFERS_FROM_PERMITTED_CITATION")


def _align_component(
    component: str,
    previous: tuple[Any, ...],
    current: tuple[Any, ...],
    supplied_logs: tuple[MemoryUpdate, ...],
    permitted_citation_ids: set[str],
) -> tuple[tuple[Any, ...], tuple[MemoryUpdate, ...]]:
    _, _, id_field = _COMPONENTS[component]
    old = _by_id(previous, id_field, component)
    new = _by_id(current, id_field, component)
    logs = [item for item in supplied_logs if item.component == component]
    if len({item.update_id for item in logs}) != len(logs):
        raise MemoryUpdateError("DUPLICATE_COMPONENT_UPDATE_ID")
    previous_seen: set[str] = set()
    current_seen: set[str] = set()
    retained = dict(new)
    generated: list[MemoryUpdate] = []
    for log in logs:
        if log.update_type == "ADDED":
            if log.previous_object_id is not None or log.current_object_id not in new:
                raise MemoryUpdateError("INVALID_ADDED_MEMORY_BINDING")
        else:
            if log.previous_object_id not in old or log.current_object_id is None:
                raise MemoryUpdateError("MEMORY_UPDATE_REQUIRES_OLD_AND_CURRENT_OBJECTS")
            if log.previous_object_id in previous_seen:
                raise MemoryUpdateError("AMBIGUOUS_PREVIOUS_OBJECT_MATCH")
            previous_seen.add(log.previous_object_id)
            old_value = old[log.previous_object_id]
            if log.update_type == "NOT_REASSESSED":
                if log.previous_object_id != log.current_object_id:
                    raise MemoryUpdateError("NOT_REASSESSED_CHANGES_OBJECT_IDENTITY")
                retained[log.current_object_id] = old_value
                if log.basis_citation_ids:
                    raise MemoryUpdateError("NOT_REASSESSED_CANNOT_CLAIM_NEW_BASIS")
            else:
                if log.current_object_id not in new:
                    raise MemoryUpdateError("UPDATED_OBJECT_NOT_IN_CURRENT_MODEL_OUTPUT")
                new_value = new[log.current_object_id]
                equal = old_value == new_value
                if (log.update_type == "KEPT" and not equal) or (log.update_type == "MODIFIED" and equal):
                    raise MemoryUpdateError("MEMORY_UPDATE_TYPE_DOES_NOT_MATCH_OBJECTS")
        if log.current_object_id in current_seen:
            raise MemoryUpdateError("AMBIGUOUS_CURRENT_OBJECT_MATCH")
        current_seen.add(log.current_object_id)
        if not set(log.basis_citation_ids).issubset(permitted_citation_ids):
            raise MemoryUpdateError("MEMORY_UPDATE_BASIS_NOT_PERMITTED")
    for object_id, value in old.items():
        if object_id in previous_seen:
            continue
        if object_id in new:
            raise MemoryUpdateError("CURRENT_OBJECT_MISSING_EXPLICIT_MATCH_LOG")
        retained[object_id] = value
        generated.append(MemoryUpdate(
            update_id="AUTO-NOT-REASSESSED-" + component + "-" + object_id,
            component=component,
            previous_object_id=object_id,
            current_object_id=object_id,
            update_type="NOT_REASSESSED",
            basis_citation_ids=(),
            reason="Previous locked object was absent from current model output; no status inference was made.",
        ))
    if current_seen != set(new):
        raise MemoryUpdateError("NEW_OR_RETAINED_OBJECT_MISSING_UPDATE_LOG")
    ordered_ids = tuple(dict.fromkeys(getattr(value, id_field) for value in (*current, *previous)))
    return tuple(retained[object_id] for object_id in ordered_ids if object_id in retained), (*logs, *generated)


def update_memory(
    replay: ReplayBundle,
    candidate: dict[str, Any],
    *,
    raw_output_ref: ArtifactRef,
    memory_policy_version: str,
    system_version: str,
    episode_id: str,
    producer: Producer,
    created_at: str,
    enabled_components: tuple[str, ...] = ("E", "B", "U"),
) -> PatientMemorySnapshot:
    release_bindings = ()
    if replay.release.purpose == "MODEL_FORMAL":
        if episode_id != release_episode(replay.release):
            raise MemoryUpdateError("MEMORY_RELEASE_EPISODE_MISMATCH")
        release_bindings = (formal_release_binding(replay.release),)
    enabled = set(enabled_components)
    if (len(enabled) != len(enabled_components) or not enabled.issubset(_COMPONENTS)
            or (("B" in enabled or "U" in enabled) and "E" not in enabled)):
        raise MemoryUpdateError("INVALID_ENABLED_MEMORY_COMPONENTS")
    previous = replay.previous_memory
    if previous is not None:
        if previous.system_version != system_version:
            raise MemoryUpdateError("MEMORY_SYSTEM_VERSION_CHANGED_WITHIN_RUN")
        if previous.memory_policy_version != memory_policy_version:
            raise MemoryUpdateError("MEMORY_POLICY_CHANGED_WITHIN_RUN")
    if not memory_policy_version or not system_version:
        raise MemoryUpdateError("MEMORY_POLICY_AND_SYSTEM_VERSION_REQUIRED")
    evidence = _objects(ModelEvidence, candidate.get("evidence"), "E")
    beliefs = _objects(ModelBelief, candidate.get("beliefs"), "B")
    uncertainties = _objects(ModelUncertainty, candidate.get("uncertainties"), "U")
    logs = _updates(candidate.get("update_log"))
    current_components = {"E": evidence, "B": beliefs, "U": uncertainties}
    if any(values for component, values in current_components.items() if component not in enabled):
        raise MemoryUpdateError("MODEL_OUTPUT_CONTAINS_DISABLED_MEMORY_COMPONENT")
    if any(log.component not in enabled for log in logs):
        raise MemoryUpdateError("UPDATE_LOG_CONTAINS_DISABLED_MEMORY_COMPONENT")
    if "B" in enabled and (
            {value.dimension for value in beliefs} != set(BeliefDimension)
            or len(beliefs) != len(BeliefDimension)):
        raise MemoryUpdateError("B_REQUIRES_ONE_EXPLICIT_OBJECT_PER_DIMENSION")
    citations = {item.citation_id: item for item in replay.release.permitted_citations}
    if len(citations) != len(replay.release.permitted_citations):
        raise MemoryUpdateError("DUPLICATE_PERMITTED_CITATION_ID")
    previous_by_component = {
        "E": previous.evidence if previous and "E" in enabled else (),
        "B": previous.beliefs if previous and "B" in enabled else (),
        "U": previous.uncertainties if previous and "U" in enabled else (),
    }
    explicit_new_evidence = {
        log.current_object_id for log in logs
        if log.component == "E" and log.update_type in {"ADDED", "MODIFIED"}
    }
    for item in evidence:
        if item.model_evidence_id in explicit_new_evidence or previous is None:
            _validate_evidence(item, citations)
    evidence, evidence_logs = _align_component(
        "E", previous_by_component["E"], evidence, logs, set(citations))
    beliefs, belief_logs = _align_component(
        "B", previous_by_component["B"], beliefs, logs, set(citations))
    uncertainties, uncertainty_logs = _align_component(
        "U", previous_by_component["U"], uncertainties, logs, set(citations))
    evidence_ids = {item.model_evidence_id for item in evidence}
    for belief in beliefs:
        if not set(belief.support_evidence_ids + belief.conflict_evidence_ids).issubset(evidence_ids):
            raise MemoryUpdateError("BELIEF_EVIDENCE_REFERENCE_UNKNOWN")
    for uncertainty in uncertainties:
        if not set(uncertainty.support_evidence_ids).issubset(evidence_ids):
            raise MemoryUpdateError("UNCERTAINTY_EVIDENCE_REFERENCE_UNKNOWN")
    memory_id = previous.object_id if previous else "MEMORY-" + replay.replay.run_id
    revision_id = "MEM-" + canonical_sha256({
        "run": replay.replay.run_id,
        "checkpoint": replay.replay.checkpoint_ref.model_dump(mode="json"),
        "input": replay.replay.exact_input_sha256,
        "raw": raw_output_ref.model_dump(mode="json"),
    })[:24]
    memory = PatientMemorySnapshot(
        object_id=memory_id,
        revision_id=revision_id,
        parent_revision_id=previous.revision_id if previous else None,
        created_at=created_at,
        producer=producer,
        input_bindings=release_bindings,
        patient_id=replay.replay.patient_id,
        episode_id=episode_id,
        checkpoint_ref=replay.replay.checkpoint_ref,
        run_id=replay.replay.run_id,
        system_version=system_version,
        input_packet_hash=replay.release.packet_ref.sha256,
        previous_memory_ref=replay.replay.previous_memory_ref,
        memory_policy_version=memory_policy_version,
        evidence=evidence,
        beliefs=beliefs,
        uncertainties=uncertainties,
        update_log=(*evidence_logs, *belief_logs, *uncertainty_logs),
        raw_output_ref=raw_output_ref,
        data_origin=replay.replay.data_origin,
    )
    if previous is not None and memory.episode_id != previous.episode_id:
        raise MemoryUpdateError("MEMORY_EPISODE_CHANGED_WITHIN_TRANSITION")
    return seal(memory)
