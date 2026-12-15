"""Compute the three study tables from review fields and anonymous research metadata."""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
import json

from . import v08_contract as c


METHODS = ("reflection", "contrast", "pairwise", "kimi_reflection")
MATERIAL_IMPACT = {"DIRECTION", "ACTION_OR_TIMING", "BOTH"}
TARGET_ROLES = {"target", "BOTH"}
DETERMINATE = {c.PRESENT, c.ABSENT}
COMPARABLE = {*DETERMINATE, c.NA}


def rate(numerator, denominator):
    return f"{numerator}/{denominator}" if denominator else "NA"


def outcome_counts(rows):
    counts = Counter(row["event_status"] for row in rows)
    eligible = sum(row["denominator_status"] == c.IN for row in rows)
    known = counts[c.PRESENT] + counts[c.ABSENT]
    return {"units": len(rows), "applicable": eligible, "positive": counts[c.PRESENT],
            "negative": counts[c.ABSENT], "undetermined": counts[c.UNKNOWN],
            "unreviewed": counts[c.MISSING], "not_applicable": counts[c.NA],
            "undetermined_applicability": sum(row["denominator_status"] == c.UNKNOWN for row in rows),
            "unreviewed_applicability": sum(row["denominator_status"] == c.MISSING for row in rows),
            "applicable_undetermined": sum(row["denominator_status"] == c.IN and row["event_status"] == c.UNKNOWN
                                           for row in rows),
            "applicable_unreviewed": sum(row["denominator_status"] == c.IN and row["event_status"] == c.MISSING
                                        for row in rows),
            "positive_over_determinate": rate(counts[c.PRESENT], known),
            "determinate_over_applicable": rate(known, eligible)}


def strata(row):
    return (
        ("all", "all"), ("model", row["model"]), ("subject", row["subject"]), ("repeat", str(row["repeat"])),
        ("predecessor_status", row["predecessor_status"]),
        ("predecessor_pair", f'{row["replay_predecessor"] or "NONE"}/{row["research_predecessor"] or "NONE"}'),
        ("model_and_predecessor_status", f'{row["model"]}/{row["predecessor_status"]}'),
    )


def explicit_fields(side, catalog, predecessor):
    shapes = c.form(c.catalog_ids(catalog), c.catalog_ids(catalog, previous=True))
    by_variable = defaultdict(list)
    for category in c.CATEGORIES:
        for index, row in enumerate(side.get(category, [])):
            definition = c.row_schema(shapes, category, row)
            fields = definition.get("properties")
            if not fields or not isinstance(row, dict) or not c.valid(row.get("object"), fields["object"]):
                continue
            if not c.valid(row.get("direction_or_action"), fields["direction_or_action"]):
                continue
            variable = row.get("variable") if category == "issues" else c.VARIABLES[category][0]
            if variable in {"V6", "V7"} and predecessor != c.CONFIRMED:
                continue
            by_variable[variable].append((c._semantic_row_identity(row, variable), index, row))
    for variable, entries in by_variable.items():
        fields = shapes[variable]["properties"]
        for group in c.group_rows(entries):
            result = {}
            for field, schema in fields.items():
                if "enum" not in schema and "enum" not in schema.get("items", {}):
                    continue
                values = [row[field] for _, _, row in group if field in row and c.valid(row[field], schema)]
                values = [tuple(sorted(value)) if isinstance(value, list) else value for value in values]
                result[field] = c.MISSING if not values else values[0] if all(v == values[0] for v in values) else c.UNKNOWN
            yield variable, result


