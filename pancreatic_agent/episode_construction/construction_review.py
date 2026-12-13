"""Bind and check the Construction Agent's decisions about candidate CPs."""

from collections import defaultdict
import re

from .binding import assert_model_surface
from .evidence_visibility import ACQUISITION_ROLES, ClockWindow, clock_window, document_clocks
from .runtime import canonical, digest
from .semantic import Citation


SEMANTIC_CONSTRUCTION = "semantic-reconstruction-v2"
V6_INCREMENTAL = "v6-incremental-pi-20261210"
V6_DECISION_OPPORTUNITIES = "v6-decision-opportunities-20261213"
TIME_SUPPORT_VALIDATION = "recorded-time-support-v1"
PHASES = {"PREOPERATIVE", "INTRAOPERATIVE", "POSTOPERATIVE"}
ANCHOR_TYPES = {"DOCUMENTED_EVENT", "CONTEMPORANEOUS_DOCUMENT", "PRECEDING_EVIDENCE", "RELATIVE_INTERVAL"}
TIME_CITATION_REQUIRED = "TIME_BASIS_SOURCE_CITATION_REQUIRED"
RELATION_REVIEW_REQUIRED = "PREDECESSOR_OR_INDEPENDENCE_REQUIRED"
RELATION_FIELDS = {"predecessor_cp", "relation_basis", "merged_into", "disposition"}
TIME_SUPPORT_ROLES = ACQUISITION_ROLES | {"DOCUMENTED_IN_BODY", "CREATED", "REPORTED", "VERIFIED"}
REVIEW_FIELDS = frozenset({
    "disposition", "review_reason", "merged_into", "clinical_phase", "phase",
    "decision_question", "decision_window_start", "decision_window_end", "anchor_type",
    "time_basis", "time_support", "boundary_status", "trigger", "distinctness_reason",
    "trigger_refs", "reconstruction_refs", "new_citations", "observed_management",
    "uncertainties", "predecessor_cp", "relation_basis", "late_trigger_explanations",
})


def discovery_events(task_input):
    payload = task_input["input"]
    if "clinical_events" in payload:
        return payload["clinical_events"]
    return [event for group in payload["sources"] for event in group["propositions"]]


def evidence_index(events):
    output = {}
    for event in events:
        for evidence in event["evidence"]:
            ref = evidence["evidence_ref"]
            if ref in output and output[ref] != evidence:
                raise ValueError("CONSTRUCTION_EVIDENCE_REF_AMBIGUOUS")
            output[ref] = evidence
    return output


def source_timeline(handle, source):
    observed = document_clocks(source)
    clocks = [{"role": c.raw.get("role"), "field": c.raw.get("field_label"),
               "value": c.raw.get("parsed_value"), "precision": c.raw.get("precision"),
               "recorded_value": c.raw.get("original_value_as_permitted"),
               "timezone": c.raw.get("timezone_as_recorded"), "status": c.raw.get("status")}
              for c in observed]
    primary = next((clock for role in (
        "EXAMINED", "SAMPLED", "PERFORMED", "ACQUIRED", "ADMINISTERED", "TREATED",
        "DOCUMENTED_IN_BODY", "REPORTED", "VERIFIED", "CREATED",
    ) for clock in observed if clock.window and clock.raw.get("role") == role), None)
    return {"source_handle": handle, "document_type": source.clinical_source_type,
            "index_time": primary.raw["parsed_value"] if primary else None,
            "index_time_role": primary.raw["role"] if primary else None, "recorded_clocks": clocks}


def organize_sources(events, source_tools, *, compact=False):
    """Group complete propositions, compacting only when the input exceeds its limit."""
    grouped = defaultdict(list)
    for event in events:
        metadata = event.get("source_metadata") or []
        if isinstance(metadata, dict):
            metadata = [metadata]
        source = metadata[0]["source_handle"] if metadata else None
        if source is None and event["evidence"]:
            source = event["evidence"][0]["source_handle"]
        if compact:
            proposition = {
                "candidate_handle": event["candidate_handle"],
                "discovery_statement": event["discovery_statement"],
                "evidence": [
                    {key: evidence[key] for key in ("evidence_ref", "source_handle", "occurrence")
                     if key in evidence}
                    for evidence in event["evidence"]
                ],
            }
        else:
            proposition = event
        grouped[source].append(proposition)
    rows = []
    for handle, propositions in grouped.items():
        if handle is None:
            rows.append({"source_handle": None, "propositions": propositions})
            continue
        timeline = source_timeline(handle, source_tools.source(handle))
        if compact:
            timeline["clock_meaning"] = "UNVERIFIED_DOCUMENT_CLOCKS_NOT_CLINICAL_AVAILABILITY"
        rows.append({**timeline, "propositions": propositions})
    return sorted(rows, key=lambda row: (
        (row.get("index_time") or "~").replace(" ", "T"), row["source_handle"] or "",
    ))


def compare_clock(value, boundary):
    clock = clock_window(value)
    return clock.relative_to(boundary) if clock is not None else "UNKNOWN"


def information_interval(row):
    end = clock_window(row.get("decision_window_end"))
    start = clock_window(row.get("decision_window_start"))
    if start and start.relative_to(end) in {"BEFORE", "OVERLAP"}:
        return ClockWindow(start.start, end.end, end.precision)
    return end


