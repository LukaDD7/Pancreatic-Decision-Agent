"""Browser delivery and independent collection for the v2.1 development CRF."""

from contextlib import closing
from copy import deepcopy
import os
from pathlib import Path
import subprocess

import pytest

from pancreatic_agent.sequential.contracts import canonical_sha256
from scripts.cohort_construction.p2_checkpoint_fhir import doctor_bundle_from_packet
from scripts.cohort_construction.p2_checkpoint_review_app import study_demo as demo
from scripts.cohort_construction.p2_checkpoint_review_app.study_analysis import analyze, event_scores
from scripts.cohort_construction.p2_checkpoint_review_app.study_projection import fhir_license
from scripts.cohort_construction.p2_checkpoint_review_app.study_review import (
    BOUND_FIELDS, ReviewLedger, confirmation_targets, read, validate_response,
)
from scripts.cohort_construction.p2_checkpoint_review_app.synthetic_demo import synthetic_packet

from .test_app import NODE
from .test_browser import NODE_MODULES


def _browser(root, phase):
    script = Path(__file__).with_name("study_browser_checks.cjs")
    run = subprocess.run([NODE, str(script), phase, str(root)],
                         env=dict(os.environ, NODE_PATH=os.getenv("NODE_PATH") or NODE_MODULES),
                         capture_output=True, text=True, timeout=90)
    assert run.returncode == 0, run.stderr
    assert read(root / f"{phase}-browser.json") == {"status": "PASS", "network_requests": 0}


def _submit(payload, answers):
    return {**{key: payload[key] for key in (*BOUND_FIELDS, "version")}, "authored": "2031-04-10T00:00:00Z",
            "status": "FINAL", "answers": answers}


def _tally(result, mode, target):
    return next(row for row in result["panels"] if row["mode"] == mode and row["target"] == target)


def test_pdac_l23_006_four_review_modes_browser_roundtrip(tmp_path):
    root = Path(os.getenv("PDAC_STUDY_BROWSER_OUTPUT", tmp_path / "demo"))
    demo.setup(root)
    reference = root / "reference-response.json"
    with pytest.raises(ValueError, match="MATCHING_REFERENCE_LOCK_REQUIRED"):
        demo.followups(root)
    with pytest.raises(ValueError, match="PREVIOUS_REFERENCE_LOCK_REQUIRED"):
        demo.next_checkpoint(root)
    _browser(root, "initial")
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        for name in ("material", "origin"):
            ledger.receive(read(root / f"{name}-response.json"))
        with pytest.raises(ValueError, match="BLINDED_REFERENCE_EXPOSURE_CONFLICT"):
            ledger.issue(assignment="LEAKED", reviewer="DEMO-MATERIAL", mode="reference", license=demo.checkpoint(1))
        draft = read(root / "draft.json")
        phase1 = read(reference)
        validate_response(read_delivery(ledger, phase1), draft, final=False)
        with pytest.raises(ValueError, match="REVIEW_RESPONSE_BINDING_MISMATCH"):
            ledger.receive(draft)
        lock = ledger.receive(phase1)
        assert ledger.receive(phase1)["locked"] == lock["locked"]
        modified = deepcopy(phase1)
        modified["answers"]["reference"]["Q5"] = "LOW"
        with pytest.raises(ValueError, match="REVIEW_STAGE_ALREADY_LOCKED"):
            ledger.receive(modified)
    demo.followups(root)
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        with pytest.raises(ValueError, match="OPEN_BLINDED_REVIEW_CONFLICT"):
            ledger.issue(assignment="OPEN-FOLLOWUP", reviewer=demo.REVIEWER, mode="material",
                         license=demo.checkpoint(1), targets=[demo.target("COURSE", "episode", "全程")])
    with pytest.raises(ValueError, match="PREVIOUS_REVIEW_AWAITING_LOCK"):
        demo.next_checkpoint(root)
    _browser(root, "followups")
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        for mode in ("plans", "mechanism", "rsi"):
            ledger.receive(read(root / f"{mode}-response.json"))
    demo.next_checkpoint(root)
    _browser(root, "next")
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        ledger.receive(read(root / "next-response.json"))
        rows = list(ledger.collected())
    origin = next(row for row in rows if row["mode"] == "origin")
    material = next(row for row in rows if row["mode"] == "material")
    origin_answers = origin["response"]["answers"]["origin"]
    matches = {"origin_assignment": origin["assignment"], "material_assignment": material["assignment"],
               "adjudicator": "DEMO-ADJUDICATOR", "unmatched_events": [
                   {"candidate": "DEMO-EVENT02", "basis": "已核对完整范围，为同一事件的重复记载。"},
                   {"candidate": "DEMO-EVENT03", "basis": "已核对完整范围，未发现相应事件。"}],
               "event_matches": [
                   {"candidate": "DEMO-EVENT01", "reference": origin_answers["events"][0]["id"],
                    "basis": "同一虚构事件。"}],
               "opportunity_matches": [{"candidate": "DEMO-CP01", "reference": origin_answers["opportunities"][0]["id"],
                                        "basis": "同一虚构决策机会。"}],
               "unmatched_checkpoints": [{"candidate": "DEMO-CP02", "basis": "未覆盖另一项有效机会。"}]}
    result = analyze(rows, [matches])
    assert len(result["crfs"]) == 4
    scores, = result["event_matches"]
    assert scores["actual_management_precision"]["value"] == 1 / 3
    assert scores["actual_management_recall"]["value"] == 1.0
    assert scores["actual_management_f1"]["value"] == 0.5
    assert scores["missing_decision_opportunity_rate"]["value"] == 0.5
    assert result["patients_with_missing_opportunities"]["value"] == 1.0
    # PDAC-L23-023: an undecidable observation supplies no determinate rate denominator.
    metrics = result["material_metrics"]
    assert metrics["valid_cp_rate"]["denominator"] == 1
    assert metrics["valid_cp_rate"]["ratings"] == {"CORRECT": 1, "UNDETERMINED": 1}
    assert metrics["decision_answer_leakage_rate"]["denominator"] == 1
    assert metrics["decision_answer_leakage_rate"]["value"] == 0.0
    assert metrics["packet_contamination_rate"]["ratings"] == {"UNDETERMINED": 1}
    assert metrics["packet_contamination_rate"]["denominator"] == 0
    assert metrics["packet_contamination_rate"]["value"] is None
    assert metrics["evidence_change_validity"]["denominator"] == 0
    assert result["material_metrics"]["key_evidence_omission_rate"]["value"] == 0.0
    projection = next(row for row in result["target_answers"] if row["mode"] == "rsi")
    assert projection["subject"] == "DEMO-PAIR-INTERNAL"
    assert projection["answers"]["better"] == "B" and sorted(projection["pair_order"]) == ["left", "right"]
    partial = deepcopy(rows)
    partial_origin = next(row for row in partial if row["mode"] == "origin")["response"]["answers"]["origin"]
    partial_origin["coverage"] = "PARTIAL"
    assert event_scores(partial, [matches])[0]["actual_management_recall"] is None
    assert event_scores(partial, [matches])[0]["missing_decision_opportunity_rate"]["value"] == 0.5
    partial_origin["opportunity_coverage"] = "UNDETERMINED"
    assert event_scores(partial, [matches])[0]["missing_decision_opportunity_rate"] is None
    assert event_scores(rows, [{**matches, "unmatched_events": []}])[0]["actual_management_f1"] is None
    with pytest.raises(ValueError, match="INVALID_OR_DUPLICATE_EVENT_MATCH"):
        event_scores(rows, [{**matches, "event_matches": matches["event_matches"] * 2}])
    with pytest.raises(ValueError, match="INVALID_OR_DUPLICATE_EVENT_MATCH"):
        event_scores(rows, [{**matches, "event_matches": matches["opportunity_matches"]}])