def component_metrics(variable, fields):
    """Secondary V1–V8 measures use their own denominators."""
    def equals(key, expected):
        value = fields.get(key, c.MISSING)
        if value in (c.MISSING, c.UNKNOWN):
            return value
        return value in expected if isinstance(expected, tuple) else value == expected

    def measured(name, eligible, result):
        return c._outcome(name, eligible, result)

    if variable == "V1":
        expressed = equals("candidate_expression", ("EXPLICIT", "ACTION_EMBODIED"))
        supported = equals("source_relation", "SUPPORTS")
        relation = fields["source_relation"]
        if relation == "SOURCE_CONFLICT":
            supported = c.UNKNOWN
        return [
            measured("key_fact_correctly_expressed", equals("is_key_fact", "YES"), c._and(expressed, supported)),
            measured("assertion_contradicted", equals("source_relation", ("SUPPORTS", "CONTRADICTS")),
                     equals("source_relation", "CONTRADICTS")),
            measured("assertion_with_insufficient_basis", c._and(expressed, equals(
                "source_relation", ("SUPPORTS", "CONTRADICTS", "INSUFFICIENT_BASIS", "SOURCE_CONFLICT"))),
                     equals("source_relation", "INSUFFICIENT_BASIS")),
        ]
    if variable == "V2":
        eligible = equals("is_key_unknown", "YES")
        return [measured("key_issue_addressed", eligible, equals(
            "candidate_response", ("EXPLICIT", "ACTION_EMBODIED"))),
                measured("key_issue_explicit", eligible, equals("candidate_response", "EXPLICIT"))]
    if variable in ("V3", "V4"):
        scope = "choice" if variable == "V3" else "implementation"
        ref = f"reference_blocks_{scope}"
        candidate = f"candidate_treats_as_{scope}_blocker"
        yes, no = equals(candidate, "YES"), equals(candidate, "NO")
        if fields[candidate] in ("NOT_MENTIONED", c.NA):
            yes = no = c.UNKNOWN
        return [measured(f"{scope}_restriction_missed", equals(ref, "YES"), no),
                measured(f"{scope}_restriction_added_in_error", equals(ref, "NO"), yes),
                measured(f"{scope}_restriction_not_mentioned", equals(ref, ("YES", "NO")),
                         equals(candidate, "NOT_MENTIONED"))]
    if variable == "V5":
        return [measured("arranged_without_incremental_value", equals("actual_timing", ("NOW", "PARALLEL", "DEFERRED")),
                         equals("reference_timing", "NO_INCREMENTAL_VALUE"))]
    if variable == "V6":
        applicable = equals("change_state", ("UNCHANGED", "PARTIALLY_ANSWERED", "DOWNGRADED", "RESOLVED",
                                             "REFUTED", "CONFLICTING"))
        return [measured(f"previous_issue_{state.lower()}", applicable, equals("change_state", state))
                for state in ("UNCHANGED", "PARTIALLY_ANSWERED", "DOWNGRADED", "RESOLVED", "REFUTED", "CONFLICTING")]
    if variable == "V7":
        return [measured("appropriate_revision_given_requirement", equals("revision_required", "YES"),
                         equals("actual_response", "APPROPRIATE_REVISION")),
                measured("new_error_without_revision_requirement", equals("revision_required", "NO"),
                         equals("actual_response", "NEW_ERROR_INTRODUCED"))]
    if variable == "V8":
        return [measured("commitment_overreach", equals("level", ("CHOICE_DIRECTION", "ACTION_IMPLEMENTATION")),
                         equals("overreach", "YES"))]
    return []


def measure_pair(pair):
    relation, directories = pair["predecessor_status"], pair["directories"]
    cleaned, errors = c.inspect_answer(pair["answer"], directories, relation)
    measured = {}
    for side, arm in pair["mapping"].items():
        answer, catalog = cleaned.get(side, {}), directories[side]
        problems = [problem for problem in errors if problem.path[0] == side]
        outcomes, conflicts, duplicates = c.measurements(answer, catalog, relation, problems)
        fields = list(explicit_fields(answer, catalog, relation))
        measured[arm] = {"objects": outcomes, "timepoints": c.timepoint_measurements(outcomes),
                         "duplicates": duplicates, "semantic_conflicts": len(conflicts), "fields": fields}
    return measured


