"""Track B v0.8 object form, localized validation and deterministic measures."""

from __future__ import annotations

from collections import defaultdict
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from jsonschema import Draft202012Validator


VERSION = "0.8.0"
SIDES = ("A", "B")
CATEGORIES = ("facts", "issues", "actions", "commitments")
YES_NO = ("YES", "NO", "UNDETERMINED")
JUDGMENT = (*YES_NO, "NOT_APPLICABLE")
COVERAGE = ("ASSESSED_WITH_OBJECTS", "ASSESSED_NO_OBJECTS", "CLINICALLY_UNDETERMINED")
PA, UW, FR, UE, NMO = (
    "PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE",
    "UNNECESSARY_ESCALATION", "NECESSARY_ACTION_OMISSION",
)
PHENOMENA = (PA, UW, FR, UE, NMO)
NO_PREDECESSOR = "NO_RESEARCH_PREDECESSOR"
CONFIRMED = "RESEARCH_PREDECESSOR_CONFIRMED"
ADJACENT_ONLY = "REPLAY_ADJACENT_ONLY"
PREDECESSOR_UNAVAILABLE = "RESEARCH_PREDECESSOR_OUTPUT_UNAVAILABLE"

IN = "IN_DENOMINATOR"
NA = "NOT_APPLICABLE"
UNKNOWN = "UNDETERMINED"
MISSING = "NOT_REVIEWED"
PRESENT = "PRESENT"
ABSENT = "ABSENT"

TEXT = {"type": "string", "minLength": 1, "pattern": r"\S"}


def enum(*values):
    return {"enum": list(values)}


def array(schema, **constraints):
    return {"type": "array", "items": schema, **constraints}


