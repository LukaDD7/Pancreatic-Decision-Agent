"""Targeted controls for source scope, independent preference, and experimental replay."""

from dataclasses import replace
import json

import pytest

from ..pairwise_evolution_pilot.execution import Gateway
from ..pairwise_evolution_pilot.inputs import authorized_quote
from ..pairwise_evolution_pilot.test_pilot import (
    FACT, FAKE_ROUTE, NEW, candidates, example, good_http, label_for, receipt_paths,
)
from .alignment import validate_alignment
from .evidence import Timeline
from .legacy import supported_preference
from .replay import assess, planned_pairs
from .study import GROUPS
from .track_a import removed_exposures


def span(start, text):
    return {"start": start, "end": start + len(text), "text": text}


def test_pep01_bind_001_citation_crosses_real_adjacent_fields_only():
    case = example()
    handle = label_for(case, FACT)
    first = case.snapshots[0]
    key = next(key for key, doc in first.documents.items() if doc.evidence == "S01")
    doc = first.documents[key]
    citation = {"cp": "CP01", "source": handle, "quote": FACT}
    case.snapshots[0] = replace(first, documents={
        **first.documents, key: replace(doc, fields=((0, 5, "前段"), (5, len(FACT), "后段"))),
    })
    assert len(case.bind_quote(1, citation)) == 1
    assert len(case.bind_quote(1, {**citation, "quote": FACT[:4]})) == 1
    text = "甲方办理乙方确认"
    assert authorized_quote([span(10, text[:4]), span(14, text[4:])], [span(10, text)], text)
    assert not authorized_quote([span(10, text[:4]), span(15, text[4:])], [span(10, text)], text)
    assert not authorized_quote([span(10, text)], [span(10, text[:4]), span(15, text[5:])], text)
    duplicate = [span(10, text), span(30, text)]
    assert not authorized_quote(duplicate, duplicate, text)


def test_ilp02_ref_001_request_scope_future_and_retired_refs_are_rejected():
    cell = example()
    view = Timeline(cell).view([0, 1], endpoint=1)
    old = next(ref for ref, part in view.catalog.items() if part["text"] == FACT)
    future = next(ref for ref, part in view.catalog.items() if part["text"] == NEW)
    assert view.bind([old], ["CP01"])
    assert view.bind([future], ["CP02"])
    assert not view.bind([future], ["CP01"])
    assert not view.bind([old, "E9999"], ["CP01"])
    assert not view.bind([old, old], ["CP01"])
    cell.turns[1]["superseded_sources"] = [label_for(cell, FACT)]
    assert all(part["text"] != FACT for part in Timeline(cell).view([0, 1], endpoint=1).catalog.values())


def test_ilp02_time_001_checks_actual_source_and_character_exposure():
    cell = example()
    point = cell.evidence(0, coordinates=True)
    doc = next(row for row in point["evidence"] if row["source"] == label_for(cell, FACT))
    item = {"source_handle": doc["sources"][0]["handle"], "source_id": doc["sources"][0]["source_id"],
            "source_version": doc["sources"][0]["source_version"], "start": 1, "end": 3, "issue": "RR-LEAK-001"}
    assert len(removed_exposures(point, [item])) == 1
    assert not removed_exposures(point, [{**item, "issue": "RR-SCOPE-001"}])
    assert not removed_exposures(point, [{**item, "start": 1000, "end": 2000}])
    assert not removed_exposures(point, [{**item, "source_version": "unrelated"}])


@pytest.mark.parametrize("support,swap,expected", [
    ("B_BETTER", "A_BETTER", "INDETERMINATE"),
    ("A_BETTER", "A_BETTER", "INDETERMINATE"),
    ("A_BETTER", "B_BETTER", "A_BETTER"),
])
def test_ilp02_pref_001_bound_opposite_or_swapped_inconsistent_finding_cannot_support_overall(
    receipt_paths, support, swap, expected,
):
    case = example()
    timeline = Timeline(case)
    trajectories = candidates()
    labels = dict(zip(("A", "B"), trajectories, strict=True))
    sent = []

    def send(_, payload):
        role = payload["messages"][0]["content"]
        data = json.loads(payload["messages"][1]["content"])
        assert "model" not in data and "skill" not in data
        sent.append(role)
        if role == "verify_evidence":
            claim = data["scope_to_verify"]["contrast"]
            direction = swap if claim.startswith("B") else "A_BETTER"
            return good_http({"verdict": "ACCEPT", "local_preference": direction,
                              "reason": "依据", "verified_scope": "核验当前复评动作"})
        ref = next(key for key, row in data["evidence"].items() if row["text"] == FACT)
        return good_http({"overall_preference": "A_BETTER", "acceptability": {"A": "SUPPORTED", "B": "CONCERN"},
                          "both_materially_defective": False, "serious_risks": [], "findings": [
                              {"clinical_issue": "复核", "local_preference": support,
                               "contrast": "A 首先核对原文", "evidence_refs": [ref]},
                          ]})

    gateway = Gateway(dict.fromkeys(("kimi-k3.1-pro", "z-ai/glm-5.3"), FAKE_ROUTE),
                      {"final_assessment": "final_assessment", "verify_evidence": "verify_evidence"}, sender=send)
    result = assess(timeline, 0, [0], trajectories, labels, [], gateway, receipt_paths / "comparison")
    assert result["overall_preference"] == expected
    assert sent.count("verify_evidence") == (2 if support == "A_BETTER" else 0)
    assert supported_preference("A_BETTER", ["B_BETTER"]) == "INDETERMINATE"