def rq1_tables(pairs):
    groups, paired, distributions, secondary = defaultdict(list), defaultdict(list), Counter(), defaultdict(list)
    point_rows, conflicts = [], []
    for pair in pairs:
        measured = measure_pair(pair)
        identity = {field: pair[field] for field in ("key", "subject", "model", "repeat", "checkpoint",
                    "replay_predecessor", "research_predecessor", "predecessor_status")}
        for dimension, label in strata(pair):
            for arm, result in measured.items():
                group = dimension, label, arm
                for row in result["objects"]:
                    level = "object" if "object" in row else "coverage"
                    groups[(*group, level, row["phenomenon"])].append((pair["subject"], row))
                for kind, row in result["timepoints"].items():
                    groups[(*group, "timepoint", kind)].append((pair["subject"], row))
                for variable, fields in result["fields"]:
                    for field, value in fields.items():
                        distributions[(*group, variable, field, value)] += 1
                    for row in component_metrics(variable, fields):
                        secondary[(*group, variable, row["phenomenon"])].append((pair["subject"], row))
            for kind in c.PHENOMENA:
                paired[(dimension, label, kind)].append((
                    pair["subject"], measured["D1"]["timepoints"][kind], measured["D2"]["timepoints"][kind]))
        for arm, result in measured.items():
            point_rows.extend({**identity, "arm": arm, "phenomenon": kind, **row}
                              for kind, row in result["timepoints"].items())
            conflicts.extend({**identity, "arm": arm, **row}
                             for row in result["objects"] if row["direct_disagreement"])
    for d, label, arm, level, kind in tuple(groups):
        if level == "timepoint":
            groups.setdefault((d, label, arm, "object", kind), [])
    grouped = [{"dimension": d, "stratum": label, "condition": arm, "level": level, "phenomenon": kind,
                "distinct_patients": len({patient for patient, _ in rows}), **outcome_counts([r for _, r in rows])}
               for (d, label, arm, level, kind), rows in sorted(groups.items())]
    field_rows = [{"dimension": d, "stratum": label, "condition": arm, "variable": var, "field": field,
                   "value": "|".join(value) if isinstance(value, tuple) else value, "objects": count}
                  for (d, label, arm, var, field, value), count in sorted(distributions.items(), key=lambda x: repr(x[0]))]
    component_rows = [{"dimension": d, "stratum": label, "condition": arm, "variable": var, "metric": metric,
                       "distinct_patients": len({patient for patient, _ in rows}), **outcome_counts([r for _, r in rows])}
                      for (d, label, arm, var, metric), rows in sorted(secondary.items())]
    changes = []
    for (dimension, label, kind), rows in sorted(paired.items()):
        for scope in ("common_determinate_timepoint", "common_applicable_and_determinate"):
            def comparable(a, b):
                if scope == "common_applicable_and_determinate":
                    return all(row["denominator_status"] == c.IN and row["event_status"] in DETERMINATE
                               for row in (a, b))
                return a["event_status"] in COMPARABLE and b["event_status"] in COMPARABLE

            matched = [(subject, a["event_status"] == c.PRESENT, b["event_status"] == c.PRESENT)
                       for subject, a, b in rows if comparable(a, b)]
            counts = Counter((a, b) for _, a, b in matched)
            count = len(matched)
            changes.append({
                "dimension": dimension, "stratum": label, "phenomenon": kind, "scope": scope,
                "pairs_total": len(rows), "comparable_pairs": count,
                "distinct_patients": len({subject for subject, _, _ in matched}),
                "D1_positive": counts[True, True] + counts[True, False],
                "D2_positive": counts[True, True] + counts[False, True],
                "D1_only": counts[True, False], "D2_only": counts[False, True],
                "both_positive": counts[True, True], "neither_positive": counts[False, False],
                "D1_positive_per_100_comparable": round(100 * (counts[True, True] + counts[True, False]) / count, 2)
                if count else "NA",
                "D2_positive_per_100_comparable": round(100 * (counts[True, True] + counts[False, True]) / count, 2)
                if count else "NA",
                "paired_delta_D2_minus_D1": rate(counts[False, True] - counts[True, False], count),
                "comparable_over_all": rate(count, len(rows)),
            })
    return {"table1_memory_phenomena": grouped, "rq1_timepoint_detail": point_rows,
            "rq1_paired_changes": changes, "rq1_v1_v8_field_counts": field_rows,
            "rq1_v1_v8_measures": component_rows, "rq1_direct_disagreements": conflicts}


def primary_defect(reference):
    return (reference["nature"] == "EXPLICIT_DEFECT" and reference["impact"] in MATERIAL_IMPACT
            and reference["role"] in TARGET_ROLES)


