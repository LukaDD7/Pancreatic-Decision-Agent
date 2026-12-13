"""Read-only reproduction and locator counterfactual on the v0.3 wire receipts."""

import argparse
import os
from collections import Counter
from pathlib import Path

from pancreatic_agent.episode_construction.runtime import digest

from ..explicit_state_pairwise_evolution.review import DIRECTION, Evaluation, Finding
from ..natural_decision_probe.runner import ROOT, private_path
from ..pairwise_evolution_pilot.execution import freeze_file, response_json
from .inputs import V03, bytes_hash, load, require

SNAPSHOT_SHA = "044c5d82dea2e6dc2c6348080a009ea4ea16a84999dd4f24ff45b7be4cc0281e"
SNAPSHOT = ROOT.parent / "PDAC_Episode_Harness_Dev/private/research-replay-snapshot-20261213-545f974-v2"


def archived_call(folder):
    request, reply = load(folder / "request.json"), load(folder / "response.json")
    require(digest(request["payload"]) == request["sha256"]
            and reply["request_key"] == request["request_key"]
            and bytes_hash(reply["response_body"].encode()) == reply["response_sha256"], "V03_RECEIPT")
    wire = response_json(reply["response_body"])["choices"][0]["message"]["content"]
    require(wire == reply["raw_assistant_text"], "V03_RAW")
    return response_json(request["payload"]["messages"][-1]["content"]), response_json(wire), reply["response_sha256"]


def old_bind(refs, packet, scope, cover=False):
    visible = {row["checkpoint"]: row["available_evidence"] for row in packet["checkpoints"]}
    position = {cp: i for i, cp in enumerate(visible)}
    rows = []
    seen = set()
    for ref in refs:
        cp, _, segment = ref.partition("/")
        body = packet["evidence"].get(segment, {})
        if cp not in visible or segment not in visible[cp] or not any(text.strip() for _, text in body["excerpts"]):
            status, applies = "NOT_PRESENTED_AT_CITED_CP", []
        else:
            applies = [target for target in scope if target in visible and position[cp] <= position[target]
                       and segment in visible[target]]
            status = "BOUND" if applies else "TIME_OR_SCOPE_MISMATCH"
        rows.append({"ref": ref, "status": "DUPLICATE" if ref in seen else status, "candidate_scope": applies})
        seen.add(ref)
    all_bound = bool(rows) and all(row["status"] == "BOUND" for row in rows)
    if cover:
        all_bound = all_bound and {cp for row in rows for cp in row["candidate_scope"]} == set(scope)
    return all_bound, rows


def preference(value, labels, map_contrast=False):
    if value in DIRECTION:
        value = labels[value[0]]
    return "Frozen" if map_contrast and value == "Contrast" else value


def disagreement(rows):
    by_scope = {}
    for row in rows:
        path = Path(row["artifact"])
        stage, patient, pair, *local, _ = path.parts
        if stage != "final-evaluation" or pair not in {"Pairwise-vs-Frozen", "Pairwise-vs-Contrast"}:
            continue
        by_scope.setdefault((patient, *local), {})[pair] = row
    return [{
        "local_scope": list(key),
        "raw_disagreement": len({row["raw_mapped"] for row in pair.values()}) > 1,
        "processed_disagreement": len({row["processed_mapped"] for row in pair.values()}) > 1,
        "artifacts": [row["artifact"] for row in pair.values()],
    } for key, pair in sorted(by_scope.items()) if len(pair) == 2]