def late_exam_issue(explanation, acquisition, boundary, cited_sources, source_tools):
    """Check the clocks of evidence offered for findings of this specific exam."""
    handle = explanation.get("support_source") if isinstance(explanation, dict) else None
    reason = explanation.get("reason") if isinstance(explanation, dict) else None
    if (not isinstance(handle, str) or handle not in cited_sources
            or not isinstance(reason, str) or not reason.strip()):
        return {"code": "LATE_TRIGGER_EXAM_SUPPORT_REQUIRED"}
    witness = document_clocks(source_tools.source(handle))
    clock = next((item for role in ("REPORTED", "DOCUMENTED_IN_BODY", "VERIFIED", "CREATED")
                  for item in witness if item.window and item.raw.get("role") == role), None)
    if clock is None or clock.window.relative_to(boundary) not in {"BEFORE", "OVERLAP"}:
        return {"code": "LATE_TRIGGER_SUPPORT_TIME_UNVERIFIED", "support_source": handle}
    before = next((item for item in acquisition if clock.window.relative_to(item.window) == "BEFORE"), None)
    if before is not None:
        return {"code": "LATE_TRIGGER_SUPPORT_BEFORE_ACQUISITION", "support_source": handle,
                "support_clock": clock.raw["parsed_value"], "acquisition_clock": before.raw["parsed_value"]}
    return None


def bind_time_support(item, cited_sources, boundary, source_tools):
    """Bind agent-selected time witnesses to recorded clocks without citing the report body."""
    witnesses = item.get("time_support")
    if not isinstance(witnesses, list) or not witnesses:
        return [], [{"code": "NONEMPTY_SOURCE_HANDLES_REQUIRED"}]
    interval = information_interval(item)
    bindings, issues = [], []
    for handle in witnesses:
        if not isinstance(handle, str):
            issues.append({"code": "SOURCE_HANDLE_REQUIRED"})
            continue
        if handle in cited_sources:
            continue
        try:
            source = source_tools.source(handle)
        except (KeyError, ValueError, RuntimeError):
            issues.append({"source_handle": handle, "code": "SOURCE_UNAVAILABLE"})
            continue
        clocks = [c for c in document_clocks(source) if c.window and c.raw.get("role") in TIME_SUPPORT_ROLES]
        contemporaneous_note = (item.get("anchor_type") == "CONTEMPORANEOUS_DOCUMENT"
                                and (source.clinical_source_type or "").startswith("临床文书"))
        accepted = {"OVERLAP"} if contemporaneous_note else {"BEFORE", "OVERLAP"}
        matching = [c for c in clocks if c.window.relative_to(interval if contemporaneous_note else boundary)
                    in accepted]
        if not matching:
            issues.append({"source_handle": handle, "code": "NO_APPLICABLE_RECORDED_CLOCK",
                           "recorded_clocks": [{"role": c.raw["role"], "value": c.raw["parsed_value"]}
                                               for c in clocks]})
            continue
        bindings.extend({
            "source_handle": handle, "source_version": source.source_version, "source_id": source.source_id,
            "clock_index": c.index, "role": c.raw["role"], "value": c.raw["parsed_value"],
            "precision": c.raw.get("precision"),
        } for c in matching)
    return bindings, issues