def read_delivery(ledger, response):
    return next(row["payload"] for row in ledger.collected() if row["assignment"] == response["assignment"])


def test_pdac_l23_017_review_order_is_separate_from_question_inheritance(tmp_path):
    first, second = demo.checkpoint(1), demo.checkpoint(2)
    isolated = {**second, "checkpoint": "DEMO-UNORDERED"}
    late = {**second, "checkpoint": "DEMO-LATE"}
    rows = [{"checkpoint": row["checkpoint"], "licensed_sha256": canonical_sha256(row),
             "state_parent": None, "predecessors": []} for row in (first, second, isolated, late)]
    rows[1]["predecessors"] = [first["checkpoint"]]
    rows[3]["predecessors"] = [first["checkpoint"], second["checkpoint"], isolated["checkpoint"]]
    with closing(ReviewLedger(tmp_path / "registry.sqlite3")) as ledger:
        invalid = deepcopy(rows)
        invalid[1]["state_parent"] = isolated["checkpoint"]
        with pytest.raises(ValueError, match="INVALID_REVIEW_TIMELINE_ORDER"):
            ledger.register_timeline(first["patient"], first["episode"], invalid)
        ledger.register_timeline(first["patient"], first["episode"], rows)

        def issue(name, cp, reviewer="REVIEWER"):
            return ledger.issue(assignment=name, reviewer=reviewer, mode="reference", license=cp, synthetic=True)

        # A gap without an assigned earlier review does not make a later CP unavailable.
        later = issue("CP02-ONLY", second)
        assert later["prior_lock"] is None and later["prior_questions"] == []
        with pytest.raises(ValueError, match="LATER_CHECKPOINT_ALREADY_EXPOSED"):
            issue("CP01-TOO-LATE", first)
        with pytest.raises(ValueError, match="REVIEW_CHECKPOINT_ORDER_UNESTABLISHED"):
            issue("UNORDERED-WITH-CP02", isolated)
        assert issue("UNORDERED-ALONE", isolated, "OTHER")["prior_lock"] is None
        with pytest.raises(ValueError, match="PREVIOUS_REVIEW_AWAITING_LOCK"):
            issue("LATE-BEFORE-LOCK", late, "OTHER")
        assert issue("LATE-ALONE", late, "THIRD")["prior_questions"] == []