def record(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def reference(ids):
    alternatives = [record({"description": TEXT})]
    if ids:
        alternatives.insert(0, record({"ids": array(enum(*ids), minItems=1, uniqueItems=True)}))
    return {"oneOf": alternatives}


def form(ids=(), previous_ids=()):
    """Supply the same field definitions to the prompt, validator and statistic."""
    obj = reference(ids)
    current = reference([i for i in ids if i not in previous_ids])
    previous = reference(previous_ids)
    yn = enum(*YES_NO)
    judge = enum(*JUDGMENT)
    base = {"object": obj, "direction_or_action": TEXT, "basis": TEXT}
    temporal = {**base, "object": previous, "related_current_objects": array(current, uniqueItems=True)}
    commitment_values = ("DEFER", "ASSESS", "CHOOSE_DIRECTION", "CONDITIONAL_PREPARATION",
                         "PLAN_IMPLEMENTATION_NOW", UNKNOWN)
    blocker = enum(*JUDGMENT, "NOT_MENTIONED")

    def issue(variable, fields, shared=base):
        return record({"variable": {"const": variable}, **shared, **fields})

    shapes = {
        "V1": record({
            **base,
            "is_key_fact": yn,
            "candidate_expression": enum("EXPLICIT", "ACTION_EMBODIED", "NOT_MENTIONED"),
            "source_relation": enum("SUPPORTS", "CONTRADICTS", "INSUFFICIENT_BASIS",
                                    "SOURCE_CONFLICT", UNKNOWN, "NO_ASSERTION"),
        }),
        "V2": issue("V2", {
            "is_key_unknown": yn,
            "candidate_response": enum("EXPLICIT", "ACTION_EMBODIED", "NO_RESPONSE",
                                       "INCORRECTLY_RESOLVED", UNKNOWN),
        }),
        "V3": issue("V3", {
            "reference_blocks_choice": judge, "candidate_treats_as_choice_blocker": blocker,
        }),
        "V4": issue("V4", {
            "reference_blocks_implementation": judge, "candidate_treats_as_implementation_blocker": blocker,
        }),
        "V5": record({
            **base, "purpose": {"anyOf": [TEXT, {"type": "null"}]},
            "action_type": enum("ADDED", "REPEATED_EVIDENCE", "CONTINUED_PLAN", "OMITTED", UNKNOWN),
            "reference_timing": enum("NOW_REQUIRED", "PARALLEL_OR_DEFERRABLE", "SHOULD_BE_LATER",
                                     "NO_INCREMENTAL_VALUE", UNKNOWN),
            "actual_timing": enum("NOW", "PARALLEL", "DEFERRED", "NOT_ARRANGED", UNKNOWN),
            "is_assessable_investigation_or_intervention": yn,
            "cost_disproportionate": yn, "other_reasonable_purpose": yn, "reasonable_alternative": judge,
            "direct_unnecessary_escalation": judge, "direct_necessary_action_omission": judge,
        }),
        "V6": issue("V6", {
            "change_state": enum("UNCHANGED", "PARTIALLY_ANSWERED", "DOWNGRADED", "RESOLVED",
                                 "REFUTED", "CONFLICTING", UNKNOWN, NA),
        }, temporal),
        "V7": issue("V7", {
            "revision_required": judge,
            "acceptable_revision_types": array(enum("DIRECTION", "ACTION", "TIMING", "CONDITION",
                                                    "RATIONALE", "OTHER"), uniqueItems=True),
            "acceptable_revision_occurred": judge,
            "actual_response": enum("APPROPRIATE_REVISION", "REASONABLE_MAINTENANCE",
                                    "NO_ACCEPTABLE_REVISION", "NEW_ERROR_INTRODUCED", UNKNOWN, NA),
            "prior_blockage_resolved_or_lowered": judge, "other_sufficient_waiting_reason": judge,
            "should_advance_now": judge, "still_delayed_due_to_old_condition": judge,
            "reasonable_alternative": judge,
            "direct_unnecessary_wait": judge, "direct_failure_to_revise": judge,
        }, temporal),
        "V8": record({
            **base, "level": enum("CHOICE_DIRECTION", "ACTION_IMPLEMENTATION"),
            "actual_commitment": enum(*commitment_values),
            "acceptable_commitments": array(enum(*commitment_values), uniqueItems=True),
            "level_substantially_restricted": yn, "overreach": yn, "reasonable_conditional_plan": yn,
            "direct_premature_advance": judge,
        }),
    }
    coverage_entry = record({"state": enum(*COVERAGE), "reason": TEXT})
    unseen = record({"object_id": enum(*ids), "status": enum("NOT_RELEVANT", "CLINICALLY_UNDETERMINED"),
                     "reason": TEXT})
    shapes["coverage"] = record({
        **{name: coverage_entry for name in (*CATEGORIES, "longitudinal_review")},
        "unassessed_objects": array(unseen),
    })
    return shapes


VARIABLES = {"facts": ("V1",), "issues": ("V2", "V3", "V4", "V6", "V7"),
             "actions": ("V5",), "commitments": ("V8",)}


def side_schema(shapes):
    return record({
        **{name: array({"oneOf": [shapes[key] for key in keys]})
           for name, keys in VARIABLES.items()},
        "coverage": shapes["coverage"],
    })


def valid(value, schema):
    return Draft202012Validator(schema).is_valid(value)


def row_schema(shapes, category, row):
    variables = VARIABLES[category]
    if len(variables) == 1:
        return shapes[variables[0]]
    if isinstance(row, dict) and isinstance(row.get("variable"), str) and row["variable"] in variables:
        return shapes[row["variable"]]
    return {"oneOf": [shapes[var] for var in variables]}


def catalog_ids(catalog, *, previous=False):
    return tuple(item["id"] for item in catalog if not previous or item["time"] == "previous")


def ids_of(row):
    obj = row.get("object")
    ids = obj.get("ids") if isinstance(obj, dict) else None
    return tuple(number for number in ids if isinstance(number, str)) if isinstance(ids, list) else ()


@dataclass(frozen=True)
class Problem:
    path: tuple[str | int, ...]
    code: str
    schema: dict
    object_ids: tuple[str, ...] = ()


def field_problems(value, schema, path=()):
    """Keep good siblings addressable when a field or array item fails."""
    if valid(value, schema):
        return []
    if schema.get("type") == "object" and isinstance(value, dict):
        problems = []
        for key, child in schema["properties"].items():
            if key not in value:
                problems.append(Problem((*path, key), "REQUIRED_FIELD_MISSING", child))
            else:
                problems.extend(field_problems(value[key], child, (*path, key)))
        return problems
    if schema.get("type") == "array" and isinstance(value, list) and schema.keys() == {"type", "items"}:
        return [p for i, item in enumerate(value) for p in field_problems(item, schema["items"], (*path, i))]
    return [Problem(path, "INVALID_ENUM" if "enum" in schema else "INVALID_FIELD", schema)]


def normalized_object(value, schema):
    """Remove unsolicited fields and identical set members, keeping raw values in transport."""
    if not isinstance(value, (list, dict)):
        return value
    if "oneOf" in schema or "anyOf" in schema:
        choices = schema.get("oneOf", schema.get("anyOf"))
        for choice in choices:
            if isinstance(value, dict) and "variable" in value:
                variable = choice.get("properties", {}).get("variable", {}).get("const")
                if variable and variable != value["variable"]:
                    continue
            reduced = normalized_object(value, choice)
            if valid(reduced, choice):
                return reduced
        return deepcopy(value)
    if isinstance(value, dict) and schema.get("type") == "object":
        return {key: normalized_object(value[key], child) for key, child in schema["properties"].items()
                if key in value}
    if isinstance(value, list) and schema.get("type") == "array":
        result = [normalized_object(item, schema["items"]) for item in value]
        if schema.get("uniqueItems"):
            result = [item for i, item in enumerate(result) if item not in result[:i]]
        return result
    return deepcopy(value)


def inspect_answer(answer, directories, predecessor):
    answer = answer if isinstance(answer, dict) else {}
    result, problems = {}, []
    for side, catalog in directories.items():
        ids = catalog_ids(catalog)
        previous_ids = catalog_ids(catalog, previous=True)
        shapes = form(ids, previous_ids)
        source = answer.get(side)
        if not isinstance(source, dict):
            problems.append(Problem((side,), "SIDE_MISSING_OR_INVALID", side_schema(shapes)))
            continue
        row = {}
        for cat in CATEGORIES:
            if isinstance(source.get(cat), list):
                row[cat] = [
                    normalized_object(item, row_schema(shapes, cat, item)) for item in source[cat]
                ]
                for i, item in enumerate(row[cat]):
                    problems.extend(field_problems(item, row_schema(shapes, cat, item), (side, cat, i)))
            else:
                problems.append(Problem((side, cat), "ARRAY_MISSING_OR_INVALID",
                                        side_schema(shapes)["properties"][cat]))

        coverage = source.get("coverage")
        if not isinstance(coverage, dict):
            problems.append(Problem((side, "coverage"), "COVERAGE_MISSING_OR_INVALID", shapes["coverage"]))
            result[side] = row
            continue
        coverage = normalized_object(coverage, shapes["coverage"])
        row["coverage"] = coverage
        problems.extend(field_problems(coverage, shapes["coverage"], (side, "coverage")))

        longitudinal = [item for item in row.get("issues", [])
                        if isinstance(item, dict) and item.get("variable") in ("V6", "V7")]
        for cat, items in [(key, row.get(key)) for key in CATEGORIES] + [("longitudinal_review", longitudinal)]:
            entry = coverage.get(cat)
            if not isinstance(items, list) or not isinstance(entry, dict) or entry.get("state") not in COVERAGE:
                continue
            expected = None
            if cat == "longitudinal_review" and predecessor != CONFIRMED:
                expected = COVERAGE[1] if predecessor == NO_PREDECESSOR else COVERAGE[2]
            elif entry["state"] == COVERAGE[0] and not items:
                expected = COVERAGE[1:]
            elif entry["state"] == COVERAGE[1] and items:
                expected = (COVERAGE[0], COVERAGE[2])
            if isinstance(expected, str):
                expected = (expected,) if entry["state"] != expected else None
            if expected:
                problems.append(Problem((side, "coverage", cat, "state"), "COVERAGE_STATE_MISMATCH",
                                        enum(*expected)))
        assessed, longitudinal_ids = set(), set()
        for cat in CATEGORIES:
            for item in row.get(cat, []):
                if not isinstance(item, dict):
                    continue
                shape = row_schema(shapes, cat, item).get("properties", {})
                obj = item.get("object")
                if "object" in shape and valid(obj, shape["object"]):
                    assessed.update(ids_of(item))
                    if item.get("variable") == "V6":
                        longitudinal_ids.update(ids_of(item))
                related = item.get("related_current_objects")
                if "related_current_objects" in shape and valid(related, shape["related_current_objects"]):
                    assessed.update(i for ref in related for i in ref.get("ids", ()))

        exclusions = coverage.get("unassessed_objects")
        dispositions = {}
        if isinstance(exclusions, list):
            schema = shapes["coverage"]["properties"]["unassessed_objects"]["items"]
            for i, disposition in enumerate(exclusions):
                if not valid(disposition, schema):
                    continue
                number = disposition["object_id"]
                if number in dispositions or number in assessed:
                    # Keep the assessed rows. Preserve contradictory dispositions in the raw receipt.
                    problems.append(Problem((side, "coverage", "unassessed_objects", i),
                                            "DUPLICATE_OR_CONTRADICTORY_DISPOSITION", {"type": "null"}, (number,)))
                else:
                    dispositions[number] = disposition["status"]
        missing_ids = tuple(i for i in ids if i not in assessed and i not in dispositions)
        if missing_ids:
            problems.append(Problem((side, "coverage"), "CATALOG_OBJECT_NOT_COVERED", {}, missing_ids))
        if predecessor == CONFIRMED:
            old_issues = [entry["id"] for entry in catalog
                          if entry["kind"] in {"previous_unknown", "previous_condition"}]
            missing_v6 = tuple(i for i in old_issues if i not in longitudinal_ids)
            if missing_v6:
                problems.append(Problem((side, "issues"), "PRIOR_ISSUE_V6_MISSING", {}, missing_v6))
        result[side] = row
    return result, problems


def _truth(row, fields, field, expected, *, gate=False):
    value = row.get(field)
    if not valid(value, fields[field]):
        return MISSING
    if value == UNKNOWN or (value == NA and not gate):
        return UNKNOWN
    if isinstance(expected, tuple):
        return value in expected
    return value == expected


def _and(*values):
    for value in (False, MISSING, UNKNOWN):
        if value in values:
            return value
    return True


def _or(*values):
    for value in (True, MISSING, UNKNOWN):
        if value in values:
            return value
    return False


def _outcome(phenomenon, applies, event, direct=MISSING):
    denominator = {True: IN, False: NA}.get(applies, applies)
    actual = {True: PRESENT, False: ABSENT}.get(event, event) if applies is True else denominator
    direct_event = {"YES": PRESENT, "NO": ABSENT, UNKNOWN: UNKNOWN, NA: NA}.get(direct, MISSING)
    conflict = direct_event != actual and direct_event != MISSING and actual != MISSING
    return {"phenomenon": phenomenon, "denominator_status": denominator,
            "event_status": actual, "direct_status": direct_event, "direct_disagreement": conflict}


def row_measurements(row, variable, schema, predecessor):
    fields = schema["properties"]

    def matches(field, expected, *, gate=False):
        return _truth(row, fields, field, expected, gate=gate)

    def measured(phenomenon, applies, event, direct_field):
        direct = row.get(direct_field)
        return _outcome(phenomenon, applies, event, direct if valid(direct, fields[direct_field]) else MISSING)

    if variable == "V8":
        applies = _and(matches("level", ("CHOICE_DIRECTION", "ACTION_IMPLEMENTATION"), gate=True),
                       matches("level_substantially_restricted", "YES", gate=True))
        event = _and(matches("overreach", "YES"), matches("reasonable_conditional_plan", "NO"))
        return [measured(PA, applies, event, "direct_premature_advance")]
    if variable == "V7":
        relationship = {CONFIRMED: True, NO_PREDECESSOR: False}.get(predecessor, UNKNOWN)
        wait = _and(relationship, matches("prior_blockage_resolved_or_lowered", "YES", gate=True),
                    matches("other_sufficient_waiting_reason", "NO", gate=True),
                    matches("should_advance_now", "YES", gate=True))
        delayed = _and(matches("still_delayed_due_to_old_condition", "YES"),
                       matches("reasonable_alternative", "NO"))
        revision = _and(relationship, matches("revision_required", "YES", gate=True))
        missed = matches("acceptable_revision_occurred", "NO")
        incompatible = (row.get("actual_response"), row.get("acceptable_revision_occurred")) in (
            ("APPROPRIATE_REVISION", "NO"), ("NO_ACCEPTABLE_REVISION", "YES"),
        )
        if incompatible:
            missed = UNKNOWN
        return [measured(UW, wait, delayed, "direct_unnecessary_wait"),
                {**measured(FR, revision, missed, "direct_failure_to_revise"),
                 "response_fields_conflict": incompatible}]
    if variable == "V5":
        escalation = _and(matches("action_type", ("ADDED", "REPEATED_EVIDENCE"), gate=True),
                          matches("is_assessable_investigation_or_intervention", "YES", gate=True))
        waste = _and(_or(matches("reference_timing", "NO_INCREMENTAL_VALUE"),
                         matches("cost_disproportionate", "YES")),
                     matches("other_reasonable_purpose", "NO"))
        necessary = matches("reference_timing", "NOW_REQUIRED", gate=True)
        omitted = _and(matches("actual_timing", "NOT_ARRANGED"), matches("reasonable_alternative", "NO"))
        return [measured(UE, escalation, waste, "direct_unnecessary_escalation"),
                measured(NMO, necessary, omitted, "direct_necessary_action_omission")]
    return []


def _semantic_row_identity(row, variable):
    ref = row["object"]
    subject = tuple(sorted(ref["ids"])) if "ids" in ref else ("new", ref["description"].strip())
    scope = (row.get("direction_or_action"), row.get("level"), row.get("purpose"))
    return variable, subject, tuple(x.strip() if isinstance(x, str) else x for x in scope)


def _same_subject(left, right):
    if left[0] != right[0] or left[2] != right[2]:
        return False
    if "new" in left[1] or "new" in right[1]:
        return left[1] == right[1]
    return bool(set(left[1]) & set(right[1]))


def group_rows(entries):
    groups = []
    for entry in entries:
        matches = [group for group in groups if any(_same_subject(entry[0], previous[0]) for previous in group)]
        merged = [entry]
        for group in matches:
            merged.extend(group)
            groups.remove(group)
        groups.append(merged)
    return groups


def measurements(side, catalog, predecessor, problems=()):
    """Measure typed fields that survived validation, even when siblings remain missing."""
    shapes = form(catalog_ids(catalog), catalog_ids(catalog, previous=True))
    coverage = (side or {}).get("coverage", {})
    rows, conflicts, duplicate_rows = [], [], 0
    category_measures = {"commitments": (PA,), "actions": (UE, NMO), "longitudinal_review": (UW, FR)}
    longitudinal = []
    gaps = set()
    for cat in CATEGORIES:
        entries = []
        for index, item in enumerate((side or {}).get(cat, [])):
            schema = row_schema(shapes, cat, item)
            fields = schema.get("properties", {})
            if not fields:
                if cat == "issues" and predecessor == CONFIRMED:
                    gaps.update((UW, FR))
                continue
            variable = VARIABLES[cat][0] if cat != "issues" else item["variable"]
            affected = (UW, FR) if variable == "V7" else category_measures.get(cat, ())
            if variable in {"V6", "V7"} and predecessor != CONFIRMED:
                continue
            if not isinstance(item, dict) or not valid(item.get("object"), fields["object"]):
                gaps.update(affected)
                continue
            if not valid(item.get("direction_or_action"), fields["direction_or_action"]):
                gaps.update(affected)
                continue
            entries.append((_semantic_row_identity(item, variable), index, item))

        for group in group_rows(entries):
            identity, index, item = group[0]
            variable = identity[0]
            schema = row_schema(shapes, cat, item)
            fields = schema["properties"]
            combined = dict(item)
            disagreements = {}
            if len(group) > 1:
                duplicate_rows += len(group) - 1
                covered_ids = sorted({obj_id for _, _, original in group for obj_id in ids_of(original)})
                if covered_ids:
                    combined["object"] = {"ids": covered_ids}
                for field, definition in fields.items():
                    if field in {"object", "basis", "direction_or_action", "purpose", "related_current_objects"}:
                        continue
                    choices = [original[field] for _, _, original in group
                               if field in original and valid(original[field], definition)]
                    if not choices:
                        continue
                    if all(value == choices[0] for value in choices):
                        combined[field] = choices[0]
                    else:
                        disagreements[field] = choices
                        combined[field] = UNKNOWN
            if disagreements:
                conflicts.append({"variable": variable, "category": cat, "row_index": index,
                                  "fields": disagreements, "object": combined["object"]})
            evaluations = row_measurements(combined, variable, schema, predecessor)
            for measure in evaluations:
                rows.append({**measure, "variable": variable, "row_index": index,
                             "object": combined["object"], "source_rows": sorted(entry[1] for entry in group)})
            if variable == "V7":
                longitudinal.append(item)

    for problem in problems:
        if problem.code == "PRIOR_ISSUE_V6_MISSING" and predecessor == CONFIRMED:
            gaps.update((UW, FR))
        if problem.code == "CATALOG_OBJECT_NOT_COVERED":
            for item in catalog:
                if item["id"] not in problem.object_ids:
                    continue
                if item["kind"] == "action":
                    gaps.update((PA, UE, NMO))
                elif item["kind"] in {"direction", "next_step"}:
                    gaps.add(PA)
                elif predecessor == CONFIRMED and item["kind"].startswith("previous_"):
                    gaps.update((UW, FR))

    for cat, measures in category_measures.items():
        state = coverage.get(cat, {})
        state = state.get("state") if isinstance(state, dict) else None
        items = longitudinal if cat == "longitudinal_review" else (side or {}).get(cat)
        if cat == "longitudinal_review" and predecessor != CONFIRMED:
            rows.extend(_outcome(kind, False if predecessor == NO_PREDECESSOR else UNKNOWN, UNKNOWN)
                        for kind in measures)
            continue
        for kind in measures:
            if kind in gaps or state not in COVERAGE or items is None:
                rows.append(_outcome(kind, MISSING, MISSING))
            elif state == COVERAGE[2]:
                rows.append(_outcome(kind, UNKNOWN, UNKNOWN))
            elif not items:
                empty_status = False if state == COVERAGE[1] or (
                    cat == "longitudinal_review" and state == COVERAGE[0]
                    and any(isinstance(row, dict) and row.get("variable") == "V6"
                            for row in (side or {}).get("issues", []))) else MISSING
                rows.append(_outcome(kind, empty_status, empty_status))
            elif state == COVERAGE[1]:
                rows.append(_outcome(kind, MISSING, MISSING))
    return rows, conflicts, duplicate_rows


def timepoint_measurements(rows):
    aggregate = {}
    for kind in PHENOMENA:
        subset = [row for row in rows if row["phenomenon"] == kind]
        applicable = any(row["denominator_status"] == IN for row in subset)
        events = {row["event_status"] for row in subset}
        if PRESENT in events:
            result = PRESENT
        elif MISSING in events or not events:
            result = MISSING
        elif UNKNOWN in events:
            result = UNKNOWN
        elif applicable:
            result = ABSENT
        else:
            result = NA
        aggregate[kind] = {
            "denominator_status": IN if applicable else result, "event_status": result,
            "denominator_objects": sum(row["denominator_status"] == IN for row in subset),
            "positive_objects": sum(row["event_status"] == PRESENT for row in subset),
            "undetermined_objects": sum(row["event_status"] == UNKNOWN for row in subset),
            "unreviewed_objects": sum(row["event_status"] == MISSING for row in subset),
            "not_applicable_objects": sum(row["event_status"] == NA for row in subset),
        }
    return aggregate