def check_candidate(item, index, references, source_tools, *, incremental_v6=False,
                    bind_recorded_clocks=True, conservative_time=False):
    """Verify format, source identity and observable clocks. Clinical judgments come from the Agent."""
    if not isinstance(item, dict):
        return {"item_index": index, "contract_issues": ["INVALID_CP_OBJECT"], "validation_status": "REVIEW_REQUIRED"}
    row = {**item, "item_index": index}
    contract_issues, reference_issues, temporal_flags, resolved = [], [], [], []
    row.update(contract_issues=contract_issues, reference_issues=reference_issues,
               temporal_flags=temporal_flags, resolved_citations=resolved)
    decision = item.get("disposition")
    reason = item.get("review_reason")
    if incremental_v6 and item.get("phase") == "POSTOPERATIVE":
        row.update(validation_status="REJECTED", scope_exclusion="POSTOPERATIVE_CONTEXT")
        return row
    if decision == "UNPASS" and isinstance(reason, str) and reason.strip():
        row["validation_status"] = "REJECTED"
        return row
    if (not incremental_v6 or decision is not None) and (
        decision != "PASS" or not isinstance(reason, str) or not reason.strip()
    ):
        contract_issues.append("CLINICAL_DISPOSITION_AND_REASON_REQUIRED")
    for key in ("decision_question", "time_basis", "distinctness_reason"):
        if not isinstance(item.get(key), str) or not item[key].strip():
            contract_issues.append(f"MISSING_OR_INVALID:{key}")
    if item.get("phase") not in tuple(PHASES):
        contract_issues.append("INVALID_STUDY_PHASE")
    boundary = clock_window(item.get("decision_window_end"))
    if boundary is None:
        contract_issues.append("CP_BOUNDARY_UNKNOWN")
    start = item.get("decision_window_start")
    anchor_type = item.get("anchor_type")
    if (anchor_type not in tuple(ANCHOR_TYPES) or (anchor_type == "RELATIVE_INTERVAL" and start is None)
            or (start is not None and compare_clock(start, boundary) not in {"BEFORE", "OVERLAP"})):
        contract_issues.append("CP_INTERVAL_OR_ANCHOR_TYPE_INVALID")
    if item.get("boundary_status") != "DISTINCT":
        contract_issues.append("CONSTRUCTION_CANDIDATE_UNRESOLVED")
    if not isinstance(item.get("uncertainties"), list) or not all(isinstance(x, str) for x in item["uncertainties"]):
        contract_issues.append("INVALID_UNCERTAINTIES")

    citations, additional_issues, additional_roles = [], [], set()
    reference_normalizations = []
    for field, role in (("trigger_refs", "trigger"), ("reconstruction_refs", "reconstruction")):
        refs = item.get(field)
        if not isinstance(refs, list):
            reference_issues.append(f"INVALID_LIST:{field}")
            continue
        normalized_refs = []
        for position, ref in enumerate(refs):
            if isinstance(ref, dict):
                evidence_ref = ref.get("evidence_ref")
                canonical = references.get(evidence_ref) if isinstance(evidence_ref, str) else None
                allowed = {"evidence_ref", "source_handle", "quote", "occurrence"}
                has_exact_quote_identity = (
                    isinstance(canonical, dict)
                    and {"source_handle", "quote"}.issubset(ref)
                    and set(ref).issubset(allowed)
                    and all(value == canonical.get(key) for key, value in ref.items())
                )
                if has_exact_quote_identity:
                    reference_normalizations.append({
                        "field": field,
                        "index": position,
                        "evidence_ref": evidence_ref,
                        "basis": "EXACT_MATCH_TO_REQUEST_EVIDENCE",
                    })
                    ref = evidence_ref
            normalized_refs.append(ref)
            if not isinstance(ref, str) or ref not in references:
                reference_issues.append(f"UNKNOWN_EVIDENCE_REF:{ref}")
            else:
                citations.append(({**references[ref], "role": role}, False))
        row[field] = normalized_refs
    new_citations = item.get("new_citations", [])
    if isinstance(new_citations, list):
        if incremental_v6:
            for position, citation in enumerate(new_citations):
                if not isinstance(citation, dict):
                    additional_issues.append({"index": position, "error": "INVALID_NEW_CITATION"})
                    continue
                role = citation.get("role")
                if role in ("trigger", "reconstruction"):
                    additional_roles.add(role)
                citations.append((citation, True))
        elif all(isinstance(citation, dict) for citation in new_citations):
            citations.extend((citation, False) for citation in new_citations)
        else:
            reference_issues.append("INVALID_NEW_CITATIONS")
    elif incremental_v6 or new_citations is not None:
        reference_issues.append("INVALID_NEW_CITATIONS")

    late_explanations = item.get("late_trigger_explanations", {})
    if not isinstance(late_explanations, dict):
        contract_issues.append("INVALID_LATE_TRIGGER_EXPLANATIONS")
        late_explanations = {}
    cited_sources, seen, late_exams = set(), set(), {}
    for citation, additional in citations:
        try:
            handle = citation["source_handle"]
            source = source_tools.source(handle)
            bound = source_tools.binding.bind(Citation.model_validate({
                **{key: citation[key] for key in ("quote", "occurrence") if key in citation},
                "source_handle": source_tools.public[handle],
            }, strict=True))
            role = citation.get("role")
            if role not in {"trigger", "reconstruction"}:
                raise ValueError("INVALID_CITATION_ROLE")
        except (KeyError, ValueError, RuntimeError, TypeError) as exc:
            issues = additional_issues if additional else reference_issues
            issues.append({"citation": citation, "error": str(exc)})
            continue
        key = (handle, bound.start, bound.end, role)
        if key in seen:
            continue
        seen.add(key)
        resolved.append({**citation, "source_span": [bound.start, bound.end]})
        cited_sources.add(handle)
        if role != "trigger":
            continue
        clocks = document_clocks(source)
        acquisition = [clock for clock in clocks if clock.window and clock.raw.get("role") in ACQUISITION_ROLES]
        reported = next((clock.window for clock in clocks if clock.window and clock.raw.get("role") == "REPORTED"), None)
        for clock in clocks:
            clock_role = clock.raw.get("role")
            if clock_role not in ACQUISITION_ROLES | {"REPORTED", "VERIFIED"}:
                continue
            if not clock.window or clock.window.relative_to(boundary) != "AFTER":
                continue
            late_report = clock_role in {"REPORTED", "VERIFIED"}
            explanation = late_explanations.get(handle)
            if incremental_v6 and clock_role == "VERIFIED" and reported and (
                acquisition or reported.relative_to(boundary) in {"BEFORE", "OVERLAP"}
            ):
                continue
            if conservative_time and clock_role == "REPORTED":
                temporal_flags.append({
                    "code": "EXPLAIN_LATE_REPORT_TRIGGER_CONTENT",
                    "source_handle": handle, "evidence_ref": citation.get("evidence_ref"),
                    "role": clock_role, "clock": clock.raw["parsed_value"],
                })
                continue
            if incremental_v6 and clock_role == "REPORTED" and acquisition:
                late_exams[handle] = (acquisition, clock, citation)
                continue
            if not late_report or not isinstance(explanation, str) or not explanation.strip():
                temporal_flags.append({
                    "code": ("EXPLAIN_LATE_REPORT_TRIGGER_CONTENT" if late_report else "TRIGGER_EVENT_CLOCK_AFTER_CP"),
                    "source_handle": handle, "evidence_ref": citation.get("evidence_ref"),
                    "role": clock_role, "clock": clock.raw["parsed_value"],
                    "decision_window_end": item.get("decision_window_end"),
                })
    for handle, (acquisition, clock, citation) in late_exams.items():
        issue = late_exam_issue(late_explanations.get(handle), acquisition, boundary, cited_sources, source_tools)
        if issue:
            temporal_flags.append({
                **issue, "source_handle": handle, "role": "REPORTED", "clock": clock.raw["parsed_value"],
                "evidence_ref": citation.get("evidence_ref"), "decision_window_end": item.get("decision_window_end"),
            })
    witnesses = item.get("time_support")
    anchored = isinstance(witnesses, list) and bool(witnesses) and all(
        isinstance(handle, str) and handle in cited_sources for handle in witnesses
    )
    if incremental_v6 and bind_recorded_clocks and not anchored:
        bindings, issues = bind_time_support(item, cited_sources, boundary, source_tools)
        if bindings:
            row["time_support_clock_bindings"] = bindings
        if issues:
            # Give the original agent the actual unbound handles and clocks.
            row["time_support_issues"] = issues
        anchored = not issues
    if not anchored:
        contract_issues.append(TIME_CITATION_REQUIRED)
    if not resolved:
        reference_issues.append("NO_RESOLVABLE_EVIDENCE")
    if additional_issues:
        lost_roles = additional_roles - {citation["role"] for citation in resolved}
        if lost_roles or not resolved or not anchored:
            reference_issues.extend(additional_issues)
            reference_issues.extend(f"UNBOUND_CITATION_ROLE:{role}" for role in sorted(lost_roles))
        else:
            row["optional_citation_issues"] = additional_issues
    row["validation_status"] = (
        "REVIEW_REQUIRED" if contract_issues or reference_issues or temporal_flags else "VERIFIED"
    )
    row["reference_normalizations"] = reference_normalizations
    if incremental_v6 and row["validation_status"] == "VERIFIED":
        row["acceptance_source"] = "AGENT_REPAIR" if reason else "RUNTIME_CONTRACT"
    return row


