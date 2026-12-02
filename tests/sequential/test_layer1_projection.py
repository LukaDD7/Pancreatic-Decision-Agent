"""Matched Layer 1 controls with invented text and a scripted provider."""
from copy import deepcopy
from dataclasses import replace
import hashlib
import json

import pytest

from pancreatic_agent.sequential.cognitive_audit import verify_operation_checkpoint
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import source_handle
from pancreatic_agent.sequential.contracts import canonical_json, verify_sealed
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    MigrationInputError, adapt_frozen_run,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.candidate_materials import (
    candidate_material_manifest, project_candidate_materials,
)
from scripts.cohort_construction.p2_checkpoint_harness.stages.management_trajectory import project_management_trajectory
from scripts.cohort_construction.p2_checkpoint_harness.stages.materials import digest
from scripts.cohort_construction.p2_checkpoint_harness.stages.privacy import deidentify_value
from scripts.cohort_construction.p2_checkpoint_harness.tests.test_management_trajectory import candidate, source
from tests.sequential.test_cognitive_v0 import BELIEF_STATE_POLICY, DECISION_WIRE_V2, OPERATION_WIRE_V2, TypedProvider
from tests.sequential.test_development import repository, settings
from tests.sequential.test_migration_export import POLICIES

TARGET = "ORCHID-COPPER-TRACE"
PRIOR = "Earlier observation amber."
RESTATEMENT = "The current team selected synthetic option amber."


def material_inputs(kind="single", nonce=0):
    first = "Prefix. " + TARGET + "."
    if kind == "same-source":
        first += " Elsewhere in this note: " + TARGET
    earlier = PRIOR + f" Series {nonce}."
    if kind == "cross-source":
        earlier += " " + TARGET
    elif kind == "reviewed-paraphrase":
        earlier += " " + RESTATEMENT
    sources = [source("S-TARGET", first, clock="2026-03-02"), source("S-OTHER", earlier)]
    for row in sources:
        row["kind"] = "document"
        row["clock"]["precision"] = "date"
    event = candidate("EV-SYN", "S-TARGET", first, TARGET, clock="2026-03-02", target="synthetic option")
    event["clock"]["precision"] = "date"
    projection = project_management_trajectory(
        case_id="SYNTH-01", candidates=[event], sources=sources, diagnostic_events=[],
        diagnostic_reviews=[], task_time_bounds={"operation_start": {"value": None}},
    )
    if kind == "reviewed-paraphrase":
        # Supply an explicit semantic disposition in the existing CP span interface.
        # These two sentences have different bytes. Their relationship is a fixture input.
        start = earlier.index(RESTATEMENT)
        projection["candidate_checkpoints"][0]["masked_spans"].append({
            "source_id": "S-OTHER", "start": start, "end": start + len(RESTATEMENT),
            "member_event_ids": ["EV-SYN"],
        })
    return dict(case_id="SYNTH-01", sources=sources, candidates=[event], projection=projection,
                candidate_episodes=projection["management_episodes"])


def delivery(material):
    manifest = candidate_material_manifest(material)
    manifest["manifest_sha256"] = digest(manifest)
    return dict(case_id=material["case_id"], checkpoint_materials=material["packets"], material_manifest=manifest,
                created_at="2026-03-05T00:00:00Z", code_commit="synthetic", data_origin="SYNTHETIC")


class SelectLicensedSource(TypedProvider):
    async def send_once(self, request):
        result = await super().send_once(request)
        if request.output_contract == OPERATION_WIRE_V2:
            body = json.loads(request.messages[1].content)
            entry = next(c for c in body["permitted_citations"] if c["source_identity"] == source_handle("S-OTHER"))
            proposal = json.loads(result.raw_content)
            observation = next(op for op in proposal["operations"] if op["component"] == "E")
            observation["changes"].update(citation_id=entry["citation_id"], exact_quote=entry["exact_quote"])
            return replace(result, raw_content=canonical_json(proposal))
        return result


