"""Independent development review of specific claims from an immutable Discovery call."""

from contextlib import closing
from dataclasses import replace
import json
import sqlite3
import time
from uuid import uuid4

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, ModelCallResult, ModelRequest
from pancreatic_agent.contracts.pdac_v21.experiments import FeedbackClaim
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE
from pancreatic_agent.sequential.contracts import canonical_sha256
from pancreatic_agent.sequential.critic_execution import CriticExecutionError, DevelopmentCriticRunner
from pancreatic_agent.sequential.episode_runner import model_usage
from pancreatic_agent.sequential.persistence import ArtifactRepository, utc_now
from pancreatic_agent.sequential.replay import object_ref

from .run_ebu_repair import _one, persisted
from .run_longitudinal_development import new_adapter
from .run_materialized_replay import provider_settings


CONTRACT = "PDAC21_MATERIALIZED_INDEPENDENT_SEMANTIC_REVIEW_V5"
FINDING_STATUS = {
    "ACTOR_ERROR_ESTABLISHED": "SUPPORTED",
    "ACTOR_OUTPUT_SUPPORTED": "REFUTED",
    "INSUFFICIENT_EVIDENCE": "UNDETERMINED",
}
PROMPT = {
    "response_fields": {"reviews": "array of objects with only id, finding, reason, source_ids"},
    "instructions": [
        "Return a JSON object with only reviews. Each id comes from the input. "
        "The target is the original Actor output. The defect names the suspected error. Judge each item independently.",
        "First state in reason what the permitted sources establish about the targeted output. "
        "Use ACTOR_ERROR_ESTABLISHED only if that comparison demonstrates the named error. "
        "Use ACTOR_OUTPUT_SUPPORTED when the sources affirm the Actor output for the disputed field.",
        "For example, if a cited report clearly identifies the measured object named by the Actor, return "
        "ACTOR_OUTPUT_SUPPORTED. If it clearly identifies a different measured object, return ACTOR_ERROR_ESTABLISHED.",
        "Use INSUFFICIENT_EVIDENCE if either reading remains plausible, the source is incomplete, or the "
        "suspected omission cannot be evaluated from the supplied context.",
        "Nearby excerpts may be discontiguous. Do not join words across an undisplayed interval "
        "or infer a missing measurement label.",
        "Use earlier evidence only where supplied for a longitudinal claim. A later finding cannot establish "
        "that an earlier judgment was wrong given its then-available evidence.",
        "Return one short review per item. Cite provided source IDs belonging to that item for determinate judgments.",
    ],
}


def nearby_sources(atoms, supporting, versions):
    """Add close excerpts of the same already licensed version, on the same timeline side."""
    sources = {}
    for key, row in atoms.items():
        if row["group"] != "SOURCE":
            continue
        source = row["content"]
        ref = ArtifactRef.model_validate(source["evidence_version_ref"])
        version = versions[ref.artifact_id]
        anchor = version.source_anchor
        if (object_ref(version) != ref or (anchor.source_id, anchor.source_version, anchor.exact_quote)
                != (source["source_id"], source["source_version"], source["exact_quote"])):
            raise ValueError("SEMANTIC_VERIFICATION_SOURCE_COORDINATE_MISMATCH")
        sources[key] = (row["side"], anchor)
    for key in sorted(supporting):
        side, anchor = sources[key]
        candidates = []
        for identity, (neighbor_side, neighbor) in sources.items():
            if (identity in supporting or neighbor_side != side or (neighbor.source_id, neighbor.source_version)
                    != (anchor.source_id, anchor.source_version)):
                continue
            if neighbor.end <= anchor.start:
                gap, direction = anchor.start - neighbor.end, "before_anchor"
            elif anchor.end <= neighbor.start:
                gap, direction = neighbor.start - anchor.end, "after_anchor"
            else:
                gap, direction = 0, "overlaps_anchor"
            if gap <= 400:
                candidates.append((gap, identity, direction))
        for gap, identity, direction in sorted(candidates)[:2]:
            excerpt = sources[identity][1].exact_quote
            if len(excerpt) > 600:
                excerpt = excerpt[-600:] if direction == "before_anchor" else excerpt[:600]
            yield identity, {"relative_position": direction, "undisplayed_characters": gap,
                             "anchor": key, "text": excerpt}


