"""The canonical offline construction path. No transport, client or model SDK.

Semantic statements are supplied as recorded responses. The program checks
bindings and executes proposals; it never manufactures the missing judgments.
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter, defaultdict
from datetime import datetime

from pydantic import ValidationError

from . import SCHEMA_VERSION
from .binding import BindingError, SourceBinding, assert_model_surface
from .registry import RuleRegistry, StageSkills, STAGES
from .normalization import (ConstructionInputV12, ConstructionInputV12Finalization,
    NormalizationRegistry, FinalizationRegistry, CPAdjudicationV12,
    NormalizedOpportunity, normalize_candidates, FROZEN_COMMIT)
from .runtime import (
    BoundStatement,
    ConstructionInput,
    Opportunity,
    Receipt,
    VerifiedTime,
    canonical,
    digest,
    identity,
)
from .semantic import (
    Citation,
    ClinicalContext,
    DomainProjection,
    CPAdjudication,
    DiscoveryStatement, DiscoveryStatementV12,
    LifecycleProposal,
    ModelCandidate,
    RelationJudgment,
    Trigger,
    SourceInventoryAssessment, TemporalAssessment, MaterialProposal,
)


def _instant(clock: VerifiedTime) -> datetime | None:
    if clock.status != "VERIFIED":
        return None
    return datetime.fromisoformat(clock.value)


def _row_key(stage: str, row: dict, normalization=False) -> str:
    if stage == "discovery":
        return digest(row)
    if stage == "domain-projection":
        return row.get("candidate_handle", "MISSING") if normalization else identity("projection", row)
    if stage == "source-inventory":
        return digest(row)
    if stage == "transition":
        return identity(
            "link",
            row.get("from_handle"),
            row.get("to_handle"),
            row.get("relation_type"),
        )
    return row.get("candidate_handle", "MISSING")


def read_stage(responses, stage: str, *, normalization=False) -> tuple[list[dict], list[dict], list[dict]]:
    """Append-only raw journal; targeted revisions cannot change other items."""
    rows, conflicts, journal, issues, accepted_hashes = {}, set(), [], [], set()
    response_keys, current_response = {}, {}
    for response in (r for r in responses if r.stage == stage):
        sha = hashlib.sha256(response.response_text.encode()).hexdigest()
        entry = {
            **response.model_dump(mode="json"),
            "response_sha256": sha,
            "status": "REJECTED",
        }
        journal.append(entry)
        try:
            items = json.loads(response.response_text)
            if not isinstance(items, list) or any(
                not isinstance(x, dict) for x in items
            ):
                raise ValueError("DEEP-C04: response must be a JSON array of objects")
            keys = [_row_key(stage, row, normalization) for row in items]
            if (response.replaces_response_sha256 or (normalization and stage == "domain-projection")) and stage != "discovery" and len(keys) != len(set(keys)):
                raise ValueError("DEEP-C14: duplicate semantic handles in one response")
            if response.replaces_response_sha256:
                previous = response.replaces_response_sha256
                targets = response.target_handles
                if (
                    previous not in accepted_hashes
                    or not targets
                    or len(targets) != len(set(targets))
                    or (stage != "discovery" and set(keys) != set(targets))
                    or (stage == "discovery" and len(items) != len(targets))
                    or not set(targets) <= response_keys[previous]
                    or any(current_response.get(key) != previous for key in targets)
                ):
                    raise ValueError(
                        "DEEP-C05: targeted revision scope or predecessor invalid"
                    )
                for index, key in enumerate(targets):
                    rows[key] = (
                        items[index]
                        if stage == "discovery"
                        else next(row for row in items if _row_key(stage, row, normalization) == key)
                    )
                    conflicts.discard(key)
                    current_response[key] = sha
            else:
                for key, row in zip(keys, items):
                    if key in rows and canonical(row) != canonical(rows[key]):
                        conflicts.add(key)
                    elif key not in rows:
                        rows[key] = row
                    current_response[key] = sha
            accepted_hashes.add(sha)
            response_keys[sha] = (
                set(response.target_handles)
                if response.replaces_response_sha256
                else set(keys)
            )
            entry["status"] = "RECORDED"
        except (ValueError, KeyError) as exc:
            entry["issue"] = str(exc)
            issues.append({"stage": stage, "code": str(exc), "response_sha256": sha})
    for key in sorted(conflicts):
        issues.append(
            {
                "stage": stage,
                "code": "DEEP-C06: conflicting unrevised semantic rows",
                "handle": key,
                "retained_raw": rows[key],
            }
        )
    return [rows[k] for k in sorted(rows) if k not in conflicts], journal, issues


def parse_rows(rows, schema, stage, issues):
    parsed = []
    for row in rows:
        try:
            parsed.append(schema.model_validate(row))
        except ValidationError as exc:
            issues.append(
                {
                    "stage": stage,
                    "code": "DEEP-C07: semantic schema rejected",
                    "details": str(exc),
                    "retained_raw": row,
                }
            )
    return parsed


def bind_discovery(rows, binding: SourceBinding, issues) -> list[BoundStatement]:
    events = {}
    for row in rows:
        try:
            anchors = binding.bind_many(row.citations)
            if isinstance(row, DiscoveryStatement):
                binding.bind_many(row.trigger.citations)
            # Only exact input copies are collapsed. Repeated text at another
            # position/version is a different event until semantic adjudication.
            key = identity(
                "event",
                binding.patient_id,
                row.model_dump(mode="json"),
                [a.anchor_id for a in anchors],
            )
            if key in events:
                old = events[key]
                events[key] = old.model_copy(
                    update={"input_occurrences": old.input_occurrences + 1}
                )
            else:
                events[key] = BoundStatement(
                    event_id=key,
                    candidate_handle=identity("candidate", key),
                    semantic=row,
                    anchors=anchors,
                    mechanical_receipt=Receipt(status="PASS"),
                )
        except BindingError as exc:
            issues.append(
                {
                    "stage": "discovery",
                    "code": str(exc),
                    "retained_raw": row.model_dump(mode="json"),
                }
            )
    return [events[key] for key in sorted(events)]


def project_opportunities(
    events, contexts, seeds, binding, registry, issues
) -> list[Opportunity]:
    projected = {}

    def put(
        *,
        event_handles,
        kind,
        origin,
        phase,
        domain,
        question,
        trigger,
        anchors,
        rule_ids=(),
        status="SOURCE_BOUND_CANDIDATE",
        uncertainty=(),
        migration=(),
        applications=(),
    ):
        # A domain/type is an index, not proof that two clinical questions are
        # the same opportunity. Collapse only identical contextual projections.
        key = identity(
            "opportunity",
            binding.patient_id,
            sorted(event_handles),
            kind,
            origin,
            phase,
            domain,
            question,
            trigger.model_dump(mode="json"),
            sorted(a.anchor_id for a in anchors),
            status,
        )
        candidate = Opportunity(
            checkpoint_id=identity("cp", key),
            candidate_handle=key,
            patient_id=binding.patient_id,
            opportunity_type=kind,
            cp_origin=origin,
            clinical_phase=phase,
            decision_domain=domain,
            decision_question=question,
            trigger=trigger,
            event_handles=sorted(event_handles),
            anchors=anchors,
            rule_ids=sorted(rule_ids),
            rule_applications=list(applications),
            projection_status=status,
            uncertainties=list(uncertainty),
            required_source_ids=sorted({a.source_id for a in anchors}),
            migration=list(migration),
        )
        if key in projected:
            prior = projected[key]
            candidate = prior.model_copy(
                update={
                    "rule_ids": sorted(set(prior.rule_ids) | set(rule_ids)),
                    "rule_applications": list({canonical(a): a for a in
                        [*prior.rule_applications, *applications]}.values()),
                    "uncertainties": list(dict.fromkeys([*prior.uncertainties, *uncertainty])),
                    "migration": list({canonical(m): m for m in
                        [*prior.migration, *migration]}.values()),
                }
            )
        projected[key] = candidate

    # No clinical signal interpreter admits or rejects opportunities. Every
    # source-bound in-scope statement reaches semantic adjudication, including
    # evidence/negative/unknown statements. Projection never establishes a CP.
    by_event = defaultdict(list)
    known = {e.candidate_handle for e in events}
    for raw in contexts:
        try:
            proposal = DomainProjection.model_validate(raw)
            if proposal.event_handle not in known:
                raise BindingError("DEEP-P02: projection event unknown")
            binding.bind_many(proposal.citations)
            for application in proposal.rule_applications:
                if application.rule_id and application.rule_id not in registry.rule_ids:
                    issues.append({"stage":"domain-projection", "code":"DEEP-R04: unknown registry rule reference; source-bound proposal retained",
                        "event_handle":proposal.event_handle,"rule_id":application.rule_id,"retained_raw":raw})
            by_event[proposal.event_handle].append(proposal)
        except (ValidationError, BindingError) as exc:
            issues.append({"stage": "domain-projection", "code": str(exc), "retained_raw": raw})
    for event in events:
        row = event.semantic
        if row.scope == "NO":
            continue  # scope and exclusion reason remain in the raw discovery
        proposals = by_event[event.candidate_handle] or [DomainProjection(event_handle=event.candidate_handle)]
        for proposal in proposals:
            extra = binding.bind_many(proposal.citations)
            status, uncertainty = "SOURCE_BOUND_CANDIDATE", list(row.uncertainties) + list(proposal.uncertainties)
            if any(r.rule_id and r.rule_id not in registry.rule_ids for r in proposal.rule_applications):
                uncertainty.append("UNRESOLVED_RULE_REFERENCE")
            if proposal.opportunity_type == "UNKNOWN":
                status = "REVIEW_REQUIRED"
                uncertainty.append("MISSING_DOMAIN_PROJECTION")
            if proposal.opportunity_type == "BEFORE_ACQUISITION" and (
                proposal.preacquisition_basis_status != "SUPPORTED" or not proposal.citations
            ):
                status = "UNANCHORED_OPPORTUNITY_CANDIDATE"
                uncertainty.append("MISSING_PREACQUISITION_BASIS")
            if row.scope == "UNCERTAIN":
                uncertainty.append("SCOPE_UNCERTAIN")
            put(event_handles=[event.candidate_handle], kind=proposal.opportunity_type,
                origin=proposal.cp_origin, phase=proposal.clinical_phase,
                domain=proposal.decision_domain, question=proposal.decision_question,
                trigger=row.trigger, anchors=list({a.anchor_id:a for a in event.anchors + extra}.values()),
                rule_ids=[r.rule_id for r in proposal.rule_applications if r.rule_id],
                status=status, uncertainty=uncertainty,
                applications=[r.model_dump(mode="json") for r in proposal.rule_applications])
    # Historical seeds are only a read-only migration path, never live input.
    for seed in seeds:
        anchors = []
        for citation in seed.citations:
            try:
                anchors.extend(binding.bind_many([Citation.model_validate(citation)]))
            except (BindingError, ValidationError) as exc:
                issues.append(
                    {
                        "stage": "domain-projection",
                        "legacy_id": seed.legacy_id,
                        "code": str(exc),
                    }
                )
        put(
            event_handles=[identity("legacy-seed", seed.legacy_id)],
            kind=seed.opportunity_type,
            origin=seed.cp_origin,
            phase=seed.clinical_phase,
            domain="UNKNOWN",
            question=seed.decision_question,
            trigger=Trigger(
                description="历史候选，仅保留原身份；新协议语义触发 MISSING"
            ),
            anchors=anchors,
            status="UNANCHORED_OPPORTUNITY_CANDIDATE"
            if seed.opportunity_type == "BEFORE_ACQUISITION"
            else "LEGACY_SEED_REVIEW_REQUIRED",
            uncertainty=[
                "MISSING_NEW_PROTOCOL_ADJUDICATION",
                "MISSING_PROBLEM_TRACK",
                "MISSING_RULE_SPECIFIC_SEMANTICS",
            ],
            migration=[
                {
                    "legacy_id": seed.legacy_id,
                    "input_sha256": seed.input_sha256,
                    "historical_status": seed.historical_status,
                    "historical_reason": seed.historical_reason,
                    "classification": "AGENT_PROVISIONAL",
                    "operation": "PRESERVE_LEGACY_CANDIDATE",
                }
            ],
        )
    return [projected[k] for k in sorted(projected)]


def comparator_candidates(candidates, handle, episodes=()):
    """Navigation within Agent-asserted membership, never a clinical comparator."""
    tracks = [t for e in episodes for t in e["problem_tracks"]
              if t["status"] == "AGENT_CONFIRMED" and handle in t["member_candidate_handles"]]
    members = {h for t in tracks for h in t["member_candidate_handles"]} - {handle}
    return [{"candidate_handle": h, "basis": "AGENT_PROPOSED_TRACK_NAVIGATION_ONLY"}
            for h in sorted(members)]


def adjudicate(candidates, rows, binding, boundaries, issues):
    by_handle = {c.candidate_handle: c for c in candidates}
    for row in rows:
        current = by_handle.get(row.candidate_handle)
        if current is None:
            issues.append(
                {
                    "stage": "cp-adjudication",
                    "code": "DEEP-C08: candidate unknown",
                    "retained_raw": row.model_dump(mode="json"),
                }
            )
            continue
        try:
            if row.related_candidate_handle and (row.related_candidate_handle not in by_handle or row.related_candidate_handle == row.candidate_handle):
                issues.append({"stage":"cp-adjudication","handle":row.candidate_handle,
                    "code":"DEEP-C09: related target unresolved; CP source binding retained",
                    "related_candidate_handle":row.related_candidate_handle})
            supplied = row.model_fields_set
            effective_origin = row.cp_origin if "cp_origin" in supplied else current.cp_origin
            extra = binding.bind_many([*row.citations, *row.trigger.citations])
            # Literal source binding does not decide if this is a real decision.
            if effective_origin == "DOCUMENTED_MANAGEMENT" and not (row.citations or current.anchors):
                raise BindingError(
                    "DEEP-C11: documented management source basis missing"
                )
            anchors = {a.anchor_id: a for a in current.anchors + extra}
            by_handle[row.candidate_handle] = current.model_copy(
                update={
                    "semantic_disposition": row.semantic_disposition,
                    "agent_semantic_status": "AGENT_PROVISIONAL",
                    "adjudication": row,
                    **{field: getattr(row, field) for field in (
                        "cp_origin", "clinical_phase", "decision_domain",
                        "decision_question", "problem_track", "trigger",
                        "opportunity_type", "preacquisition_basis_status"
                    ) if field in supplied},
                    "problem_track_id": None,
                    "semantic_review_status": "AGENT_PROVISIONAL" if
                        row.opportunity_test.opportunity_existence == "EXISTS" else "REVIEW_REQUIRED",
                    "evidence_change_status": row.evidence_change_status,
                    "management_change_status": row.management_change_status,
                    "anchors": [anchors[k] for k in sorted(anchors)],
                    "required_source_ids": sorted(
                        {a.source_id for a in anchors.values()}
                    ),
                }
            )
        except BindingError as exc:
            issues.append(
                {
                    "stage": "cp-adjudication",
                    "handle": row.candidate_handle,
                    "code": str(exc),
                    "retained_raw": row.model_dump(mode="json"),
                }
            )
            by_handle[row.candidate_handle] = current.model_copy(
                update={"mechanical_receipt": Receipt(status="FAIL", issues=[str(exc)])}
            )
    for handle, current in list(by_handle.items()):
        boundary = boundaries.get(handle, VerifiedTime(role="DECISION_BOUNDARY"))
        if boundary.role != "DECISION_BOUNDARY":
            raise BindingError("DEEP-B01: CP boundary role mismatch")
        by_handle[handle] = current.model_copy(update={"boundary": boundary})
    candidates = [by_handle[h] for h in sorted(by_handle)]
    # Comparator selection is a separate semantic relation. Its failure cannot
    # invalidate a CP's already verified source bindings (failure locality).
    for current in candidates:
        row = current.adjudication
        if row and row.comparator_candidate_handle and row.comparator_candidate_handle not in by_handle:
            issues.append({"stage":"cp-adjudication", "handle":current.candidate_handle,
                "code":"DEEP-C12: comparator target unresolved; CP source binding retained"})
    # Semantic duplicate aliases are kept as rows with every source, while the
    # identity map points to one terminal opportunity. Cycles never get merged.
    aliases = {}
    for current in candidates:
        current = by_handle[current.candidate_handle]
        row = current.adjudication
        if not row or row.semantic_disposition != "DUPLICATE_OF":
            continue
        seen, target = {current.candidate_handle}, row.related_candidate_handle
        while (
            target in by_handle
            and by_handle[target].adjudication
            and by_handle[target].semantic_disposition == "DUPLICATE_OF"
        ):
            if target in seen or by_handle[target].mechanical_receipt.status != "PASS":
                target = None
                break
            seen.add(target)
            target = by_handle[target].adjudication.related_candidate_handle
        if (
            target not in by_handle
            or target in seen
            or by_handle[target].semantic_disposition != "KEEP_CP"
            or by_handle[target].mechanical_receipt.status != "PASS"
            or current.mechanical_receipt.status != "PASS"
        ):
            issues.append(
                {
                    "stage": "cp-adjudication",
                    "handle": current.candidate_handle,
                    "code": "DEEP-C13: unresolved duplicate identity target/cycle",
                }
            )
        else:
            aliases[current.candidate_handle] = target
    return [by_handle[h] for h in sorted(by_handle)], aliases


def organize_lifecycle(rows, candidates, events, binding, goal_course_id, issues, aliases=None, *, normalization=False):
    known = {c.candidate_handle:c for c in candidates}
    known_events = {e.candidate_handle for e in events}
    aliases = aliases or {}
    episodes, unresolved, applied, pending = [], [], {}, list(rows)
    successors = Counter(r.previous_boundary_handle for r in rows if r.previous_boundary_handle)

    def retainable(h):
        c = known[h]
        return c.semantic_disposition == "KEEP_CP" and c.mechanical_receipt.status == "PASS" and c.semantic_review_status == "AGENT_PROVISIONAL"

    while pending:
        progress = False
        for row in list(pending):
            prev = row.previous_boundary_handle
            if prev and prev not in applied and any(r.candidate_handle == prev for r in pending):
                continue
            progress = True; pending.remove(row)
            try:
                if prev and successors[prev] > 1:
                    raise BindingError("DEEP-L14: branched lifecycle predecessor; explicit ordering required")
                if row.candidate_handle not in known and row.candidate_handle not in known_events:
                    raise BindingError("DEEP-L01: lifecycle event unknown")
                if any(h not in known for h in row.candidate_relationships):
                    raise BindingError("DEEP-L02: member unknown")
                anchors = binding.bind_many(row.citations)
                if row.semantic_disposition == "UNKNOWN" or not anchors:
                    raise BindingError("DEEP-L03: boundary remains UNKNOWN/REVIEW_REQUIRED")
                operation = row.semantic_disposition
                previous = applied.get(prev)
                proposed, retained, context = [], [], []
                for h in row.candidate_relationships:
                    canonical_h = aliases.get(h, h)
                    lineage = [h]
                    while lineage[-1] in aliases:
                        nxt = known[lineage[-1]].adjudication.related_candidate_handle
                        if not nxt or nxt in lineage: break
                        lineage.append(nxt)
                    eligible = canonical_h in known and retainable(canonical_h)
                    proposed.append({"candidate_handle":h, "canonical_candidate_handle":canonical_h if eligible else None,
                        "lineage":lineage, "association_status":"RETAINED_AGENT_PROVISIONAL" if eligible else "PROPOSED_ONLY",
                        "disposition":known[h].semantic_disposition})
                    if eligible: retained.append(canonical_h)
                    elif normalization:
                        candidate = known[h]
                        if (candidate.semantic_disposition in {"CONTEXT_ONLY", "ATTACH_SUPPORT", "DUPLICATE_OF"}
                            and candidate.mechanical_receipt.status == "PASS" and candidate.adjudication):
                            context.append(h)
                            proposed[-1]["association_status"] = "CONTEXT_SOURCE_BOUND_AGENT_PROVISIONAL"
                # Validate conflicts before touching any Episode state/history.
                if any(h in e["member_candidate_handles"] for h in retained for e in episodes
                       if e is not previous or operation in {"START", "REOPEN"}):
                    raise BindingError("DEEP-L12: ambiguous cross-attempt membership")
                if normalization and any(h in e.get("context_candidate_handles", []) for h in context for e in episodes
                    if e is not previous or operation in {"START", "REOPEN"}):
                    raise BindingError("EP12-L01: ambiguous cross-attempt context association")
                if operation in {"START", "REOPEN"}:
                    if row.boundary_basis != "GOAL_ACTIVATED":
                        raise BindingError("DEEP-L04: activation basis required")
                    if operation == "START" and prev:
                        raise BindingError("DEEP-L05: START cannot use a predecessor")
                    if operation == "REOPEN" and (not previous or previous["lifecycle_status"] != "CLOSED"):
                        raise BindingError("DEEP-L06: reopening requires prior clinical closure")
                    episode = {"episode_id":identity("episode", binding.patient_id, row.candidate_handle),
                        "goal_course_id":goal_course_id, "classification":"AGENT_PROVISIONAL",
                        "boundary_status":"SOURCE_BOUND_PROVISIONAL", "lifecycle_status":"OPEN",
                        "lifecycle_state":operation,
                        "predecessor_episode_id":previous["episode_id"] if previous else None,
                        "start":{"anchors":[a.model_dump(mode="json") for a in anchors],"reason":row.reason},
                        "end":None, "censor":None, "member_candidate_handles":[], "proposed_associations":[],
                        "problem_tracks":[], "boundary_history":[], "independent_research_eligibility":"NOT_GRANTED"}
                else:
                    if previous is None: raise BindingError("DEEP-L07: explicit predecessor attempt missing")
                    if previous["lifecycle_status"] == "CLOSED":
                        raise BindingError("DEEP-L08: closed attempt requires REOPEN with new activation")
                    # Work on a copy. A later local integrity error cannot partially mutate state.
                    import copy
                    episode = copy.deepcopy(previous)
                    if operation == "CONTINUE":
                        if row.boundary_basis != "GOAL_CONTINUES": raise BindingError("DEEP-L09: continuation basis mismatch")
                        episode["lifecycle_status"] = "OPEN"
                    elif operation == "CLOSE":
                        if row.boundary_basis not in {"GOAL_TERMINATED","OPERATION_COMPLETED","EXPLORATION_COMPLETED"}:
                            raise BindingError("DEEP-L10: explicit clinical termination/completion required")
                        episode["lifecycle_status"] = "CLOSED"
                        episode["end"] = {"anchors":[a.model_dump(mode="json") for a in anchors],"reason":row.reason}
                    elif operation == "CENSOR":
                        if row.boundary_basis != "OBSERVATION_END": raise BindingError("DEEP-L11: censor is observation end, not goal termination")
                        episode["lifecycle_status"] = "CENSORED"
                        episode["censor"] = {"anchors":[a.model_dump(mode="json") for a in anchors],"reason":row.reason}
                    episode["lifecycle_state"] = operation
                episode["member_candidate_handles"] = sorted(set(episode["member_candidate_handles"]) | set(retained))
                episode["proposed_associations"].extend(proposed)
                if normalization:
                    episode["context_candidate_handles"] = sorted(set(episode.get("context_candidate_handles", [])) | set(context))
                for track in row.problem_tracks:
                    ta = binding.bind_many(track.citations)
                    members = [aliases.get(h,h) for h in track.candidate_handles]
                    if any(h not in known for h in members): raise BindingError("DEEP-L15: track member unknown")
                    # Explicit grouping is a model judgment, not free-text equality.
                    valid = track.status == "SUPPORTED" and bool(ta) and set(members) <= set(episode["member_candidate_handles"])
                    proposal = track.model_dump(mode="json")
                    # The Agent explicitly reuses its Episode-local problem
                    # handle. Boundary-row identity is not clinical identity.
                    existing = next((t for t in episode["problem_tracks"]
                        if t["semantic_proposal"]["track_handle"] == track.track_handle), None)
                    if existing:
                        existing["proposal_history"].append({"boundary_candidate_handle":row.candidate_handle,
                            "semantic_proposal":proposal,"binding_supported":valid})
                        if valid:
                            existing["member_candidate_handles"] = sorted(set(existing["member_candidate_handles"]) | set(members))
                            existing["status"] = "AGENT_CONFIRMED"
                            existing["anchors"].extend(a.model_dump(mode="json") for a in ta)
                            existing["semantic_proposal"] = {**proposal,"candidate_handles":existing["member_candidate_handles"]}
                    else:
                        episode["problem_tracks"].append({"problem_track_id":identity("track",episode["episode_id"],track.track_handle),
                            "semantic_proposal":proposal, "member_candidate_handles":members if valid else [],
                            "status":"AGENT_CONFIRMED" if valid else "UNRESOLVED", "anchors":[a.model_dump(mode="json") for a in ta],
                            "proposal_history":[{"boundary_candidate_handle":row.candidate_handle,"semantic_proposal":proposal,"binding_supported":valid}]})
                episode["boundary_history"].append({"semantic_proposal":row.model_dump(mode="json"),
                    "anchors":[a.model_dump(mode="json") for a in anchors], "mechanical_receipt":{"status":"PASS"}})
                if previous and operation not in {"START","REOPEN"}:
                    idx = episodes.index(previous); episodes[idx] = episode
                    for k,e in list(applied.items()):
                        if e is previous: applied[k] = episode
                else: episodes.append(episode)
                applied[row.candidate_handle] = episode
            except BindingError as exc:
                item = {"semantic_proposal":row.model_dump(mode="json"), "boundary_status":"REVIEW_REQUIRED", "code":str(exc)}
                unresolved.append(item); issues.append({"stage":"episode-lifecycle", **item})
        if not progress:
            for row in pending:
                item={"semantic_proposal":row.model_dump(mode="json"),"boundary_status":"REVIEW_REQUIRED","code":"DEEP-L13: predecessor cycle/unresolved"}
                unresolved.append(item); issues.append({"stage":"episode-lifecycle",**item})
            break
    assigned={h for e in episodes for h in [*e["member_candidate_handles"], *e.get("context_candidate_handles", [])]}
    return episodes, unresolved, sorted(set(known)-assigned)


def construct_relations(rows, candidates, binding, issues, episodes=()):
    by_handle = {c.candidate_handle: c for c in candidates}
    relations = []
    for row in rows:
        errors = []
        anchors = []
        try:
            for h in (row.from_handle, row.to_handle):
                if h not in by_handle:
                    binding.require(h)  # explicit evidence→CP links are preserved
            if row.from_handle == row.to_handle:
                raise BindingError("DEEP-TC01: self relation")
            anchors = binding.bind_many(
                row.citations + row.ordering_citations + row.dependency_citations + row.track_citations
            )
            if row.semantic_status == "SUPPORTED" and not row.citations:
                raise BindingError(
                    "DEEP-TC02: supported relationship needs source basis"
                )
            if row.ordering_status == "SUPPORTED" and not row.ordering_citations:
                raise BindingError("DEEP-TC03: ordering basis missing")
            if row.relation_type == "EVIDENCE_USED_BY" and (
                row.dependency_status != "USED" or not row.dependency_citations
            ):
                raise BindingError(
                    "DEEP-TC04: evidence availability does not attest use"
                )
        except BindingError as exc:
            errors.append(str(exc))
        left, right = by_handle.get(row.from_handle), by_handle.get(row.to_handle)
        blockers = []
        if not left or not right:
            blockers.append("NOT_CP_TO_CP")
        else:
            if any(
                c.semantic_disposition != "KEEP_CP"
                or c.semantic_review_status != "AGENT_PROVISIONAL"
                or c.mechanical_receipt.status != "PASS"
                for c in (left, right)
            ):
                blockers.append("ENDPOINT_NOT_KEPT_OR_MECHANICALLY_BLOCKED")
            left_eps = {e["episode_id"] for e in episodes if row.from_handle in e["member_candidate_handles"]}
            right_eps = {e["episode_id"] for e in episodes if row.to_handle in e["member_candidate_handles"]}
            common = left_eps & right_eps
            if len(common) != 1:
                blockers.append("DIFFERENT_OR_UNKNOWN_EPISODE")
            same_track = any(t["status"] == "AGENT_CONFIRMED" and
                {row.from_handle,row.to_handle} <= set(t["member_candidate_handles"])
                for e in episodes if e["episode_id"] in common for t in e["problem_tracks"])
            cross_dependency = (row.track_basis == "CROSS_TRACK_DEPENDENCY" and
                bool(row.track_explanation.strip()) and bool(row.track_citations))
            if row.track_basis == "DIFFERENT_TRACK":
                blockers.append("TRACK_SEMANTIC_DISAGREEMENT" if same_track else "DIFFERENT_PROBLEM_TRACK")
            if not same_track and not cross_dependency:
                blockers.append("DIFFERENT_OR_UNKNOWN_PROBLEM_TRACK")
        if row.relation_type not in {"REASSESSMENT_OF", "MANAGEMENT_CHANGE", "REFINES"}:
            blockers.append("AUXILIARY_RELATION_ONLY")
        if row.semantic_status != "SUPPORTED":
            blockers.append("AGENT_RELATION_NOT_SUPPORTED")
        if row.ordering_status != "SUPPORTED":
            blockers.append("ORDERING_UNRESOLVED")
        if (
            left
            and right
            and _instant(left.boundary)
            and _instant(right.boundary)
            and _instant(left.boundary) >= _instant(right.boundary)
        ):
            errors.append("DEEP-TC05: verified CP order contradicts relation")
        relations.append(
            {
                "relation_id": identity(
                    "relation", binding.patient_id, row.model_dump(mode="json")
                ),
                "from_checkpoint_id": left.checkpoint_id if left else None,
                "to_checkpoint_id": right.checkpoint_id if right else None,
                "semantic_proposal": row.model_dump(mode="json"),
                "anchors": [a.model_dump(mode="json") for a in anchors],
                "mechanical_receipt": Receipt(
                    status="FAIL" if errors else "PASS", issues=errors
                ).model_dump(mode="json"),
                "agent_semantic_status": row.semantic_status,
                "classification": "AGENT_PROVISIONAL",
                "research_definition_status": "CANDIDATE_SUPPORTED"
                if not errors and not blockers
                else "NOT_ESTABLISHED",
                "blockers": blockers + errors,
                "independent_research_eligibility": "NOT_GRANTED",
                "formal_transition": False,
                "relation_class": "EVIDENCE_RELATION" if row.relation_type.startswith("EVIDENCE_") else
                    "DECISION_RELATION" if row.relation_type in {"REASSESSMENT_OF","MANAGEMENT_CHANGE","REFINES"} else "SUPPORT_CONTAINMENT_DUPLICATE_RELATION",
            }
        )
        for error in errors:
            issues.append(
                {
                    "stage": "transition",
                    "code": error,
                    "retained_raw": row.model_dump(mode="json"),
                }
            )
    return sorted(relations, key=lambda r: r["relation_id"])


def temporal_material(candidate, binding, acquisition_boundary=None):
    problems, safe = [], []
    cutoff = _instant(candidate.boundary)
    if cutoff is None:
        problems.append("MISSING_VERIFIED_DECISION_BOUNDARY")
    if candidate.projection_status == "UNANCHORED_OPPORTUNITY_CANDIDATE":
        problems.append("MISSING_PREACQUISITION_BASIS")
    if candidate.mechanical_receipt.status != "PASS":
        problems.append("MECHANICAL_BINDING_BLOCKED")
    if not candidate.anchors:
        problems.append("MISSING_SOURCE_ANCHORS")
    if isinstance(candidate, NormalizedOpportunity):
        if candidate.opportunity_type == "UNKNOWN":
            problems.append("OPPORTUNITY_ACQUISITION_POSITION_UNRESOLVED")
        if candidate.opportunity_type == "BEFORE_ACQUISITION" and (
            candidate.preacquisition_basis_status != "SUPPORTED" or not candidate.adjudication
            or not candidate.adjudication.citations):
            problems.append("MISSING_PREACQUISITION_BASIS")
    if candidate.opportunity_type == "BEFORE_ACQUISITION":
        acquisition = _instant(acquisition_boundary) if acquisition_boundary else None
        if acquisition is None:
            problems.append("MISSING_VERIFIED_ACQUISITION_BOUNDARY")
        elif cutoff and cutoff >= acquisition:
            problems.append("PREACQUISITION_BOUNDARY_NOT_EARLIER")
    required = set(candidate.required_source_ids)
    for handle, source in sorted(binding.sources.items()):
        if not source.authorized:
            if source.source_id in required:
                problems.append("REQUIRED_SOURCE_UNAUTHORIZED")
            continue
        when = _instant(source.availability)
        if when is None:
            problems.append("SOURCE_AVAILABILITY_UNVERIFIED:" + handle)
            continue
        if cutoff and when <= cutoff:
            safe.append({"source_handle": handle, "text": source.text})
        elif source.source_id in required:
            problems.append("REQUIRED_SOURCE_AFTER_BOUNDARY:" + handle)
    known_source_ids = {s.source_id for s in binding.sources.values()}
    authorized_source_ids = {
        s.source_id for s in binding.sources.values() if s.authorized
    }
    clocks = [candidate.boundary, *[s.availability for s in binding.sources.values()]]
    if acquisition_boundary:
        clocks.append(acquisition_boundary)
    for clock in clocks:
        if any(sid not in known_source_ids for sid in clock.supporting_source_ids):
            problems.append("TIME_VERIFICATION_SOURCE_NOT_IN_INVENTORY")
        if any(sid not in authorized_source_ids for sid in clock.supporting_source_ids):
            problems.append("TIME_VERIFICATION_SOURCE_UNAUTHORIZED")
        if clock.verification_origin == "INDEPENDENT_SOURCE_REVIEW":
            if set(clock.supporting_source_ids) != {
                a.source_id for a in clock.supporting_anchors
            }:
                problems.append("TIME_VERIFICATION_ANCHOR_COVERAGE_MISMATCH")
            for anchor in clock.supporting_anchors:
                try:
                    if anchor.patient_id != binding.patient_id:
                        raise BindingError("DEEP-B04: cross-patient time proof")
                    binding.cite_anchor(anchor.model_dump(mode="json"))
                except BindingError:
                    problems.append("TIME_VERIFICATION_ANCHOR_INVALID")
    return {
        "candidate_handle": candidate.candidate_handle,
        "checkpoint_id": candidate.checkpoint_id,
        "temporal_status": "PASS" if not problems else "REVIEW_REQUIRED",
        "blockers": sorted(set(problems)),
        # A blocked preview is empty, including hidden data and attachments.
        "researcher_temporal_preview": safe if not problems else [],
        "material_scope": "TEMPORAL_RESEARCHER_PREVIEW_ONLY",
        "independent_research_eligibility": "NOT_GRANTED",
        "doctor_release": False,
        "release_blockers": [
            "MISSING_INDEPENDENT_CLINICAL_REVIEW",
            "MISSING_FROZEN_FORM_AND_MASK_POLICY",
        ],
        "consumer_contract": {
            "checkpoint_id": candidate.checkpoint_id,
            "material_version": "1.2.0" if isinstance(candidate, NormalizedOpportunity) else SCHEMA_VERSION,
            "form_version": "MISSING",
            "permitted_content_sha256": digest(safe) if not problems else None,
            "response_schema": "MISSING",
            "fhir_html_release_status": "NOT_CREATED",
        },
    }


def relation_temporal_status(relation, candidates, materials, binding):
    """A relationship's own cited evidence must precede its target boundary."""
    proposal = relation["semantic_proposal"]
    problems = []
    for key in ("from_handle", "to_handle"):
        material = materials.get(proposal[key])
        if not material or material["temporal_status"] != "PASS":
            problems.append("ENDPOINT_TEMPORAL_UNRESOLVED:" + key)
    target = candidates.get(proposal["to_handle"])
    cutoff = _instant(target.boundary) if target else None
    if cutoff is None:
        problems.append("MISSING_TARGET_DECISION_BOUNDARY")
    for anchor in relation["anchors"]:
        try:
            citation = binding.cite_anchor(anchor)
            source = binding.require(citation.source_handle)
            available = _instant(source.availability)
            if available is None:
                problems.append("RELATION_SOURCE_AVAILABILITY_UNVERIFIED")
            elif cutoff and available > cutoff:
                problems.append("RELATION_SOURCE_AFTER_TARGET_BOUNDARY")
        except BindingError:
            problems.append("RELATION_SOURCE_BINDING_INVALID")
    return {
        "temporal_status": "PASS" if not problems else "REVIEW_REQUIRED",
        "temporal_blockers": sorted(set(problems)),
    }