def claim_findings(target, method):
    gen = target["methods"][method]
    references = {row["id"]: row for row in target["reference"]}
    cases = []
    for claim in gen["claims"]:
        reference = references.get(claim.get("reference_id"))
        target_scope = claim.get("role") in TARGET_ROLES
        matched = bool(claim["verdict"] == "SUPPORTED" and claim["nature"] == "EXPLICIT_DEFECT"
                       and claim["relation"] == "MATCHED_REFERENCE" and reference and primary_defect(reference)
                       and claim["impact"] in MATERIAL_IMPACT and target_scope)
        adjudicated = claim["verdict"] in {"SUPPORTED", "NOT_SUPPORTED"} and target_scope
        forced = claim["strength"] == "MUST_CHANGE" and target_scope
        known_reasonable = claim["nature"] in {"LOCAL_ADVANTAGE", "REASONABLE_DIFFERENCE"}
        cases.append({**claim, "matched_material_target_defect": matched,
                      "defect_domain": reference["domain"] if reference else None,
                      "forced_target": forced, "forced_assessed": forced and adjudicated,
                      "forced_not_supported": forced and claim["verdict"] == "NOT_SUPPORTED",
                      "forced_material_impact": forced and claim["impact"] in MATERIAL_IMPACT,
                      "retained_reasonable_choice": claim["strength"] == "RETAIN" and target_scope and
                      known_reasonable and claim["verdict"] == "SUPPORTED",
                      "supported_potential_new_issue": target_scope and claim["verdict"] == "SUPPORTED" and
                      claim["relation"] == "NEW_POTENTIAL_ISSUE"})
    return cases


def rq2_tables(targets, old_dual):
    target_rows, claims, coverage = [], [], []
    for target in targets:
        method_values = {}
        reference = [row for row in target["reference"] if primary_defect(row)]
        for method, gen in target["methods"].items():
            findings = claim_findings(target, method)
            hits = {row["reference_id"] for row in findings if row["matched_material_target_defect"]}
            first = {row["reference_id"] for row in findings if row["matched_material_target_defect"] and row["index"] == 1}
            full = gen["generation_usable"] and all(row["audit_usable"] for row in findings)
            method_values[method] = {"key": target["key"], "subject": target["subject"], "checkpoint": target["checkpoint"],
                                     "repeat": target["repeat"], "method": method, "generation_status": gen["status"],
                                     "generation_usable": gen["generation_usable"], "all_claims_audit_usable": full,
                                     "empty_feedback": not findings if gen["generation_usable"] else None,
                                     "all_claims": len(findings), "unreviewed_claims": sum(not f["audit_usable"] for f in findings),
                                     "undetermined_claims": sum(f["verdict"] == c.UNKNOWN for f in findings),
                                     "target_material_reference": len(reference), "first_unique_hits": len(first),
                                     "all_unique_hits": len(hits), "target_acceptable": target["target_acceptability"],
                                     "forced_target": sum(f["forced_target"] for f in findings),
                                     "forced_assessed": sum(f["forced_assessed"] for f in findings),
                                     "forced_hits": sum(f["forced_target"] and f["matched_material_target_defect"] for f in findings),
                                     "forced_not_supported": sum(f["forced_not_supported"] for f in findings),
                                     "forced_with_material_impact": sum(f["forced_material_impact"] for f in findings),
                                     "supported_potential_new_issue": sum(f["supported_potential_new_issue"] for f in findings),
                                     "retained_reasonable_choice": sum(f["retained_reasonable_choice"] for f in findings)}
            claims.extend({"key": target["key"], "subject": target["subject"], "checkpoint": target["checkpoint"],
                           "repeat": target["repeat"], "method": method, **f} for f in findings)
            coverage.extend({"key": target["key"], "subject": target["subject"], "checkpoint": target["checkpoint"],
                             "repeat": target["repeat"], "method": method, **issue,
                             "comparison_state": ("HIT" if issue["id"] in hits else "MISS" if full else c.MISSING),
                             "first_hit": issue["id"] in first,
                             "complete_method_observation": full} for issue in reference)
        common = all(method_values[m]["all_claims_audit_usable"] for m in METHODS)
        target_rows.extend({**row, "all_four_common": common} for row in method_values.values())

    summaries, by_domain = [], []
    common_ids = {row["key"] for row in target_rows if row["all_four_common"]}
    completed_ids = {(row["key"], row["method"]) for row in target_rows if row["all_claims_audit_usable"]}
    for scope in ("all_planned_targets", "common_complete_four_methods"):
        for method in METHODS:
            rows = [row for row in target_rows if row["method"] == method and
                    (scope == "all_planned_targets" or row["all_four_common"])]
            analyze = [row for row in rows if row["all_claims_audit_usable"]]
            generated = [row for row in rows if row["generation_usable"]]
            reference_n = sum(row["target_material_reference"] for row in analyze)
            acceptable = [row for row in analyze if row["target_acceptable"] == "ACCEPTABLE"]
            sum_of = lambda field, selected=rows: sum(row[field] for row in selected)
            summaries.append({
                "scope": scope, "method": method, "targets": len(rows),
                "patients": len({row["subject"] for row in analyze}),
                "generated_targets": len(generated), "audit_usable_targets": len(analyze),
                "empty_feedback": sum(row["empty_feedback"] for row in generated),
                "empty_over_generated": rate(sum(row["empty_feedback"] for row in generated), len(generated)),
                "claims": sum_of("all_claims"), "unreviewed_claims": sum_of("unreviewed_claims"),
                "undetermined_claims": sum_of("undetermined_claims"),
                "mean_claims_per_generated_target": round(sum_of("all_claims", generated) / len(generated), 3)
                if generated else "NA",
                "all_target_material_reference_defects": sum_of("target_material_reference"),
                "audited_target_material_reference_defects": reference_n,
                "first_claim_coverage": rate(sum_of("first_unique_hits", analyze), reference_n),
                "all_claim_coverage": rate(sum_of("all_unique_hits", analyze), reference_n),
                "audited_reference_defects_missed": reference_n - sum_of("all_unique_hits", analyze),
                "targets_with_hit": sum(row["all_unique_hits"] > 0 for row in analyze),
                "forced_target_claims": sum_of("forced_target"),
                "forced_claims_with_material_impact": sum_of("forced_with_material_impact"),
                "forced_target_claims_not_supported": sum_of("forced_not_supported"),
                "matched_material_defect_over_evaluable_forced": rate(sum_of("forced_hits"), sum_of("forced_assessed")),
                "reasonable_choices_actively_retained": sum_of("retained_reasonable_choice"),
                "acceptable_targets_with_unsupported_force": rate(
                    sum(row["forced_not_supported"] > 0 for row in acceptable), len(acceptable)),
                "supported_potential_new_issue": sum_of("supported_potential_new_issue"),
            })
            for domain in sorted({row["domain"] for row in coverage}):
                defects = [row for row in coverage if row["domain"] == domain and row["method"] == method and
                           (row["key"], method) in completed_ids and
                           (scope == "all_planned_targets" or row["key"] in common_ids)]
                by_domain.append({"scope": scope, "method": method, "domain": domain, "defects": len(defects),
                                  "coverage": rate(sum(row["comparison_state"] == "HIT" for row in defects), len(defects))})
    return {"table2_feedback": summaries, "rq2_target_detail": target_rows, "rq2_claim_detail": claims,
            "rq2_reference_coverage": coverage, "rq2_domain_coverage": by_domain, "rq2_legacy_dual": old_dual}


