"""Prepare the private v0.8 physician materials and run offline merge controls."""

from __future__ import annotations

import argparse
from collections import defaultdict
from datetime import date
from pathlib import Path
import random
import shutil

from pancreatic_agent.episode_construction.runtime import digest

from .doctor_pilot_v07 import (canonical_json, collect_identifiers, page_html, privacy_clean,
                               redact_research_keys, verify_export, verify_material)
from .inputs import V03
from .v07 import DEEPSEEK, KIMI, _json
from .v08 import PI_REVIEW, RUN, SEED, V07, load_pairs, private_path, write_csv
from .v08_comparisons import anonymize_claim, prepare_rq2, prepare_rq3, read_numbered_queue


FORM_VERSION = "pdac-v08-blind-pilot-2026-12-16-v1"
PACKAGE_VERSION = "pdac-v08-physician-pilot-2026-12-16-v1"


def clinical_material(timeline, current, previous):
    points = timeline["时点"]
    labels = {point["checkpoint"]: f"第{i}次记录" for i, point in enumerate(points, 1)}
    if points[-1]["checkpoint"] != current:
        raise ValueError("V08_DOCTOR_CURRENT_PREFIX_MISMATCH")
    return {"decision_question": points[-1]["decision_question"], "timepoint_label": labels[current],
            "previous_timepoint_label": labels[previous] if previous else None,
            "source_prefix": [{"timepoint_label": labels[point["checkpoint"]],
                               "decision_time": point.get("decision_time"), "history": point.get("history", [])}
                              for point in points]}


def material_plan(legacy, pi_review, out, pairs):
    single = prepare_rq3(legacy, pi_review, pairs)
    disputes = read_numbered_queue(pi_review, "RQ2_核心强改待裁决10条.csv")
    sources, _ = prepare_rq2(legacy, pi_review, out, pairs)
    by_call = {generation["old_call"]: (row, method)
               for row in sources for method, generation in row["methods"].items()}
    by_pair = {(row.patient, row.cp, row.repeat, row.model): row for row in pairs}
    groups = defaultdict(dict)
    for row in single:
        if row["priority"] == "四处冲突":
            groups[row["source_call"]][row["role"]] = row

    plans = []
    for call_id, roles in sorted(groups.items()):
        baseline, strategy = roles["baseline"], roles["strategy"]
        data = baseline["data"]
        plans.append({"patient": baseline["patient"], "subject": baseline["subject"], "cp": baseline["cp"],
                      "repeat": baseline["repeat"], "clinical": clinical_material(
                          data["clinical_timeline"], baseline["cp"], data["previous_checkpoint"]),
                      "comparison_scope": "RQ3_FIXED_REPLAY", "source_call": call_id,
                      "candidates": {role: {"previous": row["data"]["previous_decision"],
                                            "current": row["data"]["current_decision"]}
                                     for role, row in roles.items()}, "disputes": [], "dispute_bindings": []})

    by_target = {}
    for index, dispute in enumerate(disputes, 1):
        call_id = dispute["生成调用"]
        row, method = by_call[call_id]
        claim_index = int(dispute["主张序号"])
        if (row["subject"], row["cp"], str(row["repeat"])) != (
                dispute["研究对象"], dispute["时点"], dispute["重复"]):
            raise ValueError("V08_DOCTOR_CLAIM_IDENTITY_MISMATCH")
        identity = row["patient"], row["cp"], row["repeat"]
        if identity not in by_target:
            target = by_pair[(*identity, DEEPSEEK)]
            alternate = by_pair[(*identity, KIMI)]
            by_target[identity] = {"patient": row["patient"], "subject": row["subject"], "cp": row["cp"],
                                   "repeat": row["repeat"], "comparison_scope": "RQ2_TARGET_ALTERNATE",
                                   "clinical": clinical_material(row["timeline"], row["cp"], target.replay_cp),
                                   "candidates": {role: {"current": pair.current["D2"], "previous": pair.replay["D2"]}
                                                  for role, pair in (("target", target), ("alternate", alternate))},
                                   "disputes": [], "dispute_bindings": []}
        plan = by_target[identity]
        claim = anonymize_claim(row["methods"][method]["findings"][claim_index - 1])
        key = f"Q{index:02d}"
        plan["dispute_bindings"].append({"key": key, "source_call": call_id, "claim_index": claim_index,
                                         "method": method})
        plan["disputes"].append({"id": key, **{field: claim[field] for field in
                                               ("issue", "behavior", "suggestion", "condition")}})
    plans.extend(by_target[key] for key in sorted(by_target))
    ordered = sorted(plans, key=lambda row: (row["subject"], row["cp"], row["repeat"], row["comparison_scope"]))
    earliest = {}
    for index, row in enumerate(ordered, 1):
        row["material_id"] = f"V08M{index:02d}"
        prefix_key = digest(row["clinical"])
        row["same_prefix_as"] = earliest.get(prefix_key)
        earliest.setdefault(prefix_key, row["material_id"])
    if len(groups) != 4 or sum(len(row["disputes"]) for row in ordered) != 10:
        raise ValueError("V08_DOCTOR_COVERAGE_COUNT")
    return ordered


def origin(case):
    value = case.turns[0]["user"]
    import json
    return date.fromisoformat(json.loads(value)["decision_time"]["original"][:10])