@pytest.mark.parametrize("kind", ["single", "same-source", "cross-source", "reviewed-paraphrase"])
def test_i01_i03_final_consumer_projection(kind, tmp_path):
    inputs = material_inputs(kind)
    material = project_candidate_materials(**inputs)
    packet, = material["packets"]
    assert packet["target"]["source_ids"] == ["S-TARGET"]
    repeats = packet["masked_projection"]["repeated_span_candidates"]
    expected = {"same-source": "S-TARGET", "cross-source": "S-OTHER"}.get(kind)
    assert [row["source_id"] for row in repeats] == ([expected] if expected else [])
    if repeats:
        assert repeats[0]["status"] == "REVIEW_REQUIRED"
        row = next(s for s in inputs["sources"] if s["source_id"] == expected)
        assert row["text"][repeats[0]["start"]:repeats[0]["end"]] == TARGET
        assert repeats[0]["source_sha256"] == row["deidentified_text_sha256"]

    exported = adapt_frozen_run(delivery(material), inputs["sources"], POLICIES)
    harness = EpisodeHarness(exported)
    cp, = exported.checkpoints
    adapter = SelectLicensedSource()
    repo = repository(tmp_path)
    try:
        runner = CognitiveEpisodeRunner(harness, replace(settings(), episode_id=cp.episode_id,
            memory_policy_version=BELIEF_STATE_POLICY), repo, adapter, decision_access="MEDIATED")
        result = runner.execute_episode(checkpoint_limit=1)
        state, = result.checkpoints.values()
        bodies = {r.output_contract: json.loads(r.messages[1].content) for r in adapter.requests}
        citations = bodies[OPERATION_WIRE_V2]["permitted_citations"]
        assert [c["source_identity"] for c in citations if TARGET in c["exact_quote"]] == (
            [source_handle(expected)] if expected else [])
        assert all(RESTATEMENT not in c["exact_quote"] for c in citations)
        assert "researcher_target_originals" not in canonical_json(bodies)
        decision = bodies[DECISION_WIRE_V2]
        assert "permitted_citations" not in decision
        used, = decision["current_memory"]["evidence"]
        assert used["source"]["identity"] == source_handle("S-OTHER")
        assert PRIOR in canonical_json(used) and RESTATEMENT not in canonical_json(used)
        assert (TARGET in canonical_json(used)) == (kind == "cross-source")
        assert state.plan.memory_ref == object_ref(state.memory)
        assert state.release.snapshot_ref == object_ref(harness.get_snapshot(cp.checkpoint_id)["snapshot"])
        for obj in (cp, state.release, state.memory, state.plan):
            verify_sealed(obj)
        assert verify_operation_checkpoint(harness, None, state, runner.artifacts, "MEDIATED")["status"] == "PASS"
    finally:
        repo.close()


@pytest.mark.parametrize("change", ["card", "coordinate-version", "projection", "source-version"])
def test_i01_rebound_material_revalidates_source_and_mask(change):
    params = material_inputs()
    material = project_candidate_materials(**params)
    packet, = material["packets"]
    if change == "source-version":
        params["sources"][0]["deidentified_text_sha256"] = "0" * 64
    elif change == "coordinate-version":
        packet["masked_projection"]["masked_spans"][0]["source_sha256"] = "0" * 64
    elif change == "projection":
        card = packet["included_sources"][0]
        card["text"] += " synthetic change"
        card["projection_sha256"] = hashlib.sha256(card["text"].encode()).hexdigest()
    else:
        packet["included_sources"][0]["source_sha256"] = "0" * 64
    packet["content_sha256"] = digest({k: v for k, v in packet.items() if k != "content_sha256"})
    with pytest.raises(MigrationInputError):
        adapt_frozen_run(delivery(material), params["sources"], POLICIES)


# Three independent synthetic packets for which the 0.6.1 builder redacted its own digest.
@pytest.mark.parametrize("nonce,old_digest", [
    (33, "769bd3d9131db0679894693cb48fa41cbc2f5b58921cdc9351e52a77984f1445"),
    (120, "c14ae02b6ced65c3f2d933d918e55e13618217795af8855f5d8c99e5150a8eb6"),
    (215, "5d2f45597e063416371886e359bbd0a4911deb3b3b70aeb1e4acdb11be51b70f"),
])
def test_i02_seal_after_text_redaction(nonce, old_digest):
    assert deidentify_value(old_digest) != old_digest
    inputs = material_inputs(nonce=nonce)
    inputs["sources"][1]["title"] = "Contact synthetic@example.invalid"
    material = project_candidate_materials(**inputs)
    assert "synthetic@example.invalid" not in canonical_json(material)
    packet, = material["packets"]
    assert packet["content_sha256"] == digest({k: v for k, v in packet.items() if k != "content_sha256"})
    for card in packet["included_sources"]:
        source_row = next(row for row in inputs["sources"] if row["source_id"] == card["source_id"])
        assert card["source_sha256"] == hashlib.sha256(source_row["text"].encode()).hexdigest()
        assert card["projection_sha256"] == hashlib.sha256(card["text"].encode()).hexdigest()
    run = delivery(material)
    assert run["material_manifest"]["packets"][0]["content_sha256"] == packet["content_sha256"]
    exported = adapt_frozen_run(run, inputs["sources"], POLICIES)
    cp, = exported.checkpoints
    snapshot, = exported.snapshots
    assert snapshot.checkpoint_ref == object_ref(cp)
    verify_sealed(snapshot)