def _model_candidate(c: Opportunity) -> dict:
    value = ModelCandidate(
        candidate_handle=c.candidate_handle,
        opportunity_type=c.opportunity_type,
        cp_origin=c.cp_origin,
        clinical_phase=c.clinical_phase,
        decision_domain=c.decision_domain,
        decision_question=c.decision_question,
        problem_track=c.problem_track,
        trigger=c.trigger,
        evidence_summary=[],
        uncertainties=c.uncertainties,
        rule_applications=c.rule_applications,
        semantic_disposition=c.semantic_disposition,
        opportunity_test=c.adjudication.opportunity_test if c.adjudication else None,
        adjudication_reason=c.adjudication.reason if c.adjudication else None,
        related_candidate_handle=c.adjudication.related_candidate_handle if c.adjudication else None,
        comparator_candidate_handle=c.adjudication.comparator_candidate_handle if c.adjudication else None,
    ).model_dump(mode="json")
    if isinstance(c, NormalizedOpportunity):
        value.pop("clinical_phase")
        value.pop("decision_domain")
        value["normalization"] = {k:v for k,v in (c.normalization or {}).items() if k != "candidate_handle"}
        if c.normalization_provenance.get("contract_version"):
            # Selected quotes are carried as citations, without stage-local handles.
            value["normalization"].pop("evidence_refs", None)
            if value["opportunity_test"]:
                value["opportunity_test"].pop("action_space_status", None)
                value["opportunity_test"].pop("reasonable_actions", None)
        if c.normalization_provenance.get("source_unitization") == "SPLIT_INTO_MULTIPLE_CANDIDATES":
            value["classification_basis"] = "Split question and evidence are component-specific; role, phase, pathway relevance and certainty were shared by the parent. Assess this component independently."
    return value