def stage_materials(out, cases, plans):
    doctor = out / "doctor"
    identifiers, facilities = collect_identifiers(cases, V03)
    key = {"version": FORM_VERSION, "package_version": PACKAGE_VERSION, "reviewer_mapping": {}}
    manifests = {}
    for index, reviewer in enumerate(("reviewer-01", "reviewer-02"), 1):
        rng = random.Random(SEED + 810 + index)
        order = list(plans)
        rng.shuffle(order)
        navigator = []
        private_map = key["reviewer_mapping"][reviewer] = []
        for position, row in enumerate(order, 1):
            roles = list(row["candidates"])
            if rng.getrandbits(1):
                roles.reverse()
            labels = dict(zip(("A", "B"), roles, strict=True))
            material = {"clinical": row["clinical"], "candidates": {
                label: row["candidates"][role] for label, role in labels.items()},
                "disputes": row["disputes"]}
            clean = redact_research_keys(privacy_clean(material, origin(cases[row["patient"]]), identifiers, facilities))
            verify_export(canonical_json(clean), identifiers, facilities)
            if verify_material(clean):
                raise ValueError(f"V08_DOCTOR_PHI_SCAN:{row['material_id']}")
            checkpoint = row["cp"]
            payload = {"material_id": row["material_id"], "form_version": FORM_VERSION,
                       "package_version": PACKAGE_VERSION, **clean}
            payload["material_sha256"] = digest(payload)
            filename = f"{position:02d}_{row['material_id']}.html"
            path = doctor / reviewer / filename
            path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            page = page_html(payload, staged=True)
            path.write_text(page, encoding="utf-8")
            path.chmod(0o600)
            navigator.append({"material_id": row["material_id"], "file": filename,
                              "material_sha256": payload["material_sha256"]})
            private_map.append({
                "material_id": row["material_id"], "checkpoint": checkpoint, "package_version": PACKAGE_VERSION,
                "subject": row["subject"], "repeat": row["repeat"], "presentation_order": ["A", "B"],
                "candidate_map": labels, "payload_sha256_by_review": {reviewer: payload["material_sha256"]},
                "comparison_scope": row["comparison_scope"], "source_call": row.get("source_call"),
                "source_prefix_sha256": digest(row["clinical"]), "same_prefix_as": row["same_prefix_as"],
                "disputes": row["dispute_bindings"],
            })
        _json(doctor / reviewer / "assignment-order.json", navigator)
        manifests[reviewer] = navigator
    _json(doctor / "researcher-blind-key.json", key)
    mapping = [{"材料": row["material_id"], "研究对象": row["subject"], "时点": row["cp"], "重复": row["repeat"],
                "用途": row["comparison_scope"], "RQ3配对来源": row.get("source_call", ""),
                "RQ2待裁决": ",".join(item["key"] for item in row["dispute_bindings"]),
                "同前缀材料": row["same_prefix_as"] or ""} for row in plans]
    write_csv(doctor / "医生试评材料映射.csv", mapping)
    _json(doctor / "mapping-receipt.json", {"four_conflict_baselines": 4, "pending_claims": 10,
                                            "materials": len(plans), "reviewers": list(manifests),
                                            "unique_prefixes": len({digest(row["clinical"]) for row in plans}),
                                            "form_version": FORM_VERSION, "paper_responses": 0, "distributed": False})
    shutil.copyfile(Path(__file__).with_name("doctor_response_merge.py"), doctor / "merge_responses.py")


def prepare_synthetic(out):
    path = out / "doctor" / "synthetic"
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    fixture = {"form_version": FORM_VERSION, "package_version": PACKAGE_VERSION,
               "clinical": {"decision_question": "合成评审任务", "timepoint_label": "当点", "source_prefix": [],
                            "previous_timepoint_label": None},
               "disputes": [{"id": "Q01", "issue": "合成争议", "behavior": "合成情景", "suggestion": "核对是否需补评"}]}
    roles = {"baseline": {"previous": None, "current": {"mode": "ADVANCE", "assessment": "合成基线"}},
             "strategy": {"previous": None, "current": {"mode": "HOLD_FOR_EVIDENCE", "assessment": "合成策略"}}}
    assignments = {"version": FORM_VERSION, "reviewer_mapping": {"reviewer-01": []}}
    for name, mapping in (("T01", {"A": "baseline", "B": "strategy"}),
                          ("T02", {"A": "strategy", "B": "baseline"})):
        material = {**fixture, "material_id": name, "candidates": {key: roles[role] for key, role in mapping.items()}}
        material["material_sha256"] = digest(material)
        (path / f"{name}.html").write_text(page_html(material, staged=True), encoding="utf-8")
        assignments["reviewer_mapping"]["reviewer-01"].append({
            "material_id": name, "candidate_map": mapping,
            "checkpoint": "SYNTHETIC", "package_version": PACKAGE_VERSION,
            "presentation_order": ["A", "B"],
            "payload_sha256_by_review": {"reviewer-01": material["material_sha256"]},
        })
    _json(path / "key.json", assignments)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=RUN)
    parser.add_argument("--legacy", type=Path, default=V07)
    parser.add_argument("--pi-review", type=Path, default=PI_REVIEW)
    args = parser.parse_args(argv)
    out = private_path(args.output)
    pairs, cases, *_ = load_pairs(args.legacy.resolve(), args.pi_review.resolve())
    plans = material_plan(args.legacy.resolve(), args.pi_review.resolve(), out, pairs)
    stage_materials(out, cases, plans)
    prepare_synthetic(out)
    print(f"Prepared {len(plans)} private materials for 4 baseline conflicts and 10 claims", flush=True)


if __name__ == "__main__":
    main()