def chronological_predecessor(label, row, lookup, intervals):
    """Bind a unique prior opportunity using verified, comparable boundaries."""
    interval = intervals[label]
    earlier, ambiguous = [], []
    for other, candidate in lookup.items():
        if (other == label or candidate["validation_status"] != "VERIFIED"
                or candidate.get("phase") != row["phase"] or candidate.get("predecessor_cp") == label):
            continue
        other_interval = intervals[other]
        relative = other_interval.relative_to(interval) if other_interval else "UNKNOWN"
        if relative == "BEFORE":
            earlier.append(other)
        elif relative in {"OVERLAP", "UNKNOWN"}:
            ambiguous.append(other)
    nearest = [other for other in earlier if all(
        sibling == other or intervals[sibling].relative_to(intervals[other]) == "BEFORE"
        for sibling in earlier
    )]
    if ambiguous or (earlier and not nearest):
        return None, True
    return (nearest[0] if nearest else None), False


def check_candidates(items, references, source_tools, *, incremental_v6=False,
                     bind_recorded_clocks=True, conservative_time=False):
    rows = [check_candidate(item, index, references, source_tools, incremental_v6=incremental_v6,
                            bind_recorded_clocks=bind_recorded_clocks, conservative_time=conservative_time)
            for index, item in enumerate(items)]
    lookup = {f"CP{index + 1:02d}": row for index, row in enumerate(rows)}
    intervals = {label: information_interval(row) for label, row in lookup.items()} if incremental_v6 else {}
    predecessors = {}
    for label, row in lookup.items():
        if (row["validation_status"] == "REJECTED" and not row.get("scope_exclusion")
                and row.get("merged_into") is not None):
            merged_into = row["merged_into"]
            target = lookup.get(merged_into) if isinstance(merged_into, str) else None
            if merged_into == label or target is None or target["validation_status"] != "VERIFIED":
                row["contract_issues"].append("MERGE_TARGET_INVALID")
                row["validation_status"] = "REVIEW_REQUIRED"
        if row["validation_status"] != "VERIFIED":
            continue
        row["accepted_predecessor"] = None
        row["relation_issues"] = []
        predecessor = row.get("predecessor_cp")
        relation_basis = row.get("relation_basis")
        if incremental_v6 and predecessor is None:
            independent = "predecessor_cp" in row and isinstance(relation_basis, str) and relation_basis.strip()
            if row["phase"] == "PREOPERATIVE" and not independent:
                predecessor, ambiguous = chronological_predecessor(label, row, lookup, intervals)
                if ambiguous:
                    row["relation_issues"].append(RELATION_REVIEW_REQUIRED)
                if predecessor is not None:
                    predecessors[label] = predecessor
                    row["predecessor_source"] = "RUNTIME_NONOVERLAPPING_BOUNDARIES"
            continue
        if ("predecessor_cp" not in row or not isinstance(relation_basis, str)
                or not relation_basis.strip()):
            row["relation_issues"].append(RELATION_REVIEW_REQUIRED)
            continue
        if predecessor is None:
            continue
        prior = lookup.get(predecessor) if isinstance(predecessor, str) else None
        if incremental_v6:
            order = intervals[predecessor].relative_to(intervals[label]) if prior and intervals[predecessor] else "UNKNOWN"
        else:
            order = compare_clock(prior.get("decision_window_end"), clock_window(row.get("decision_window_end"))) if prior else "UNKNOWN"
        if (prior is None or prior["validation_status"] != "VERIFIED"
                or (incremental_v6 and row["phase"] == "PREOPERATIVE" and prior["phase"] != "PREOPERATIVE")
                or order in {"AFTER", "UNKNOWN"}):
            row["relation_issues"].append("CP_ORDER_UNRESOLVED")
        else:
            predecessors[label] = predecessor
            if incremental_v6:
                row["predecessor_source"] = "AGENT_CLINICAL_RELATION"
    for label, predecessor in predecessors.items():
        row = lookup[label]
        seen = {label}
        cursor = predecessor
        while cursor is not None and cursor not in seen:
            seen.add(cursor)
            cursor = predecessors.get(cursor)
        if cursor is not None:
            row["relation_issues"].append("CP_ORDER_UNRESOLVED")
        else:
            row["accepted_predecessor"] = predecessor
    for row in rows:
        if row.get("relation_issues"):
            row["validation_status"] = "REVIEW_REQUIRED"
    return rows


def validation_artifact(rows):
    return {status.lower(): [row for row in rows if row["validation_status"] == status]
            for status in ("VERIFIED", "REVIEW_REQUIRED", "REJECTED")}


def review_issues(row):
    fields = ("reference_issues", "contract_issues", "time_support_issues", "temporal_flags", "relation_issues")
    return {key: row[key] for key in fields if row.get(key)}


