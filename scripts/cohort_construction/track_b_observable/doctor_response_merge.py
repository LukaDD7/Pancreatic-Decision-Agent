"""Merge offline physician exports. Only the researcher-side key resolves A/B."""

from __future__ import annotations

import argparse
from collections import defaultdict
import hashlib
import json
from pathlib import Path


LABELS = ("A", "B")
REVIEWER_ALIASES = {"R01": "reviewer-01", "R02": "reviewer-02"}


def normalize_candidates(value):
    candidates = {label: {} for label in LABELS}
    conflict = False

    def add(label, row):
        nonlocal conflict
        for key, item in row.items():
            if key == "candidate":
                continue
            if key in candidates[label] and candidates[label][key] != item:
                conflict = True
            else:
                candidates[label][key] = item

    original = value.get("candidate_assessments")
    if isinstance(original, list):
        for row in original:
            if isinstance(row, dict) and row.get("candidate") in LABELS:
                add(row["candidate"], row)
    elif isinstance(original, dict):
        for label in LABELS:
            if isinstance(original.get(label), dict):
                add(label, original[label])
    for record in (value, original, value.get("review")):
        if not isinstance(record, dict):
            continue
        for label in LABELS:
            prefix = label + "_"
            add(label, {key[len(prefix):]: item for key, item in record.items() if key.startswith(prefix)})
    return candidates, conflict


def _complete(candidates):
    return all(any(isinstance(row.get(key), str) and row[key].strip() for key in ("acceptability", "ok"))
               for row in candidates.values())


def merge_responses(folder, key):
    version = key.get("form_version") or key["version"]
    if key.get("version", version) != version:
        raise ValueError("RESEARCHER_KEY_FORM_VERSION_CONFLICT")
    assignments = {}
    for reviewer, items in key["reviewer_mapping"].items():
        for row in items:
            identity = row["material_id"], reviewer
            if identity in assignments:
                raise ValueError("RESEARCHER_KEY_ASSIGNMENT_DUPLICATE")
            assignments[identity] = row

    records, duplicates = [], defaultdict(list)
    for path in sorted(folder.glob("*.json")):
        raw = path.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        record = {"source_file": path.name, "source_sha256": digest}
        records.append(record)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            value = None
        if not isinstance(value, dict):
            record["status"] = "RESPONSE_INVALID"
            continue
        record["response"] = value
        form_version = value.get("form_version", value.get("version"))
        initial = value.get("initial_assessment") or value.get("initial") or {}
        if not isinstance(initial, dict):
            initial = {}
        reviewer = value.get("reviewer_code") or initial.get("reviewer_code") or initial.get("reviewer")
        reviewer = REVIEWER_ALIASES.get(reviewer, reviewer) if isinstance(reviewer, str) else None
        material = value.get("material_id") or initial.get("packet")
        assignment = assignments.get((material, reviewer)) if isinstance(material, str) else None
        candidates, conflict = normalize_candidates(value)
        record["normalized_form_version"] = form_version
        record["normalized_candidate_assessments"] = candidates
        if "form_version" in value and "version" in value and value["form_version"] != value["version"]:
            status = "RESPONSE_FORM_VERSION_CONFLICT"
        elif form_version != version:
            status = "FORM_VERSION_MISMATCH"
        elif not assignment:
            status = "UNMATCHED_MATERIAL_OR_REVIEWER"
        elif (not isinstance(value.get("material_sha256"), str)
              or value["material_sha256"] != assignment["payload_sha256_by_review"].get(reviewer)):
            status = "CONTENT_HASH_MISMATCH"
        elif assignment.get("package_version") and value.get("package_version") != assignment["package_version"]:
            status = "PACKAGE_VERSION_MISMATCH"
        elif assignment.get("presentation_order") and value.get("presentation_order") != assignment["presentation_order"]:
            status = "PRESENTATION_ORDER_MISMATCH"
        elif conflict:
            status = "CANDIDATE_FIELD_CONFLICT"
        elif not _complete(candidates):
            status = "MISSING_CANDIDATE_ASSESSMENT"
        else:
            status = "MATCHED"
            record["candidate_assessments_by_study_role"] = {
                assignment["candidate_map"][label]: candidates[label] for label in LABELS}
            record["material_binding"] = {field: assignment[field] for field in (
                "checkpoint", "package_version", "material_id",
            ) if field in assignment}
            duplicates[(material, reviewer, form_version, value["material_sha256"])].append(record)
        record["status"] = status

    for matching in duplicates.values():
        if len(matching) < 2:
            continue
        conflict = len({row["source_sha256"] for row in matching}) > 1
        for index, row in enumerate(matching):
            if conflict or index:
                row["status"] = "DUPLICATE_CONFLICT" if conflict else "DUPLICATE_IDENTICAL"
                row.pop("candidate_assessments_by_study_role")
    return {"form_version": version, "records": records}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("responses", type=Path)
    parser.add_argument("researcher_key", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    key = json.loads(args.researcher_key.read_bytes())
    result = merge_responses(args.responses, key)
    args.output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