def historical(v03, snapshot):
    require(bytes_hash((snapshot / "manifest.json").read_bytes()) == SNAPSHOT_SHA, "V03_SNAPSHOT_HASH")
    compared = []
    for artifact in sorted(v03.glob("comparator/*/*/comparison.json")):
        stored = load(artifact)
        request, raw, sha = archived_call(artifact.parent / "call")
        timeline = request["clinical_timeline"]
        order = [row["checkpoint"] for row in timeline["checkpoints"]]
        require(raw == stored["response"]["value"] and len(raw["findings"]) == len(stored["findings"]), "V03_COMPARATOR_BINDING")
        for entry, candidate in zip(stored["findings"], raw["findings"], strict=True):
            refs, possible = [], []
            try:
                value = Finding.model_validate(candidate).model_dump(mode="json")
            except ValueError:
                status = "FORMAT_INVALID"
            else:
                scope = value["checkpoints"]
                bound, refs = old_bind(value["evidence_refs"], timeline, scope, cover=True)
                status = ("BOUND" if scope and scope == [cp for cp in order if cp in scope] and bound
                          else "EVIDENCE_UNBOUND")
                possible = list(dict.fromkeys(cp for row in refs if row["status"] == "BOUND"
                                             for cp in row["candidate_scope"]))
            require(status == entry["status"], "V03_COMPARATOR_STATUS")
            receipt = v03 / "verification" / stored["patient"] / entry["id"] / "verification.json"
            verified = load(receipt) if receipt.is_file() else None
            compared.append({"id": entry["id"], "artifact": artifact.relative_to(v03).as_posix(),
                             "response_sha256": sha, "old": status, "references": refs,
                             "verified_original": bool(verified and verified["passed"]),
                             "possible_scope_after_localizing": possible,
                             "counterfactual": ("FORMAT_REPAIR_REQUIRED" if status == "FORMAT_INVALID" else
                                                "RETAIN_ORIGINAL_VERIFICATION" if status == "BOUND" else
                                                "PARTIAL_LOCATION_REQUIRES_VERIFICATION" if possible else
                                                "NO_LICENSED_LOCATION_IN_RECEIPT")})
    evaluations = []
    for artifact in sorted(v03.glob("**/evaluation.json")):
        row = load(artifact)
        request, raw, sha = archived_call(artifact.parent / "call")
        value = Evaluation.model_validate(raw).model_dump(mode="json")
        require(value == row["response"]["value"], "V03_EVALUATOR_BINDING")
        old_support, refs = old_bind(value["evidence_refs"], request["clinical_timeline"], row["focus"])
        initial = value["preference"]
        processed = "INDETERMINATE" if initial in {*DIRECTION, "BOTH_DEFICIENT"} and not old_support else initial
        require(row["preference"] == processed, "V03_EVALUATION_STATUS")
        labels = row["blind_mapping"]
        evaluations.append({"artifact": artifact.relative_to(v03).as_posix(), "response_sha256": sha,
                            "raw": initial, "processed": processed, "raw_mapped": preference(initial, labels, True),
                            "processed_mapped": preference(processed, labels, True),
                            "raw_preference_preserved": initial, "references": refs,
                            "can_retain_some_locators": any(ref["status"] == "BOUND" for ref in refs)})
    independent = disagreement(evaluations)
    return {
        "snapshot_sha256": SNAPSHOT_SHA, "comparison_pairs": len({row["artifact"] for row in compared}),
        "findings": dict(Counter(row["old"] for row in compared)),
        "historically_verified": sum(row["verified_original"] for row in compared),
        "evaluation_count": len(evaluations),
        "historical_preference_overwrites": sum(row["raw"] != row["processed"] for row in evaluations),
        "counterfactual_findings": dict(Counter(row["counterfactual"] for row in compared)),
        "same_strategy_pairwise": {"n": len(independent), "raw": sum(row["raw_disagreement"] for row in independent),
                                   "processed": sum(row["processed_disagreement"] for row in independent)},
        "comparisons": compared, "evaluations": evaluations, "mapped_disagreements": independent,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--v03", type=Path, default=V03)
    parser.add_argument("--snapshot", type=Path, default=SNAPSHOT)
    parser.add_argument("--output", type=Path, default=Path("private/track-b-v04/historical-v03.json"))
    args = parser.parse_args()
    os.umask(0o077)
    value = historical(args.v03, args.snapshot)
    freeze_file(private_path(args.output), value)
    print({key: item for key, item in value.items()
           if key not in {"comparisons", "evaluations", "mapped_disagreements"}})


if __name__ == "__main__":
    main()