def overlapping_opportunities(rows):
    """Use citeable, comparable intervals to ask for a relationship, never to accept one."""
    intervals = {
        f"CP{index + 1:02d}": interval
        for index, row in enumerate(rows)
        if row.get("phase") == "PREOPERATIVE" and row.get("resolved_citations")
        and not any(row.get(key) for key in ("contract_issues", "temporal_flags", "time_support_issues"))
        and (interval := information_interval(row)) is not None
    }
    return {label: [peer for peer, other in intervals.items()
                    if label != peer and other.relative_to(interval) == "OVERLAP"]
            for label, interval in intervals.items()}


def cited_relation_evidence(row):
    return {value for citation in row.get("resolved_citations", ())
            for key in ("source_handle", "evidence_ref")
            if isinstance(value := citation.get(key), str)}


def discover_candidates(agent, task_input, write, max_repairs, *, incremental_v6=False):
    request = {"task": "discover", **task_input}
    source_handles = {
        citation["source_handle"] for event in discovery_events(task_input) for citation in event["evidence"]
    } if incremental_v6 else set()
    if incremental_v6:
        request["submission"] = (
            "完成检索和完整性复核后提交 JSON final。将实际识别的每项机会写入 final.items，"
            "逐项填写 Skill 的字段。final.note 只写整体病程、关系和局限。"
            "确实没有机会时，final.items 才为空，并在 final.no_cp_reason 写明已核对的来源句柄及具体理由。"
        )
    earlier_note = None
    for attempt in range(max_repairs + 1):
        name = f"cp-construction-discovery-repair-{attempt:02d}" if attempt else "cp-construction-initial"
        if attempt:
            write(f"{name}-input", request)
        turn = agent.act(canonical(request))
        result = {"ok": turn.ok, "stop": turn.stop, "final": turn.final}
        write(name, result)
        if not turn.ok:
            raise RuntimeError("CONSTRUCTION_DISCOVERY_TECHNICAL_FAILURE:" + turn.stop)
        items = turn.final.get("items")
        reason = turn.final.get("no_cp_reason")
        reasoned_empty = isinstance(reason, str) and bool(reason.strip())
        unsupported_empty = bool(reasoned_empty and source_handles and not (
            source_handles.intersection(re.findall(r"S[0-9]+", reason))
        ))
        if isinstance(items, list) and (items or (reasoned_empty and not unsupported_empty)):
            return result
        request = {
            "task": "repair_discovery",
            "issue": ("CANDIDATE_LIST_REQUIRED" if not isinstance(items, list)
                      else "NO_CP_REASON_MISSING_SOURCE_BASIS" if unsupported_empty else "NO_CP_REASON_REQUIRED"),
            "instruction": "请基于本会话已提供的病例及已完成的检索提交 final.items。"
                           "存在候选时逐项提交。只有审查后确无候选时才提交空列表及 no_cp_reason。",
        }
        if incremental_v6:
            earlier_note = earlier_note or turn.final.get("note")
            if isinstance(earlier_note, str) and earlier_note.strip():
                request["prior_discovery_note"] = earlier_note
            request["instruction"] += (
                "当前会话先前收到的是按来源分组的病例命题。逐项核对先前摘要、资料和已执行的检索，"
                "将其中成立的机会写入 final.items。需要定位许可原文时用 list_sources 或 read_source。"
                "若经核对确无机会，须在 no_cp_reason 关联实际审阅的来源句柄，并解释为何没有机会。"
            )
    raise ValueError("CONSTRUCTION_DISCOVERY_INCOMPLETE")