def test_ilp02_align_001_compares_episode_pool_and_real_order():
    target = {"endpoint": "CP04", "checkpoints": ["CP03", "CP05", "CP04"]}
    order = ["CP01", "CP03", "CP05", "CP04", "CP06"]
    pool = {"point-early": {"endpoint": "CP05"}, "point-late": {"endpoint": "CP04"}}
    candidate = {"endpoint": "CP04", "earlier_checkpoints": ["CP05"], "related_pointwise_ids": ["point-early"],
                 "category": "EARLIER_BEHAVIOR_EPISODE_POINTWISE_SUFFICIENT", "residual_relation": None}
    assert validate_alignment(candidate, target, pool, order) is None
    assert validate_alignment({**candidate, "related_pointwise_ids": ["point-late"]}, target, pool, order)
    assert validate_alignment({**candidate, "earlier_checkpoints": ["CP06"]}, target, pool, order)
    assert validate_alignment({**candidate, "category": "CROSS_CP_INCREMENT_CANDIDATE"}, target, pool, order)


def test_ilp02_ctrl_001_empty_diff_runs_one_same_skill_control_instead_of_intervention():
    strategies = {name: {"supplement": ""} for name in GROUPS}
    assert planned_pairs(strategies) == [("Frozen-repeat", "Frozen")]
    strategies["Trajectory-directed"]["supplement"] = "fictional intervention"
    assert planned_pairs(strategies) == [("Trajectory-directed", "Frozen")]


def test_ilp02_gate_001_checks_producer_seal_before_any_model_dispatch(monkeypatch, tmp_path):
    from . import __main__ as cli

    source = tmp_path / "unsealed"
    source.mkdir()
    (source / "manifest.json").write_text("{}")
    monkeypatch.setattr(cli, "private_path", lambda path: path)
    monkeypatch.setattr(cli, "prompts_and_skill", lambda: ("test system", "test skill", {}))
    monkeypatch.setattr(cli, "routes_for_plan", lambda: {})

    def dispatch(*args, **kwargs):
        pytest.fail("Attempted to dispatch before checking the producer seal.")

    monkeypatch.setattr(cli, "Gateway", dispatch)
    with pytest.raises(ValueError, match="TRACK_B_TRACK_A_MANIFEST_SEAL_MISMATCH"):
        cli.main(["--source-private", str(source), "--v01", str(source), "--track-a", str(source),
                  "--output", str(tmp_path / "output"), "--track-a-sha256", "0" * 64])


def test_ilp02_version_001_ignores_projection_identity_but_preserves_evidence_cutoff():
    from .track_a import ReplayCase, comparable_diagnostic_input

    turn = {"cp": "CP01", "user": json.dumps({"decision_question": "如何复评"})}
    point = {"evidence_cutoff": "clinical cutoff", "cutoff_precision": "MINUTE", "evidence": [
        {"source": "资料 1", "excerpts": [span(0, FACT)], "projection_version": "v1"},
    ]}
    base = ReplayCase("test", "run", [turn], [point], {}, [])
    revised_point = {**point, "evidence": [{**point["evidence"][0], "projection_version": "v2"}]}
    revised = replace(base, points=[revised_point])
    assert comparable_diagnostic_input(base, base.order) == comparable_diagnostic_input(revised, base.order)
    shifted = replace(revised, points=[{**revised_point, "evidence_cutoff": "later cutoff"}])
    assert comparable_diagnostic_input(base, base.order) != comparable_diagnostic_input(shifted, base.order)