def run_construction(inputs: ConstructionInput, *, registry=None, skills=None) -> dict:
    normalization = isinstance(inputs, ConstructionInputV12)
    finalization = isinstance(inputs, ConstructionInputV12Finalization)
    if registry is None:
        registry_type = FinalizationRegistry if finalization else NormalizationRegistry if normalization else RuleRegistry
        registry = registry_type()
    if finalization != isinstance(registry, FinalizationRegistry):
        raise ValueError("EP12-F02: finalization input/registry version mismatch")
    if bool(registry.normalization) != normalization:
        raise ValueError("EP12-N04: input/registry protocol mismatch")
    if normalization and (inputs.clinical_context or inputs.legacy_seeds):
        raise ValueError("EP12-N05: legacy projections require explicit v1.2 normalization")
    skills = skills or StageSkills(registry)
    # This is a local content read, never evidence of model skill consumption.
    loaded = {stage: skills.load(stage) for stage in STAGES}
    binding = SourceBinding(inputs.patient_alias, inputs.sources)
    issues, journal, receipts, model_inputs = [], [], [], {}
    stage_rows = {}
    for stage in loaded:
        rows, history, local_issues = read_stage(inputs.responses, stage, normalization=normalization)
        stage_rows[stage] = rows
        journal.extend(history)
        issues.extend(local_issues)
    discovery = parse_rows(
        stage_rows["discovery"], DiscoveryStatementV12 if finalization else DiscoveryStatement, "discovery", issues
    )
    events = bind_discovery(discovery, binding, issues)
    if normalization:
        candidates, evidence_catalog = normalize_candidates(events, stage_rows["domain-projection"],
            binding, registry, issues, inputs.normalization_evidence)
    else:
        candidates = project_opportunities(
            events, [*inputs.clinical_context, *stage_rows["domain-projection"]], inputs.legacy_seeds, binding, registry, issues
        )
    pre_adjudication = candidates
    adjudications = parse_rows(
        stage_rows["cp-adjudication"], CPAdjudicationV12 if normalization else CPAdjudication, "cp-adjudication", issues
    )
    candidates, aliases = adjudicate(
        candidates, adjudications, binding, inputs.checkpoint_boundaries, issues
    )
    goal_id = identity(
        "goal-course", inputs.patient_alias, "PDAC_CURATIVE_RESECTION_PATH"
    )
    lifecycle = parse_rows(
        stage_rows["episode-lifecycle"], LifecycleProposal, "episode-lifecycle", issues
    )
    episodes, unknown_boundaries, unassigned = organize_lifecycle(
        lifecycle, candidates, events, binding, goal_id, issues, aliases, normalization=normalization
    )
    relations = construct_relations(
        parse_rows(stage_rows["transition"] if not normalization or inputs.enable_transition_analysis else [], RelationJudgment, "transition", issues),
        candidates,
        binding,
        issues,
        episodes,
    )
    materials = [
        temporal_material(
            c, binding, inputs.acquisition_boundaries.get(c.candidate_handle)
        )
        for c in candidates
    ]
    material_by_handle = {m["candidate_handle"]: m for m in materials}
    candidate_by_handle = {c.candidate_handle: c for c in candidates}
    for relation in relations:
        relation.update(
            relation_temporal_status(
                relation, candidate_by_handle, material_by_handle, binding
            )
        )
    model_inputs["discovery"] = {"sources": binding.model_sources()}
    model_inputs["source-inventory"] = {"source_count":len(binding.sources)}
    model_inputs["domain-projection"] = {"events":[{"event_handle":e.candidate_handle,**e.semantic.model_dump(mode="json")} for e in events]}
    if normalization:
        model_inputs["domain-projection"] = {"events":evidence_catalog.inputs(initial_only=True)}
    for stage, choices in (
        ("cp-adjudication", pre_adjudication),
        ("episode-lifecycle", candidates),
        ("transition", candidates),
        ("temporal-eligibility", candidates),
        ("research-material-projection", candidates),
    ):
        model_inputs[stage] = {
            "candidates": [
                _model_candidate(c)
                | {
                    "source_metadata": [
                        binding.require(handle).model_metadata(handle)
                        for handle in dict.fromkeys(
                            binding.handle(a.source_id, a.source_version) for a in c.anchors
                        )
                    ],
                    "evidence_summary": [
                        {
                            "source_handle": binding.handle(
                                a.source_id, a.source_version
                            ),
                            "quote": a.exact_quote,
                            "occurrence": binding.cite_anchor(
                                a.model_dump(mode="json")
                            ).occurrence,
                        }
                        for a in c.anchors
                    ]
                }
                for c in choices
            ]
        }
        if stage == "cp-adjudication":
            # Source statements permit reasoning about prior intent, symptoms,
            # plans and reports without requiring a CP for every evidence item.
            model_inputs[stage]["sources"] = binding.model_sources()
        if stage == "episode-lifecycle":
            model_inputs[stage]["clinical_events"] = [
                {
                    "candidate_handle": e.candidate_handle,
                    "event_kind":e.semantic.event_kind, "scope":e.semantic.scope,
                    "reason":e.semantic.reason,
                    **({"statement": e.semantic.statement} if isinstance(e.semantic, DiscoveryStatementV12)
                       else {"trigger": e.semantic.trigger.model_dump(mode="json")}),
                    "evidence_summary": [
                        c.model_dump(mode="json") for c in e.semantic.citations
                    ],
                }
                for e in events
            ]
        if stage == "transition":
            model_inputs[stage]["episode_associations"] = [{"episode_handle":"episode-"+str(i+1),
                "retained_candidates":e["member_candidate_handles"],"proposed_associations":e["proposed_associations"],
                "problem_tracks":[t["semantic_proposal"] for t in e["problem_tracks"]]} for i,e in enumerate(episodes)]
            for item in model_inputs[stage]["candidates"]:
                item["candidate_relationships"] = comparator_candidates(
                    candidates, item["candidate_handle"], episodes
                )
    if normalization and not inputs.enable_transition_analysis:
        model_inputs["transition"] = {"optional_analysis": "DISABLED"}
    assert_model_surface(model_inputs)
    for stage, (prompt, skill_receipt) in loaded.items():
        receipts.append(
            {
                **skill_receipt,
                "input_sha256": digest(model_inputs[stage]),
                "output_sha256": digest(stage_rows[stage]),
                "response_count": sum(r.stage == stage for r in inputs.responses),
                "semantic_execution": "RECORDED_RESPONSE_CONSUMED"
                if stage_rows[stage]
                else "MISSING",
                "model_consumption_of_loaded_skill": "NOT_ATTESTED_BY_OFFLINE_REPLAY",
                "real_model_requests": 0,
            }
        )
    inventory_assessments = parse_rows(stage_rows["source-inventory"], SourceInventoryAssessment, "source-inventory", issues)
    temporal_assessments = parse_rows(stage_rows["temporal-eligibility"], TemporalAssessment, "temporal-eligibility", issues)
    material_proposals = parse_rows(stage_rows["research-material-projection"], MaterialProposal, "research-material-projection", issues)
    bound_assessments = {"temporal-eligibility": [], "research-material-projection": []}
    for stage, records in (("temporal-eligibility",temporal_assessments),("research-material-projection",material_proposals)):
        for record in records:
            try:
                if record.candidate_handle not in candidate_by_handle:
                    raise BindingError("DEEP-H01: assessment target unknown")
                if stage == "temporal-eligibility":
                    binding.bind_many(record.citations)
                else:
                    for h in record.proposed_source_handles: binding.require(h)
                bound_assessments[stage].append(record.model_dump(mode="json"))
            except BindingError as exc:
                issues.append({"stage":stage,"code":str(exc),"retained_raw":record.model_dump(mode="json")})
    for material in materials:
        h=material["candidate_handle"]
        material["agent_temporal_proposals"]=[r for r in bound_assessments["temporal-eligibility"] if r["candidate_handle"]==h]
        material["agent_source_selection_proposals"]=[r for r in bound_assessments["research-material-projection"] if r["candidate_handle"]==h]
        material["proposal_consumer"]="RESEARCHER_MATERIAL_REVIEW_QUEUE_NOT_DOCTOR_RELEASE"
    problem_tracks = {t["problem_track_id"]:t for e in episodes for t in e["problem_tracks"]}
    # Nothing below this point is a formal v2.1 Layer 2 release object.
    result = {
        "schema_version": inputs.schema_version,
        "protocol_version": inputs.protocol_version,
        "classification": "ENGINEERING",
        "patient_alias": inputs.patient_alias,
        "data_origin": inputs.data_origin,
        "registry_sha256": registry.sha256,
        "registry_version": registry.version,
        "source_receipts": registry.source_receipts,
        "source_inventory": [
            {
                "source_handle": h,
                "patient_id": s.patient_id,
                "source_id": s.source_id,
                "source_version": s.source_version,
                "source_sha256": hashlib.sha256(s.text.encode()).hexdigest(),
                "authorized": s.authorized,
                "availability": s.availability.model_dump(mode="json"),
                "clocks": s.clocks,
                "file_handle": s.file_handle,
            }
            for h, s in sorted(binding.sources.items())
        ],
        "discovery": [e.model_dump(mode="json") for e in events],
        "clinical_context": inputs.clinical_context,
        "source_inventory_assessments": [r.model_dump(mode="json") for r in inventory_assessments],
        "temporal_assessments": bound_assessments["temporal-eligibility"],
        "material_proposals": bound_assessments["research-material-projection"],
        "clinical_evidence": [
            {
                "evidence_id": identity("evidence", e.event_id),
                "event_handle": e.candidate_handle,
                "anchors": [a.model_dump(mode="json") for a in e.anchors],
                "classification": "AGENT_PROVISIONAL",
                **({"statement": e.semantic.statement} if isinstance(e.semantic, DiscoveryStatementV12)
                   else {"evidence_assertion": e.semantic.evidence_assertion}),
                "availability_status": "NOT_INFERRED_FROM_REPORT",
            }
            for e in events
            if e.semantic.event_kind == "DIAGNOSTIC_EVIDENCE"
        ],
        "goal_course": {
            "goal_course_id": goal_id,
            "management_goal": "PDAC_CURATIVE_RESECTION_PATH",
            "activation_status": "SOURCE_BOUND_PROVISIONAL"
            if episodes
            else "REVIEW_REQUIRED",
            "legacy_containers": inputs.legacy_containers,
            "classification": "ENGINEERING",
        },
        "opportunities": [c.model_dump(mode="json") for c in candidates],
        "identity_aliases": aliases,
        "problem_tracks": [problem_tracks[k] for k in sorted(problem_tracks)],
        "episodes": episodes,
        "episode_membership": [
            {
                "episode_id": e["episode_id"],
                "candidate_handle": h,
                "checkpoint_id": next(
                    c.checkpoint_id for c in candidates if c.candidate_handle == h
                ),
                "membership_status": "SOURCE_BOUND_AGENT_PROVISIONAL",
            }
            for e in episodes
            for h in e["member_candidate_handles"]
        ],
        "proposed_episode_associations": [{"episode_id":e["episode_id"], **a} for e in episodes for a in e["proposed_associations"]],
        "unresolved_boundaries": unknown_boundaries,
        "unassigned_candidates": unassigned,
        "relations": relations,
        "legacy_transition_migration": [
            {
                "legacy": old,
                "operation": "PRESERVE_NOT_REBUILT",
                "new_relation_id": None,
                "reason": "MISSING_NEW_PROTOCOL_RELATION_ADJUDICATION",
            }
            for old in inputs.legacy_transitions
        ],
        "materials": materials,
        "raw_response_journal": journal,
        "stage_item_journal": journal,
        "journal_scope":"Recorded stage arrays; LIVE_MODEL arrays are adapter-normalized items. Gateway original message.content text and wire prompt hashes are referenced by source_calls. raw_response_journal is a deprecated key.",
        "stage_receipts": receipts,
        "issues": issues,
        "input_provenance": inputs.input_provenance,
        "independent_clinical": "MISSING",
        "real_model_requests": 0,
        "independent_eligibility_grants": 0,
        "physician_tasks_created": 0,
        "counts": {
            "sources": len(binding.sources),
            "discovery": len(events),
            "scope": dict(Counter(e.semantic.scope for e in events)),
            "opportunities": len(candidates),
            "projection_status": dict(Counter(c.projection_status for c in candidates)),
            "cp_dispositions": dict(
                Counter(c.semantic_disposition for c in candidates)
            ),
            "episodes": len(episodes),
            "relations": len(relations),
            "temporal_pass": sum(m["temporal_status"] == "PASS" for m in materials),
            "research_transition_candidates": sum(
                r["research_definition_status"] == "CANDIDATE_SUPPORTED"
                for r in relations
            ),
        },
    }
    result["semantic_content_sha256"] = digest(
        {
            k: result[k]
            for k in (
                "opportunities",
                "episodes",
                "relations",
                "problem_tracks",
                "identity_aliases",
            )
        }
    )
    if normalization:
        result["normalization_contract"] = {"package_commit": FROZEN_COMMIT,
            "package_version":"0.1.1", "asset_sha256":registry.asset_hashes,
            "scope_profile_sha256":registry.profile_sha256,
            "scope_profile_version":registry.profile["version"],
            "wire_contract_version":inputs.schema_version,
            "scope_status":registry.profile["status"]}
        result["transition_analysis"] = "ENABLED" if inputs.enable_transition_analysis else "DISABLED_OPTIONAL"
        result["environment_exclusions"] = [{"event_handle":e.candidate_handle,
            "reason":e.semantic.reason, "raw_event_preserved":True} for e in events if e.semantic.scope == "NO"]
        result["episode_context_associations"] = [{"episode_id":e["episode_id"],
            "candidate_handle":h, "association_status":"CONTEXT_SOURCE_BOUND_AGENT_PROVISIONAL"}
            for e in episodes for h in e["context_candidate_handles"]]
        result["counts"]["research_scope_roles"] = dict(Counter(c.research_scope["role"] for c in candidates))
    result["content_sha256"] = digest(result)
    return {**result, "model_inputs": model_inputs}