def review_construction(agent, task_input, source_tools, write, *, historical=None,
                        original_issues=None, review_targets=None, review_sources=None,
                        discovery_only=False, max_repairs=2, incremental_v6=False,
                        validation_events=None, conservative_time=False):
    """Keep candidate identity and merge scoped corrections in the same session."""
    if review_sources is not None and (historical is None or not review_targets or not review_sources):
        raise ValueError("FOCUSED_SOURCES_REQUIRE_CONSTRUCTION_REVIEW_TARGETS")
    task_input = {"stage": "cp-construction-experiment", "input": task_input["input"]}
    assert_model_surface(task_input)
    events = discovery_events(task_input)
    references = evidence_index(events if validation_events is None else validation_events)
    discovery = None
    if historical is None:
        discovery = discover_candidates(agent, task_input, write, max_repairs, incremental_v6=incremental_v6)
        historical = discovery["final"]["items"]
        write("cp-construction-discovery-result", discovery)
        if discovery_only:
            return discovery
    items = [dict(row) if isinstance(row, dict) else {} for row in historical]
    if incremental_v6:
        for item in items:
            if "clinical_phase" in item:
                item["phase"] = item.pop("clinical_phase")
    if not items:
        write("cp-construction-validation", validation_artifact([]))
        return discovery["final"] if discovery is not None else {"items": []}
    labels = {f"CP{i + 1:02d}": i for i in range(len(items))}
    if review_targets is not None and (discovery is not None or set(review_targets) - labels.keys()):
        raise ValueError("INVALID_CONSTRUCTION_REVIEW_TARGETS")
    targets_to_review = set(labels if review_targets is None else review_targets)
    review_input = task_input
    if review_sources is not None:
        sources = []
        for handle in dict.fromkeys(review_sources):
            source = source_tools.source(handle)
            sources.append({**source_timeline(handle, source), "text": source.text})
        review_input = {"stage": task_input["stage"], "input": {"review_sources": sources}}
    original_issues = original_issues or {}
    patch_feedback = {}
    rounds = []
    fields = REVIEW_FIELDS - {"phase"} if incremental_v6 else REVIEW_FIELDS

    def agent_fields(item):
        if incremental_v6 and "phase" in item:
            item = {**item, "clinical_phase": item["phase"]}
        return {key: value for key, value in item.items() if key in fields}

    checked = check_candidates(items, references, source_tools, incremental_v6=incremental_v6,
                               conservative_time=conservative_time)
    for index, row in enumerate(checked):
        for field in ("trigger_refs", "reconstruction_refs"):
            if isinstance(row.get(field), list):
                items[index][field] = row[field]
    pending = {label for label in targets_to_review if (
        not incremental_v6 or review_issues(checked[labels[label]]) or original_issues.get(label)
    )}
    write("cp-construction-validation-initial", validation_artifact(checked))
    late_relation_targets = set()
    for attempt in range(max_repairs + 2):
        if attempt > max_repairs:
            targets = {label: index for label, index in labels.items() if label in late_relation_targets}
        elif attempt or incremental_v6:
            targets = {label: index for label, index in labels.items()
                       if label in targets_to_review and (
                           label in pending or review_issues(checked[index]))}
        else:
            targets = {label: index for label, index in labels.items() if label in targets_to_review}
        if not targets:
            break
        prior_issues = {label: review_issues(checked[index]) for label, index in labels.items()}
        overlaps = overlapping_opportunities(checked) if incremental_v6 and conservative_time else {}
        relation_targets = {
            label: overlaps[label] for label, index in targets.items() if overlaps.get(label) and (
                RELATION_REVIEW_REQUIRED in prior_issues[label].get("relation_issues", ())
                or (prior_issues[label].get("reference_issues")
                    and items[index].get("predecessor_cp") is None and not items[index].get("relation_basis"))
            )
        }
        request = {
            "task": "repair" if incremental_v6 or attempt else "review",
            "candidates": {
                label: {
                    "candidate": agent_fields(items[index]),
                    "issues": {
                        **prior_issues[label],
                        **({"relation_issues": [RELATION_REVIEW_REQUIRED]}
                           if label in relation_targets and "relation_issues" not in prior_issues[label] else {}),
                    },
                    **({"original_review_issue": original_issues[label]} if original_issues.get(label) else {}),
                    **({"prior_patch_issues": patch_feedback[label]} if label in patch_feedback else {}),
                } for label, index in targets.items()
            },
        }
        if not attempt and discovery is None:
            request.update(review_input)
            if review_sources is not None:
                cited = {}
                for index in targets.values():
                    for field in ("trigger_refs", "reconstruction_refs"):
                        refs = items[index].get(field)
                        if isinstance(refs, list):
                            cited.update({ref: references[ref] for ref in refs
                                          if isinstance(ref, str) and ref in references})
                request["candidate_evidence"] = cited
        if review_targets is not None or relation_targets or (incremental_v6 and any(checked[index].get("relation_issues")
                                                                  for index in targets.values())):
            request["neighboring_opportunities"] = {
                label: {key: value for key, value in agent_fields(items[index]).items() if key in {
                    "decision_question", "decision_window_start", "decision_window_end", "phase", "clinical_phase",
                    "disposition", "predecessor_cp", "relation_basis",
                }} for label, index in labels.items() if label not in targets
            }
        request["submission"] = {
            "instruction": (
                "为每个指定 checkpoint 提交一项。先填写 disposition 和独立的 review_reason，"
                "说明该管理机会在临床内容和时序上为何成立、合并或排除。"
                "PASS 同时填写中性 decision_question。其余字段仅提交有变化的内容。"
            ),
            "example": {"final": {"items": [{
                "checkpoint": next(iter(targets)),
                "disposition": "PASS",
                "review_reason": "填写该项成立的临床和时间依据。",
                "decision_question": "填写当时需要判断的管理问题。",
            }]}},
        }
        if incremental_v6:
            request["submission"] = {
                "instruction": "这是局部修复回复，覆盖常规 Construction 输出格式。对 candidates 中每个键恰好提交一项，"
                               "checkpoint 必须逐字使用对应键，作为本次请求的回复绑定信息。"
                               "在 candidate 对象中只提交已修正字段，沿用其余字段及既有引文。"
                               "填写 review_reason；只有需要排除时才提交 disposition=UNPASS。",
                "expected_checkpoint_labels": list(targets),
                "required_item_fields": ["checkpoint", "review_reason", "candidate"],
                "example": {"final": {"items": [
                    {
                        "checkpoint": label,
                        "review_reason": "说明本项核实依据和必要修订。",
                        "candidate": {},
                    }
                    for label in targets
                ]}},
            }
            if any(checked[index].get("time_support_issues") for index in targets.values()):
                request["submission"]["time_support"] = (
                    "核对 issues.time_support_issues 中列出的未绑定句柄和实际时钟。"
                    "若时间定位依赖原文内容而不能由所列时钟核验，请 read_source 后提交 new_citations："
                    "填写 source_handle、逐字 quote、trigger 或 reconstruction 的 role，必要时加 occurrence。"
                    "若该来源不支持该时点，请修订 time_basis 和 time_support。"
                    "区分检查发生、结果可获得、正式报告形成及事后回顾。"
                )
            if any(flag["code"] in {"EXPLAIN_LATE_REPORT_TRIGGER_CONTENT", "TRIGGER_EVENT_CLOCK_AFTER_CP"}
                   for index in targets.values() for flag in checked[index].get("temporal_flags", ())):
                late_refs = sorted({
                    flag["evidence_ref"]
                    for index in targets.values()
                    for flag in checked[index].get("temporal_flags", ())
                    if flag.get("code") in {"EXPLAIN_LATE_REPORT_TRIGGER_CONTENT", "TRIGGER_EVENT_CLOCK_AFTER_CP"}
                    and isinstance(flag.get("evidence_ref"), str)
                })
                request["submission"]["trigger_timing"] = {
                    "instruction": (
                        "核对 temporal_flags 中的来源和时钟。以下 evidence_ref 被程序标记为记录时钟晚于当前决策边界："
                        + ", ".join(late_refs)
                        + "。逐项核对后，不要仅补充另一条引文却继续将这些较晚 evidence_ref 留在 trigger_refs。"
                        "只有原文明确证明同一信息在当前边界前已被临床团队获得时，才保留并说明该先行依据；"
                        "否则从 trigger_refs 移除，将较晚来源作为回顾性背景，或改用当时已有且已核实的原始证据。"
                        "不得依据后续记录擅自移动决策边界或把不同时间的检查互相替代。"
                    ),
                    "flagged_evidence_refs": late_refs,
                }
                if conservative_time:
                    request["submission"]["trigger_timing"]["instruction"] = (
                        "将晚于研究信息截止的报告移出 trigger_refs 或移到 reconstruction_refs。"
                        "若同期病程已明确记载相关发现，直接引用同期原文。也可依据剩余临床信息重写问题，"
                        "保留有意义的取证或复评机会。不要移动截止来迁就晚发结果。"
                    )
            if any(flag["code"].startswith("LATE_TRIGGER_") for index in targets.values()
                   for flag in checked[index].get("temporal_flags", ())):
                request["submission"]["late_trigger_explanations"] = (
                    "引用晚发的本次检查结果时，在对应来源的 late_trigger_explanations 提交 "
                    "{\"reason\": \"说明同次检查和具体前置事实依据\", \"support_source\": \"已引用的佐证来源句柄\"}。"
                    "早于本次检查的文书不能佐证本次检查发现。若描述既往或外院结果，请核对并改引对应原文。"
                    "缺少该次检查结果的可信前置依据时，修正引用或将其保留为回顾性重建证据。"
                )
            quote_issues = [
                issue
                for index in targets.values()
                for issue in checked[index].get("reference_issues", ())
                if isinstance(issue, dict) and "DEEP-B08" in str(issue.get("error", ""))
            ]
            if quote_issues:
                request["submission"]["exact_quote_binding"] = (
                    "存在 DEEP-B08 精确引文绑定失败。重新读取对应 source_handle，"
                    "从原文逐字复制较短、连续且可直接定位的区段，保留原有标点和换行，不使用省略号或改写。"
                    "如果错误引文只是附加支持，且其余已绑定引文仍足以支持该候选，可从 new_citations 删除该条。"
                    "不要原样重复此前无法绑定的 quote。"
                )
            if relation_targets:
                request["submission"]["adjacent_relationships"] = {
                    "compare": relation_targets,
                    "instruction": (
                        "核对所列相邻记录的逐字原文，说明是同一路径的后续管理判断、重复记载还是独立机会。"
                        "承接填写 predecessor_cp；重复填写 disposition=UNPASS 和 merged_into；"
                        "确有独立机会才明确填写 predecessor_cp=null。"
                        "在 relation_basis 写明依据，并引用两侧可绑定的 evidence_ref 或 source_handle。"
                        "可用已有引文，必要时用 read_source 和 new_citations 补充。"
                        "若证据不足，在 review_reason 说明仍待审并保留关系字段。"
                        "保留候选及其原时间区间，不用调整时间消除相交。"
                    ),
                }
        # The agent's earlier submissions stay in its session. Send only
        # corrected items plus the directory of candidate labels on repair.
        assert_model_surface(request)
        write(f"cp-construction-review-{attempt:02d}-input", request)
        try:
            turn = agent.act(canonical(request))
        except RuntimeError as exc:
            rounds.append({"attempt": attempt, "status": "TECHNICAL_FAILURE",
                           "targets": list(targets), "error": str(exc)})
            write("cp-construction-review-rounds", rounds)
            break
        response = {"ok": turn.ok, "stop": turn.stop, "final": turn.final}
        write(f"cp-construction-review-{attempt:02d}-result", response)
        revisions = turn.final.get("items") if turn.ok else None
        if (conservative_time and turn.ok and len(targets) == 1
                and turn.final.keys() == {"checkpoint", "review_reason", "candidate"}
                and turn.final["checkpoint"] == next(iter(targets)) and isinstance(turn.final["candidate"], dict)):
            # A single correctly bound patch needs no model round trip to wrap it in a list.
            revisions = [turn.final]
        changes, errors, submitted = {}, [], set()
        if isinstance(revisions, list):
            counts = defaultdict(int)
            for row in revisions:
                if isinstance(row, dict) and isinstance(row.get("checkpoint"), str):
                    counts[row["checkpoint"]] += 1
            errors.extend({"checkpoint": label, "code": "REVIEW_CHECKPOINT_DUPLICATE"}
                          for label, count in counts.items() if label in targets and count > 1)
            for row in revisions:
                if not isinstance(row, dict):
                    errors.append("REVIEW_ITEM_INVALID")
                    continue
                label = row.get("checkpoint")
                if not isinstance(label, str) or not label.strip():
                    errors.append({"checkpoint": label, "code": "REVIEW_CHECKPOINT_REQUIRED"})
                    continue
                if label not in targets:
                    errors.append({"checkpoint": label, "code": "REVIEW_CHECKPOINT_OUT_OF_SCOPE"})
                    continue
                if counts[label] != 1:
                    continue
                if incremental_v6 and isinstance(candidate := row.get("candidate"), dict) and (
                    candidate.keys() <= fields and candidate.keys().isdisjoint(row)
                ):
                    row = {**{key: value for key, value in row.items() if key != "candidate"}, **candidate}
                feedback = request["candidates"][label]
                echoed = {
                    field for field in ("issues", "original_review_issue", "prior_patch_issues")
                    if field in feedback and field in row and row[field] == feedback[field]
                }
                unexpected = sorted(row.keys() - fields - {"checkpoint"} - echoed)
                if unexpected:
                    errors.append({"checkpoint": label, "code": "REVIEW_ITEM_UNEXPECTED_FIELDS",
                                   "fields": unexpected})
                    continue
                valid_disposition = (incremental_v6 and "disposition" not in row
                                     or row.get("disposition") in ("PASS", "UNPASS"))
                if not valid_disposition:
                    errors.append({"checkpoint": label, "code": "REVIEW_DISPOSITION_REQUIRED",
                                   "fields": ["disposition"]})
                reason = row.get("review_reason")
                valid_reason = isinstance(reason, str) and bool(reason.strip())
                if not valid_reason:
                    errors.append({"checkpoint": label, "code": "REVIEW_REASON_REQUIRED",
                                   "fields": ["review_reason"]})
                if not valid_disposition or not valid_reason:
                    continue
                if (not incremental_v6 and row["disposition"] == "PASS"
                        or incremental_v6 and "decision_question" in row) and (
                    not isinstance(row.get("decision_question"), str) or not row["decision_question"].strip()
                ):
                    errors.append({"checkpoint": label, "code": "REVIEWED_DECISION_QUESTION_REQUIRED"})
                    continue
                submitted.add(label)
                index = targets[label]
                patch = {key: value for key, value in row.items() if key in fields
                         and (incremental_v6 or key != "new_citations" or value is not None)}
                if incremental_v6 and "clinical_phase" in patch:
                    patch["phase"] = patch.pop("clinical_phase")
                if label in relation_targets:
                    allowed = RELATION_FIELDS | {"review_reason", "new_citations"}
                    if set(prior_issues[label]) != {"relation_issues"}:
                        allowed |= fields - {"decision_window_start", "decision_window_end"}
                    if outside := patch.keys() - allowed:
                        errors.append({"checkpoint": label, "code": "RELATION_REPAIR_FIELD_OUT_OF_SCOPE",
                                       "fields": sorted(outside)})
                        patch = {key: value for key, value in patch.items() if key in allowed}
                    if patch.keys() & (RELATION_FIELDS - {"disposition"}) or patch.get("disposition") == "UNPASS":
                        proposal = {**items[index], **patch}
                        basis = proposal.get("relation_basis")
                        ids = set(re.findall(r"[A-Za-z0-9_.-]+", basis)) if isinstance(basis, str) else set()
                        repeated = proposal.get("disposition") == "UNPASS"
                        peer = proposal.get("merged_into") if repeated else proposal.get("predecessor_cp")
                        peers = [peer] if isinstance(peer, str) and peer in labels else relation_targets[label]
                        cited = check_candidate({**proposal, "disposition": "PASS"}, index, references, source_tools,
                                                incremental_v6=True, conservative_time=conservative_time)
                        if ((repeated and peer not in peers) or not ids & cited_relation_evidence(cited)
                                or not any(ids & cited_relation_evidence(checked[labels[other]]) for other in peers)):
                            errors.append({"checkpoint": label, "code": "RELATION_EVIDENCE_NOT_BOUND"})
                            patch = {key: value for key, value in patch.items() if key not in RELATION_FIELDS}
                changes[label] = {key: value for key, value in patch.items() if items[index].get(key) != value}
                items[index].update(patch)
        else:
            errors.append("REVIEW_RESPONSE_INCOMPLETE:" + turn.stop)
        pending.difference_update(submitted)
        if missed := targets.keys() - submitted:
            errors.append({"code": "MISSING_REVIEW_PATCHES", "checkpoints": sorted(missed)})
        missing_checkpoint = any(
            isinstance(entry, dict) and entry.get("code") == "REVIEW_CHECKPOINT_REQUIRED"
            for entry in errors
        )
        out_of_scope_checkpoint = any(
            isinstance(entry, dict) and entry.get("code") == "REVIEW_CHECKPOINT_OUT_OF_SCOPE"
            for entry in errors
        )
        patch_feedback = {}
        for label in missed:
            feedback = [
                ({"code": entry["code"], "fields": entry["fields"]}
                 if "fields" in entry else entry["code"])
                for entry in errors
                if isinstance(entry, dict) and entry.get("checkpoint") == label
            ]
            if missing_checkpoint or (out_of_scope_checkpoint and label not in counts):
                feedback.append({"code": "REVIEW_CHECKPOINT_REQUIRED", "expected_checkpoint": label})
            patch_feedback[label] = feedback or ["MISSING_REVIEW_PATCH"]
        checked = check_candidates(items, references, source_tools, incremental_v6=incremental_v6,
                               conservative_time=conservative_time)
        if attempt == max_repairs and incremental_v6 and conservative_time:
            resolved_overlaps = overlapping_opportunities(checked)
            late_relation_targets = {
                label for label in targets_to_review if resolved_overlaps.get(label)
                and set(review_issues(checked[labels[label]])) == {"relation_issues"}
                and RELATION_REVIEW_REQUIRED in checked[labels[label]]["relation_issues"]
                and not prior_issues[label].get("relation_issues")
                and any(prior_issues[other].get("reference_issues")
                        for other in [label, *resolved_overlaps[label]])
            }
        for index, row in enumerate(checked):
            for field in ("trigger_refs", "reconstruction_refs"):
                if isinstance(row.get(field), list):
                    items[index][field] = row[field]
        rounds.append({"attempt": attempt, "targets": list(targets), "changes": changes,
                       "errors": errors, "result_sha256": digest(response),
                       "checks": {label: review_issues(checked[index]) for label, index in targets.items()}})
        write("cp-construction-review-rounds", rounds)
        write("cp-construction-validation", validation_artifact(checked))

    for label in pending:
        row = checked[labels[label]]
        row["validation_status"] = "REVIEW_REQUIRED"
        row.setdefault("contract_issues", []).append("CONSTRUCTION_REVIEW_NOT_RETURNED")
    write("cp-construction-validation", validation_artifact(checked))
    return {**(discovery["final"] if incremental_v6 and discovery else {}), "items": items}