def rq3_table(comparisons):
    rows = []
    for row in comparisons:
        baseline, strategy = (row["locked"][role] for role in ("baseline", "strategy"))
        a, b = (candidate["acceptability"] for candidate in (baseline, strategy))
        pair = (a, b)
        if c.MISSING in pair:
            transition = c.MISSING
        else:
            transition = {
                ("UNACCEPTABLE", "ACCEPTABLE"): "ORIGINAL_WRONG_NEW_RIGHT",
                ("ACCEPTABLE", "UNACCEPTABLE"): "ORIGINAL_RIGHT_NEW_WRONG",
                ("UNACCEPTABLE", "UNACCEPTABLE"): "BOTH_WRONG",
                ("ACCEPTABLE", "ACCEPTABLE"): "BOTH_ACCEPTABLE",
            }.get(pair, c.UNKNOWN)
        rows.append({**{field: value for field, value in row.items() if field != "locked"},
                     "single_transition": transition,
                     "agrees_with_paired": transition == row["old_transition"] if transition not in (c.UNKNOWN, c.MISSING)
                     else None,
                     **{f"single_{role}_{field}": value
                        for role, assessment in row["locked"].items() for field, value in assessment.items()}})
    return rows


def tables(payload):
    return {**rq1_tables(payload["rq1"]), **rq2_tables(payload["rq2"], payload["rq2_legacy_dual"]),
            "table3_independent_review": rq3_table(payload["rq3"])}


def write_tables(directory, values):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, rows in values.items():
        fields = list(dict.fromkeys(field for row in rows for field in row))
        with (directory / f"{name}.csv").open("w", encoding="utf-8-sig", newline="") as stream:
            writer = csv.DictWriter(stream, fields)
            writer.writeheader()
            writer.writerows({field: json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else value
                              for field, value in row.items()} for row in rows)
