"""Export locked answers, development metrics and independent clinical reference tallies."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from itertools import combinations
from pathlib import Path

from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256

from .study_reference import reference_panels
from .study_review import ReviewLedger, check_id, confirmation_targets, read, write_once

UNRATED = {None, "UNDETERMINED", "UNCERTAIN", "NOT_APPLICABLE"}
RATINGS = {"CORRECT", "PARTIAL", "ERROR"}
PRESENCE = {"PRESENT", "ABSENT"}
# Development rates use determinate judgments. The ratings table retains all response categories.
MATERIAL_METRICS = (
    ("valid_cp_rate", "checkpoint", "validity", RATINGS, {"CORRECT"}),
    ("over_segmentation_rate", "checkpoint", "granularity",
     {"APPROPRIATE", "MERGE", "DUPLICATE", "SPLIT"}, {"MERGE", "DUPLICATE"}),
    ("under_segmentation_rate", "checkpoint", "granularity",
     {"APPROPRIATE", "MERGE", "DUPLICATE", "SPLIT"}, {"SPLIT"}),
    ("source_accuracy", "evidence", "source", RATINGS, {"CORRECT"}),
    ("availability_accuracy", "evidence", "availability", RATINGS, {"CORRECT"}),
    ("packet_contamination_rate", "packet", "contamination", PRESENCE, {"PRESENT"}),
    ("decision_answer_leakage_rate", "packet", "leakage", PRESENCE, {"PRESENT"}),
    ("packet_key_evidence_omission_rate", "packet", "key_omission", PRESENCE, {"PRESENT"}),
    ("valid_cp_linkage_rate", "link", "continuity", RATINGS, {"CORRECT"}),
    ("longitudinal_discontinuity_rate", "link", "continuity", RATINGS, {"ERROR"}),
    ("evidence_change_validity", "change", "validity", RATINGS, {"CORRECT"}),
    ("episode_level_completeness", "episode", "completeness", RATINGS, {"CORRECT"}),
)


def ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "value": numerator / denominator if denominator else None}


def _category(value):
    return "NOT_EVALUATED" if value is None or value == "" else value


def _rated(rows):
    for delivery in rows:
        response = delivery["response"]
        targets = delivery["payload"]["targets"]
        binding = delivery["binding"]
        for target in targets:
            alias = target["id"]
            yield {"reviewer": delivery["reviewer"], "patient": delivery["patient"], "episode": delivery["episode"],
                   "checkpoint": delivery["checkpoint"], "assignment": delivery["assignment"],
                   "mode": delivery["mode"], "kind": target["kind"], "subject": binding["target_ids"][alias],
                   "packet_sha256": delivery["payload"]["packet_sha256"], "target_sha256": binding["target_hashes"][alias],
                   "questions": next(row["questions"] for row in delivery["payload"]["form"] if row["id"] == alias),
                   "pair_order": binding["rsi_order"].get(alias),
                   "answers": response["answers"][alias] if response else {}}


def _rates(targets):
    metrics = {}
    for name, kind, field, determinate, positive in MATERIAL_METRICS:
        counts = Counter(_category(row["answers"].get(field))
                         for row in targets if row["mode"] == "material" and row["kind"] == kind)
        metrics[name] = {**ratio(sum(counts[value] for value in positive), sum(counts[value] for value in determinate)),
                         "unit": kind, "ratings": dict(counts), "denominator_categories": sorted(determinate)}
    audits = [row["answers"] for row in targets if row["mode"] == "material" and row["kind"] == "evidence"]
    both = [row for row in audits if row.get("source") in RATINGS and row.get("availability") in RATINGS]
    metrics["source_and_availability_accuracy"] = {
        **ratio(sum(row["source"] == row["availability"] == "CORRECT" for row in both), len(both)),
        "unit": "evidence", "sampled_evidence_ratings": len(audits),
    }
    definite = [row for row in audits if row.get("key_evidence") == "YES"
                and row.get("released") in {"RELEASED", "OMITTED"}]
    metrics["key_evidence_omission_rate"] = {
        **ratio(sum(row["released"] == "OMITTED" for row in definite), len(definite)),
        "unit": "evidence", "sampled_evidence_ratings": len(audits),
        "eligibility": dict(Counter(_category(row.get("key_evidence")) for row in audits)),
        "release": dict(Counter(_category(row.get("released")) for row in audits if row.get("key_evidence") == "YES")),
    }
    return metrics


def _agreement(targets):
    units = defaultdict(dict)
    for row in targets:
        if row["mode"] not in {"material", "mechanism"}:
            continue
        for question in row["questions"]:
            if question["kind"] != "choice":
                continue
            item = question["id"]
            key = (row["mode"], row["kind"], item, row["patient"], row["episode"], row["checkpoint"],
                   row["packet_sha256"], row["subject"], row["target_sha256"])
            units[key][row["reviewer"]] = row["answers"].get(item)
    tables = defaultdict(Counter)
    exclusions = Counter()
    for unit, ratings in units.items():
        for (reviewer_a, a), (reviewer_b, b) in combinations(sorted(ratings.items()), 2):
            key = (*unit[:3], reviewer_a, reviewer_b)
            if a in UNRATED or b in UNRATED:
                exclusions[key] += 1
            else:
                tables[key][a, b] += 1
    records = []
    for key in sorted(set(tables) | set(exclusions)):
        pairs = tables[key]
        n = sum(pairs.values())
        agreed = sum(count for (a, b), count in pairs.items() if a == b)
        left, right = Counter(), Counter()
        for (a, b), count in pairs.items():
            left[a] += count
            right[b] += count
        expected = sum(left[c] * right[c] for c in left) / (n * n) if n else None
        kappa = (agreed / n - expected) / (1 - expected) if n and expected < 1 else None
        records.append(dict(zip(("mode", "kind", "question", "reviewer_a", "reviewer_b"), key, strict=True),
                       paired_agreement=ratio(agreed, n), unrated_pairs=exclusions[key], cohen_kappa=kappa,
                       table=[{"a": a, "b": b, "count": count} for (a, b), count in sorted(pairs.items())]))
    return records


def _match_roster(candidate_ids, roster, pairs, unmatched, *, one_to_one):
    roster_ids = {row["id"] for row in roster}
    for rows, fields in ((pairs, {"candidate", "reference", "basis"}), (unmatched, {"candidate", "basis"})):
        if not isinstance(rows, list) or any(set(row) != fields or not isinstance(row["basis"], str)
                                             or not row["basis"].strip() for row in rows):
            raise ValueError("EVENT_MATCH_REQUIRES_EXPLICIT_BASIS")
    aligned = {(row["candidate"], row["reference"]) for row in pairs}
    matched_candidates = {candidate for candidate, _ in aligned}
    covered = {reference for _, reference in aligned}
    absent = {row["candidate"] for row in unmatched}
    if (len(aligned) != len(pairs) or len(absent) != len(unmatched) or matched_candidates & absent
            or (matched_candidates | absent) - candidate_ids or covered - roster_ids
            or one_to_one and (len(aligned) != len(covered) or len(aligned) != len(matched_candidates))):
        raise ValueError("INVALID_OR_DUPLICATE_EVENT_MATCH")
    return covered, matched_candidates | absent == candidate_ids


def event_scores(rows, matches):
    """Score against the independent event and decision opportunity rosters."""
    by_assignment = {row["assignment"]: row for row in rows}
    reports = []
    for match in matches:
        required = {"origin_assignment", "material_assignment", "adjudicator", "event_matches", "unmatched_events"}
        opportunities = {"opportunity_matches", "unmatched_checkpoints"}
        if set(match) not in (required, required | opportunities):
            raise ValueError("INVALID_EVENT_MATCH_INPUT")
        check_id(match["adjudicator"])
        origin = by_assignment[match["origin_assignment"]]
        material = by_assignment[match["material_assignment"]]
        if (origin["mode"] != "origin" or material["mode"] != "material"
                or not origin["response"] or not material["response"]
                or len({origin["reviewer"], material["reviewer"], match["adjudicator"]}) != 3
                or any(origin[key] != material[key] for key in ("patient", "episode"))
                or origin["payload"]["packet_sha256"] != material["payload"]["packet_sha256"]):
            raise ValueError("INDEPENDENT_MATCHED_ORIGIN_AND_MATERIAL_RESPONSES_REQUIRED")
        raw = origin["response"]["answers"]["origin"]
        candidates = material["payload"]["targets"]
        event_ids = {row["id"] for row in candidates if row["kind"] == "management_event"}
        checkpoint_ids = {row["id"] for row in candidates if row["kind"] == "checkpoint"}
        events = raw.get("events", [])
        covered, all_predictions_judged = _match_roster(
            event_ids, events, match["event_matches"], match["unmatched_events"], one_to_one=True)
        tp, event_count = len(covered), len(events)
        precision = ratio(tp, len(event_ids)) if all_predictions_judged else None
        recall = ratio(tp, event_count) if raw["coverage"] == "EXHAUSTIVE" and all_predictions_judged else None
        f1 = ratio(2 * tp, len(event_ids) + event_count) if recall is not None else None
        opportunity_count, missing, omitted = None, None, None
        if opportunities <= match.keys():
            roster = raw.get("opportunities", [])
            covered, all_checkpoints_judged = _match_roster(
                checkpoint_ids, roster, match["opportunity_matches"], match["unmatched_checkpoints"], one_to_one=False)
            opportunity_count = len(roster)
            if raw.get("opportunity_coverage") == "EXHAUSTIVE" and all_checkpoints_judged:
                omitted = [row for row in roster if row["id"] not in covered]
                missing = ratio(len(omitted), opportunity_count)
        reports.append({"patient": origin["patient"], "episode": origin["episode"],
                        "matched": tp, "event_reference_count": event_count, "candidate_event_count": len(event_ids),
                        "candidate_cp_count": len(checkpoint_ids),
                        "false_positive_events": len(event_ids) - tp if precision is not None else None,
                        "false_negative_events": event_count - tp if recall is not None else None,
                        "reference_coverage": raw["coverage"], "all_predictions_judged": all_predictions_judged,
                        "reference_status": "DEVELOPMENT_SINGLE_ORIGIN_REVIEW",
                        "actual_management_precision": precision, "actual_management_recall": recall, "actual_management_f1": f1,
                        "opportunity_reference_count": opportunity_count,
                        "opportunity_reference_coverage": raw.get("opportunity_coverage"),
                        "missing_decision_opportunity_rate": missing, "omitted_opportunities": omitted, "matching": match})
    return reports


def analyze(rows, matches=()):
    rows = list(rows)
    targets = list(_rated(rows))
    assessed = [row for row in rows if not row["payload"].get("engineering_qa", False)]
    included = {row["assignment"] for row in assessed}
    assessed_targets = [row for row in targets if row["assignment"] in included]
    events = event_scores(assessed, matches)
    audited_patients = defaultdict(list)
    for row in events:
        audited_patients[row["patient"]].append(row["omitted_opportunities"])
    completed = [groups for groups in audited_patients.values() if all(group is not None for group in groups)]
    return {"definitions": "PDAC21-development-descriptive-4",
            "engineering_qa_assignments": len(rows) - len(assessed),
            "material_metrics": _rates(assessed_targets),
            "event_matches": events,
            "patients_with_missing_opportunities": ratio(sum(any(groups) for groups in completed), len(completed)),
            "agreement": _agreement(assessed_targets),
            **reference_panels(assessed),
            "target_answers": targets,
            "assignments": rows}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--matches", type=Path, help="Adjudicated event matching records")
    actions.add_argument("--proposals", choices=("confirmation", "uncertainty"))
    parser.add_argument("--license", type=Path, help="Exact license or projection for confirmation proposals")
    args = parser.parse_args(argv)
    if not args.ledger.is_file():
        parser.error("a populated review ledger is required")
    with closing(ReviewLedger(args.ledger)) as ledger:
        rows = list(ledger.collected())
    if args.proposals:
        if args.license is None:
            parser.error("--license is required with --proposals")
        from .study_review import licensed_content
        source = read(args.license)
        license = licensed_content(source.get("license", source))
        result = {"license": license,
                  "targets": confirmation_targets(rows, canonical_sha256(license), args.proposals)}
    else:
        result = analyze(rows, read(args.matches) if args.matches else ())
    write_once(args.output, canonical_json(result) + "\n")


if __name__ == "__main__":
    main()
