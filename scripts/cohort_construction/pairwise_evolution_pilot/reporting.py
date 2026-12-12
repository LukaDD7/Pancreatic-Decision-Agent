"""Write the local pilot tables and build an allowlisted discussion archive."""

import argparse
from collections import Counter, defaultdict
import csv
from decimal import Decimal
from hashlib import sha256
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from scripts.cohort_construction.natural_decision_probe.runner import private_path

from .analysis import pair_counts, read_json
from .comparison import feedback_counts
from .execution import cost_rows
from .inputs import HERE, PLAN


def read_if(path, default):
    return read_json(path) if path.is_file() else default


def json_file(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def csv_file(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def watch_outcomes(rows):
    outcomes = defaultdict(dict)
    for row in rows:
        if row["status"] == "COMPLETE":
            key = tuple(row[field] for field in ("patient", "replicate", "cp", "new_group", "prior_group"))
            outcomes[key][row["condition"]] = row["outcome"]
    return [
        {**dict(zip(("patient", "replicate", "cp", "new_group", "prior_group"), key, strict=True)),
         "pointwise": value["pointwise"], "longitudinal": value["longitudinal"],
         "disagrees": value["pointwise"] != value["longitudinal"]}
        for key, value in outcomes.items() if set(value) == set(PLAN["conditions"])
    ]


def write_statistics(out):
    tables = out / "tables"
    tables.mkdir(mode=0o700, exist_ok=True)
    audits = [read_json(p) for p in sorted((out / "audit").glob("SCALE-*.json"))]
    audit_positions = [{"patient": a["patient"], "harness": a["harness"], "cohort":
                        "evolution" if a["patient"] in PLAN["evolution"] else "heldout", **row}
                       for a in audits for row in a["rows"]]
    csv_file(tables / "audit_positions.csv", audit_positions,
             ["cohort", "patient", "harness", "cp", "predecessor", "status", "consumed", "selection_issue_count"])

    comparisons = [read_json(p) for p in sorted((out / "comparisons").glob("**/comparison.json"))]
    checks = {row["id"]: row for p in sorted((out / "verification").glob("*/verification.json"))
              if (row := read_json(p))}
    compare_rows = []
    finding_rows = []
    for row in comparisons:
        base = {key: row[key] for key in ("patient", "cp", "condition")}
        compare_rows.append({**base, "status": row["status"], "overall_preference": row.get("overall_preference"),
                             "finding_count": len(row["findings"]), "acceptability_A": row.get("acceptability", {}).get("A"),
                             "acceptability_B": row.get("acceptability", {}).get("B")})
        for finding in row["findings"]:
            check = checks.get(finding["id"], {})
            finding_rows.append({
                **base, "id": finding["id"], "finding_status": finding["status"],
                "local_preference": finding.get("finding", {}).get("local_preference"),
                "citation_count": len(finding.get("finding", {}).get("evidence", [])),
                "binding_count": len(finding.get("evidence_binding", [])),
                "verification_status": check.get("status"),
                "verdict": check.get("original", {}).get("value", {}).get("verdict"),
                "swap_verdict": check.get("swapped", {}).get("value", {}).get("verdict"),
                "swap_consistent": check.get("swap_consistent"), "verified": check.get("passed"),
            })
    csv_file(tables / "comparator_positions.csv", compare_rows,
             ["patient", "cp", "condition", "status", "overall_preference", "finding_count", "acceptability_A", "acceptability_B"])
    csv_file(tables / "findings_index.csv", finding_rows,
             ["patient", "cp", "condition", "id", "finding_status", "local_preference", "citation_count", "binding_count",
              "verification_status", "verdict", "swap_verdict", "swap_consistent", "verified"])

    feedback = []
    count_fields = ["eligible_positions", "comparisons_planned", "comparisons_valid",
                    *[f"{prefix}_{value}" for prefix in ("overall", "local") for value in (
                        "A_BETTER", "B_BETTER", "NO_MATERIAL_DIFFERENCE", "INDETERMINATE"
                    )], "malformed_findings", "directional_findings", "bound_directional_findings",
                    "verifier_returned", "verifier_accept", "verifier_direction_matches", "swap_both_directional",
                    "swap_consistent", "verified"]
    for measurement in PLAN["conditions"]:
        for patient in ("ALL", *PLAN["evolution"]):
            scoped = [r for r in comparisons if r["condition"] == measurement and (
                patient == "ALL" or r["patient"] == patient
            )]
            counts = Counter(feedback_counts(scoped, checks))
            counts["eligible_positions"] = sum(
                row["cohort"] == "evolution" and row["consumed"] and (patient == "ALL" or row["patient"] == patient)
                for row in audit_positions
            )
            feedback.append({"patient": patient, "condition": measurement, **{field: counts[field] for field in count_fields}})
    csv_file(tables / "feedback_availability.csv", feedback, ["patient", "condition", *count_fields])

    alignment = read_if(out / "alignment-results.json", [])
    alignment_rows = [({"patient": r["patient"], "cp": r["cp"], "analysis_status": r["status"], **item})
                      for r in alignment for item in r["longitudinal"]]
    alignment_rows += [{"patient": r["patient"], "cp": r["cp"], "analysis_status": r["status"],
                        "id": finding_id, "status": "POINTWISE_ONLY"}
                       for r in alignment for finding_id in r["pointwise_only"]]
    csv_file(tables / "longitudinal_alignment.csv", [
        {**row, "pointwise_ids": " ".join(row.get("pointwise_ids", [])),
         "earlier_checkpoints": " ".join(row.get("earlier_checkpoints", []))}
        for row in alignment_rows
    ], ["patient", "cp", "analysis_status", "id", "status", "pointwise_ids", "earlier_checkpoints", "validation_issue"])
    csv_file(tables / "longitudinal_alignment_positions.csv", alignment, ["patient", "cp", "status"])

    strategies = []
    for group in PLAN["groups"]:
        strategy_file = out / "strategies" / group / "strategy.json"
        if strategy_file.is_file():
            use = read_json(strategy_file)
            strategies.append({key: use[key] for key in (
                "group", "candidate_status", "support_count", "base_skill_sha256", "skill_sha256", "diff_sha256",
            )} | {"strategy_count": len(use["strategies"]), "rejections": use["rejections"]})
    json_file(tables / "strategy_versions.json", strategies)
    behavior = read_if(out / "behavior-results.json", [])
    trace_rows = []
    for position in behavior:
        for item in position["behaviors"]:
            trace_rows.append({**position, "strategy_id": item["id"], "behavior_status": item["status"],
                               "supporting_findings": " ".join(item["supporting_findings"]),
                               "evidence_bound": bool(item.get("evidence_binding"))})
    csv_file(tables / "strategy_trace.csv", trace_rows,
             ["patient", "replicate", "cp", "group", "strategy_id", "behavior_status", "supporting_findings", "evidence_bound"])
    csv_file(tables / "strategy_trace_positions.csv", behavior, ["patient", "replicate", "cp", "group", "status"])

    heldout = read_if(out / "heldout-results.json", [])
    eval_columns = ["patient", "replicate", "cp", "condition", "new_group", "prior_group", "status", "outcome",
                    "evaluator", "both_materially_defective", "new_serious_risk_positions", "prior_serious_risk_positions",
                    "both_serious_risk_positions", "new_bound_serious_claims", "prior_bound_serious_claims",
                    "unbound_risk_claims", "evaluator_disagreement"]
    csv_file(tables / "heldout_comparisons.csv", heldout, eval_columns)
    if (out / "heldout-cross-evaluation.json").is_file():
        csv_file(tables / "heldout_cross_evaluation.csv", read_json(out / "heldout-cross-evaluation.json"), eval_columns)
    patient_summary = []
    for patient in ("ALL", *PLAN["heldout"]):
        for new, prior in PLAN["pairs"]:
            for condition in PLAN["conditions"]:
                eligible = sum(row["cohort"] == "heldout" and row["consumed"] and (
                    patient == "ALL" or row["patient"] == patient) for row in audit_positions)
                selected = [r for r in heldout if (r["new_group"], r["prior_group"], r["condition"])
                            == (new, prior, condition) and (patient == "ALL" or patient == r["patient"])]
                patient_summary.append({
                    "patient": patient, "new_group": new, "prior_group": prior, "condition": condition,
                    "eligible_planned": eligible * len(PLAN["replicates"]), **pair_counts(selected),
                })
    csv_file(tables / "heldout_patient_summary.csv", patient_summary, [
        "patient", "new_group", "prior_group", "condition", "eligible_planned", *pair_counts([]),
    ])
    variation = watch_outcomes(heldout)
    csv_file(tables / "evaluation_condition_disagreement.csv", variation,
             ["patient", "replicate", "cp", "new_group", "prior_group", "pointwise", "longitudinal", "disagrees"])

    trajectories = []
    for phase, glob_pattern in (("generation0", "generation0/*/*/trajectory.json"),
                                ("heldout", "heldout/*/*/*/trajectory.json")):
        for path in sorted(out.glob(glob_pattern)):
            row = read_json(path)
            relative = path.relative_to(out).parts
            trajectories.append({
                "phase": phase, "patient": relative[1],
                "replicate": int(relative[2][1:]) if phase == "heldout" else None,
                "group": relative[3] if phase == "heldout" else "Gen0",
                "model": row["route"]["parameters"]["model"], "status": row["status"],
                "checkpoints": " ".join(r["cp"] for r in row["checkpoints"] if r["transport_status"] == "COMPLETE"),
                "model_turns_complete": sum(r["transport_status"] == "COMPLETE" for r in row["checkpoints"]),
                "contract_review_checkpoints": " ".join(row["contract_review_checkpoints"]),
            })
    csv_file(tables / "trajectory_status.csv", trajectories,
             ["phase", "patient", "replicate", "group", "model", "status", "checkpoints", "model_turns_complete",
              "contract_review_checkpoints"])

    costs = list(cost_rows(out))
    csv_file(tables / "inference_usage.csv", costs,
             ["attempt_path", "model", "status", "http_status", "prompt_tokens", "completion_tokens", "total_tokens",
              "elapsed_seconds", "reported_cost", "currency"])
    buckets = defaultdict(list)
    for row in costs:
        parts = row["attempt_path"].split("/")
        name = "/".join(parts[:4]) if parts[0] == "heldout" else parts[0]
        buckets[(name, row["model"])].append(row)
    cost_summary = []
    for (phase_or_run, model), group in sorted(buckets.items()):
        labels = defaultdict(Decimal)
        for row in group:
            if row["reported_cost"] is not None:
                labels[row["currency"]] += Decimal(row["reported_cost"])
        cost_summary.append({
            "phase_or_run": phase_or_run, "model": model, "physical_attempts": len(group),
            "successful_transport": sum(row["status"] == "COMPLETE" for row in group),
            "usage_available": sum(row["total_tokens"] is not None for row in group),
            "prompt_tokens": sum(row["prompt_tokens"] or 0 for row in group),
            "completion_tokens": sum(row["completion_tokens"] or 0 for row in group),
            "total_tokens": sum(row["total_tokens"] or 0 for row in group),
            "monetary_usage_available": sum(row["reported_cost"] is not None for row in group),
            "reported_cost_by_currency": {currency: str(amount) for currency, amount in labels.items()},
        })
    json_file(tables / "inference_summary.json", cost_summary)

    summary = {
        "audit": [{k: r[k] for k in ("patient", "harness", "consumed_order", "episode_exclusions")} | {
            "frozen_positions": len(r["rows"]), "consumed_positions": len(r["consumed_order"]),
        } for r in audits],
        "smoke": read_if(out / "smoke.json", {}), "feedback": feedback, "strategies": strategies,
        "longitudinal": dict(Counter(row["status"] for row in alignment_rows)),
        "longitudinal_positions": dict(Counter(row["status"] for row in alignment)),
        "behavior": dict(Counter(row["behavior_status"] for row in trace_rows)),
        "heldout": patient_summary,
        "evaluation_condition_disagreement": {"paired": len(variation), "disagrees": sum(r["disagrees"] for r in variation)},
        "trajectory_count": dict(Counter(r["phase"] for r in trajectories)),
        "inference": {"physical_attempts": len(costs),
                      "tokens_reported": sum(row["total_tokens"] or 0 for row in costs),
                      "unknown_usage": sum(row["total_tokens"] is None for row in costs),
                      "monetary_usage_available": sum(row["reported_cost"] is not None for row in costs)},
    }
    json_file(tables / "summary.json", summary)
    return summary


# This is the only ZIP entry point. Raw artifacts remain under the local run root.
RESTRICTED_TEXT = re.compile(
    r"\[姓名已去标识化\]|\[地址已去标识化\]|\[电话已去标识化\]|"
    r"\bSRC-[A-Z0-9]{10,}\b|\b1[3-9][0-9]{9}\b|"
    r'"response_body"\s*:|"raw_assistant_text"\s*:|"original_quote"\s*:'
)


def build_discussion(out):
    report = out / "PAIRWISE_EVOLUTION_PILOT_REPORT_CN.md"
    files = {"PAIRWISE_EVOLUTION_PILOT_REPORT_CN.md": report}
    for path in sorted((out / "tables").glob("*")):
        if path.suffix in {".csv", ".json"}:
            files[f"tables/{path.name}"] = path
    for path in sorted(HERE.glob("*")):
        if path.is_file() and path.suffix in {".py", ".md", ".json"}:
            files[f"pilot-code/{path.name}"] = path
    for path in sorted((HERE / "prompts").glob("*.md")):
        files[f"pilot-code/prompts/{path.name}"] = path
    for path in sorted((out / "freeze").glob("*.prompt.md")):
        files[f"effective-prompts/{path.name}"] = path
    for name in ("decision.system.txt", "decision-skill.md"):
        files[f"effective-prompts/{name}"] = out / "freeze" / name
    for group in PLAN["groups"]:
        for name in ("Decision-Skill.md", "Decision-Skill.diff", "strategy.json"):
            path = out / "strategies" / group / name
            if path.is_file():
                files[f"strategy/{group}/{name}"] = path
    test_receipt = out / "regression-receipt.txt"
    if test_receipt.is_file():
        files["regression-receipt.txt"] = test_receipt
    contents = {}
    for name, path in files.items():
        body = path.read_bytes()
        # The source code intentionally contains redaction signatures.
        if not name.startswith("pilot-code/") and RESTRICTED_TEXT.search(body.decode("utf-8")):
            raise ValueError(f"DISCUSSION_ARTIFACT_REQUIRES_REDACTION:{name}")
        contents[name] = body
    manifest = {name: {"sha256": sha256(body).hexdigest(), "bytes": len(body)} for name, body in contents.items()}
    path = out / "PAIRWISE_EVOLUTION_PILOT_DISCUSSION_DEID.zip"
    with ZipFile(path, "x", compression=ZIP_DEFLATED, compresslevel=8) as bundle:
        for name, body in contents.items():
            bundle.writestr(name, body)
        bundle.writestr("PACKAGE_MANIFEST.json", json.dumps(manifest, indent=2, ensure_ascii=False) + "\n")
    with ZipFile(path) as bundle:
        if bundle.testzip() is not None or set(bundle.namelist()) != set(manifest) | {"PACKAGE_MANIFEST.json"}:
            raise RuntimeError("DISCUSSION_ZIP_INTEGRITY_FAILED")
        for name, row in manifest.items():
            if sha256(bundle.read(name)).hexdigest() != row["sha256"]:
                raise RuntimeError(f"DISCUSSION_ZIP_HASH_MISMATCH:{name}")
    return path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--package", action="store_true")
    args = parser.parse_args(argv)
    out = private_path(args.output)
    print(json.dumps(write_statistics(out), ensure_ascii=False))
    if args.package:
        print(build_discussion(out))


if __name__ == "__main__":
    main()