def _read_call(archive, identity, model):
    path = _one(archive.root / identity / "1")
    ref = ArtifactRef(artifact_id=identity, revision_id="1", sha256=path.stem,
                      hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
    return model.model_validate_json(archive.read(ref), strict=True)


def resume_discovery(path):
    bundle = json.loads((path / "discovery.json").read_text(encoding="utf-8"))
    archive = ArtifactRepository(path / "artifacts")
    with closing(sqlite3.connect((path / "runs.sqlite3").resolve().as_uri() + "?mode=ro", uri=True)) as db:
        rows = db.execute("SELECT invocation_id FROM model_invocations WHERE run_id=? AND status='SUCCESS'",
                          (bundle["summary"]["run_id"],)).fetchall()
    if len(rows) != 1:
        raise ValueError("NO_UNIQUE_SEALED_DISCOVERY_CALL")
    call = _read_call(archive, rows[0][0], ModelCallResult)
    request = _read_call(archive, call.request_id, ModelRequest)
    pending = [persisted(archive.root, row["claim_ref"], FeedbackClaim)
               for row in bundle["claims"] if row["status"] == "PENDING"]
    return bundle, request, call, pending


def independent_items(case, condition, discovery_id, request, call, pending, ledger):
    visible = json.loads(request.messages[1].content)
    hashes = {claim.critic_input_sha256 for claim in pending}
    if (request.output_contract != "PDAC21_CRITIC_FEEDBACK_V1" or call.status != "SUCCESS"
            or call.request_sha256 != canonical_sha256(request.model_dump(mode="json"))
            or hashes - {canonical_sha256(visible)}):
        raise ValueError("SEMANTIC_DISCOVERY_REQUEST_BINDING_MISMATCH")
    rows = {discovery_id + "-" + row["claim_id"]: row for row in call.parsed_json["claims"]}
    projected = {row["content_id"]: row for row in visible["content"]}
    visible_ids = {row["content_id"] for row in case.visible(current_only=condition == "F0") if row["source_ref"]}
    atoms = {row["content_id"]: row for row in case.content if row["content_id"] in visible_ids}
    versions = {version.evidence_version_id: version for version in ledger.versions}
    groups = {"BEFORE": [], "AFTER": []}
    for claim in pending:
        row = rows[claim.claim_id]
        identity = row["target_content_id"]
        atom = atoms[identity]
        if (atom["content"] != projected[identity]["content"] or claim.patient_id != case.patient_id
                or claim.episode_id != case.episode_id or claim.condition != condition
                or claim.subject_ref != case.transition_ref or claim.subject_object_id != atom["object_key"]
                or claim.field_path != (atom["parent_field_path"] + row["field_path"] or "/")
                or claim.defect_type != row["defect_type"]):
            raise ValueError("SEMANTIC_VERIFICATION_TARGET_BINDING_MISMATCH")
        side = atom["side"]
        permitted_sides = {"BEFORE", "AFTER"} if side == "AFTER" and condition == "F2" else {side}
        supporting = {key for key in row["evidence_content_ids"]
                      if key in projected and key in atoms and atoms[key]["group"] == "SOURCE"
                      and atoms[key]["side"] in permitted_sides}
        content = atom["content"]
        dependency_ids = set(content.get("support_evidence_ids", ())) | set(content.get("evidence_refs", ()))
        if atom["group"] == "E":
            dependency_ids.add(atom["object_key"])
        citations = {entry["content"]["permitted_citation_id"] for entry in atoms.values()
                     if entry["side"] == side and entry["group"] == "E" and entry["object_key"] in dependency_ids}
        supporting.update(key for key, entry in atoms.items() if entry["group"] == "SOURCE"
                          and entry["side"] == side and entry["content"]["citation_id"] in citations)
        target = {key: value for key, value in content.items()
                  if key not in {"source_version_ref", "model_evidence_id", "permitted_citation_id"}}
        sources = {key: {"text": atoms[key]["content"]["exact_quote"]} for key in sorted(supporting)}
        for key, adjacent in nearby_sources(atoms, supporting, versions):
            sources.setdefault(key, adjacent)
        groups[side].append({
            "id": claim.claim_id, "defect": claim.defect_type, "field": row["field_path"],
            "checkpoint": "earlier" if side == "BEFORE" else "current",
            "target": target, "sources": [
                {"id": key, "checkpoint": "earlier" if atoms[key]["side"] == "BEFORE" else "current", **source}
                for key, source in sources.items()],
        })
    return groups


def review_rows(call, items):
    """Keep the uniquely valid judgments and return the entries needing a local retry."""
    known = {item["id"]: {source["id"] for source in item["sources"]} for item in items}
    body = call.parsed_json
    # Some provider replies copy the instruction wrapper around a valid
    # judgment. Unwrap only the observed shape and validate every row below.
    if set(body) in ({"return"}, {"return", "rules"}) and isinstance(body["return"], dict):
        body = body["return"]
    rows = body["reviews"] if set(body) == {"reviews"} else None
    values = {}
    duplicates = set()
    rejected = [] if isinstance(rows, list) else ["INVALID_REVIEW_ENVELOPE"]
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or set(row) != {"id", "finding", "reason", "source_ids"}:
            rejected.append("INVALID_FIELDS")
            continue
        identity, citations = row["id"], row["source_ids"]
        finding = row["finding"]
        if (not isinstance(identity, str) or identity not in known or not isinstance(citations, list)
                or not all(isinstance(key, str) for key in citations) or set(citations) - known[identity]
                or not isinstance(finding, str) or finding not in FINDING_STATUS
                or not isinstance(row["reason"], str) or not row["reason"].strip()
                or (finding != "INSUFFICIENT_EVIDENCE" and not citations)):
            rejected.append("INVALID_JUDGMENT_OR_CITATION")
            continue
        if identity in values:
            duplicates.add(identity)
            rejected.append("DUPLICATE_JUDGMENT")
        values[identity] = {**row, "status": FINDING_STATUS[finding]}
    for identity in duplicates:
        values.pop(identity)
    return values, rejected


def review_semantics(case, repo, condition, discovery_id, request, call, pending, args, code_commit, ledger):
    if args.verifier_model == request.model:
        raise ValueError("SEMANTIC_VERIFIER_REQUIRES_DISTINCT_MODEL")
    groups = independent_items(case, condition, discovery_id, request, call, pending, ledger)
    provider = provider_settings(args.verifier_model)
    reviews, attempts = {}, []
    for side, items in groups.items():
        if not items:
            continue
        releases = case.releases if side == "AFTER" and condition == "F2" else (
            case.releases[0 if side == "BEFORE" else -1],)
        # A request about the earlier checkpoint never shares a batch with current observations.
        verifier = DevelopmentCriticRunner(replace(case, releases=releases), repo, new_adapter(provider),
            run_id="materialized-verifier-" + uuid4().hex, condition=condition, model=args.verifier_model,
            created_at=utc_now(), code_commit=code_commit, max_output_tokens=args.max_output_tokens,
            timeout_seconds=480, authorization_ref=DEVELOPMENT_SCOPE, authorization_expires_at=time.time() + 86400)
        verifier.gateway.record_attempts = True
        repo.ensure_run(verifier.run_id, case.patient_id, "D_evo", max_model_requests=len(items) + 1)
        verifier.gateway.start_run(verifier.context, case.episode_id, releases, verifier.model, {CONTRACT},
            canonical_sha256([CONTRACT, items, call.request_sha256]),
            authorized_by=verifier.authorization_ref, expires_at=verifier.authorization_expires_at)

        def attempt(batch):
            rejected = []
            try:
                _, reply = verifier._call({"review_items": batch}, PROMPT, CONTRACT)
            except CriticExecutionError:
                reply = verifier.calls[-1]
            else:
                judged, rejected = review_rows(reply, batch)
                reviews.update({key: {**value, "request_sha256": reply.request_sha256,
                                      "invocation_id": reply.invocation_id, "model": verifier.model,
                                      "clinical_reference": "PENDING"} for key, value in judged.items()})
            attempts.append({"invocation_id": reply.invocation_id, "request_sha256": reply.request_sha256,
                             "status": reply.status, "error_code": reply.error_code,
                             "finish_reason": reply.finish_reason, "item_count": len(batch),
                             "rejected_rows": rejected, "resource_use": model_usage((reply,))})

        attempt(items)
        for item in items:
            if item["id"] not in reviews:
                attempt([item])
    return {"version": CONTRACT, "discovery_request_sha256": call.request_sha256, "reviews": reviews,
            "attempts": attempts, "pending": [item.claim_id for item in pending if item.claim_id not in reviews]}