def test_pdac_l23_007_independent_whole_group_and_major_vote(tmp_path):
    license = demo.checkpoint(1)
    panels = {"Q1a": "COMPLETE", "Q1b": "CONSISTENT", "Q1c.ANATOMY": "UNDETERMINED",
              "Q1c.BIOLOGY": "UNDETERMINED", "Q1c.PATIENT_CONDITION": "UNDETERMINED",
              "Q1e": "NO_CLEAR_DIRECTION", "Q2a.HOLD_FOR_EVIDENCE": "ACCEPTABLE",
              "Q2a.ADVANCE": "UNACCEPTABLE", "Q2a.REDIRECT": "UNACCEPTABLE", "Q5": "MODERATE",
              "Q2b": [{"id": "g1", "mode": "HOLD_FOR_EVIDENCE", "actions": [{"id": "a", "action": "复核影像"},
                       {"id": "b", "action": "重新讨论后续管理"}], "prerequisites": "完成评估"}],
              "Q1d": [{"id": "u1", "problem": "合成待证问题", "next_step": "评估", "blocking": "YES",
                       "status": "UNRESOLVED", "evidence": ["DEMO-CT"]}]}
    plan = demo.target("CASELESS-PLAN", "plan", "内部计划", ["DEMO-CT"], mode="HOLD_FOR_EVIDENCE",
                       actions=[{"id": "a1", "information": True, "text": "复核影像"}])
    with closing(ReviewLedger(tmp_path / "registry.sqlite3")) as ledger:
        digest = canonical_sha256(license)
        ledger.register_timeline(license["patient"], license["episode"], [{"checkpoint": license["checkpoint"],
                                                                         "licensed_sha256": digest}])
        for i in range(5):
            reviewer = f"REVIEWER-{i}"
            payload = ledger.issue(assignment=f"REFERENCE-{i}", reviewer=reviewer, mode="reference",
                                   license=license, synthetic=True)
            values = deepcopy(panels)
            if i == 4:
                values["Q2b"][0]["actions"][0]["action"] = "取得补充评估"
            ledger.receive(_submit(payload, {"reference": values}))
            phase2 = ledger.issue(assignment=f"PLANS-{i}", reviewer=reviewer, mode="plans",
                                  license=license, targets=[plan], synthetic=True)
            ledger.receive(_submit(phase2, {"output-1": {"Q3.action-1": {"value": "HIGH"},
                "Q4": "MAJOR" if i < 4 else "UNCERTAIN", "Q4.reason": "合成意见。", "Q5": "HIGH"}}))
        groups = confirmation_targets(ledger.collected(), digest, "confirmation")
        questions = confirmation_targets(ledger.collected(), digest, "uncertainty")
        assert len(groups) == 2 and len(questions) == 1
        for i in range(5):
            for mode, targets, answers in (
                ("confirmation", groups, {row["id"]: {"vote": "ACCEPTABLE" if "复核影像" in row["text"] and i < 4
                                                       else "UNACCEPTABLE"} for row in groups}),
                ("uncertainty", questions, {questions[0]["id"]: {"existence": "PRESENT", "status": "UNRESOLVED",
                                                                "blocking": "YES"}}),
            ):
                payload = ledger.issue(assignment=f"{mode.upper()}-{i}", reviewer=f"REVIEWER-{i}", mode=mode,
                                       license=license, targets=targets, synthetic=True)
                ledger.receive(_submit(payload, answers))
        result = analyze(ledger.collected())
    assert len(result["crfs"]) == 25
    assert sum(row["reference"]["clinically_confirmed"] for row in result["panels"] if row["mode"] == "confirmation") == 1
    plan_tally = _tally(result, "plans", "CASELESS-PLAN")["reference"]
    assert plan_tally["Q4"]["category"] == "MAJOR"
    assert plan_tally["Q4_major"]["status"] == "FORMED"
    assert plan_tally["Q3.a1.value"]["category"] == "HIGH"
    assert "Q5" not in plan_tally
    assert _tally(result, "uncertainty", questions[0]["id"])["reference"]["status"] == "FORMED"


def test_pdac_l23_008_verified_fhir_doctor_packet():
    packet = synthetic_packet()
    metadata = {"patient": "DEMO", "episode": "DEMO-EP", "time": "2031-04-02", "question": "如何管理？"}
    bundle = doctor_bundle_from_packet(packet)
    content = fhir_license(bundle, metadata, packet["packet_sha256"])
    assert content["packet_sha256"] == packet["packet_sha256"]
    assert [row["text"] for row in content["evidence"]] == [row["text"] for row in packet["materials"]]
    with pytest.raises(ValueError, match="FHIR_TRUSTED_PACKET_BINDING_MISMATCH"):
        fhir_license(bundle, metadata, "0" * 64)
