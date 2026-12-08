"""Build distinct coordinator projections from verified Layer 1 material and Layer 2 traces."""

import argparse
from collections import defaultdict
from hashlib import sha256
import json
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.contracts.pdac_v21.memory_decision import ConditionCommitment, DecisionPlan, PatientMemorySnapshot
from pancreatic_agent.episode_construction.episode_materialization import decision_interval
from pancreatic_agent.episode_construction.evidence_visibility import clinical_type
from pancreatic_agent.sequential.cognitive_commitments import binding_ref, inspect_commitment, project_commitment
from pancreatic_agent.sequential.cognitive_operations import SourcePermissions, model_objects, read_revisions, working_memory
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256, verify_sealed
from pancreatic_agent.sequential.memory import _validate_evidence
from pancreatic_agent.sequential.replay import object_ref

from ..p2_checkpoint_fhir import packet_from_doctor_bundle
from ..p2_checkpoint_harness.materialized_replay import load_materialized
from ..p2_checkpoint_harness.run_batch_validation import git
from ..p2_checkpoint_harness.run_materialized_replay import ROOT, private_destination, source_arguments
from ..p2_checkpoint_harness.run_materialized_rsi import load_trace
from ..p2_checkpoint_harness.run_materialized_transfer import candidate_strategy
from ..p2_checkpoint_harness.materialized_repair import RepairArtifacts
from ..p2_checkpoint_harness.run_ebu_repair import persisted
from ..p2_checkpoint_harness.stages.actions import load_dictionary
from .study_forms import MODES
from .study_review import check_id, licensed_content, read, write_once


def _document_index(replay):
    return {(source.source_id, source.source_version): (source, handle)
            for handle, source in replay.archive.pool.sources.items()}


def _time(source, text):
    # Retain a displayed document clock only when its literal is in this view.
    return min((clock.get("original_value_as_permitted") or clock.get("parsed_value")
                for clock in source.clocks
                if (clock.get("original_value_as_permitted") or clock.get("parsed_value") or "∅") in text), default="")


def _row(identity, source, handle, text):
    return {"id": identity, "source": "文书 " + handle, "type": clinical_type(source) or "临床文书",
            "time": _time(source, text), "text": text}


def materialized_license(replay, cp):
    release, packet = replay.harness.development_release(cp)
    sources = _document_index(replay)
    evidence = []
    for item in release.permitted_citations:
        source, handle = sources[item.source_id, item.source_version]
        evidence.append(_row(item.citation_id, source, handle, item.exact_quote))
    task = packet["task"]
    label = next(label for label, checkpoint in replay.archive.checkpoints.items() if cp == checkpoint.checkpoint_id)
    return licensed_content({"patient": replay.archive.alias, "episode": replay.episode_id, "checkpoint": cp,
             "checkpoint_label": label,
             "clinical_status": replay.receipt["clinical_status"],
             "revision": release.checkpoint_ref.revision_id, "time": task["time_boundary_raw"],
             "question": task["assessment_purpose"], "packet_sha256": packet["packet_sha256"], "evidence": evidence})


def fhir_license(bundle, metadata, expected_sha256):
    """Validate the existing FHIR doctor projection before associating the coordinator's metadata."""
    packet = packet_from_doctor_bundle(bundle, expected_packet_sha256=expected_sha256)
    required = {"patient", "episode", "time", "question"}
    if not required <= set(metadata) <= required | {"checkpoint_label"}:
        raise ValueError("UNEXPECTED_DOCTOR_BUNDLE_METADATA")
    from ..p2_checkpoint_fhir.common import EXT
    basic = next(row["resource"] for row in bundle["entry"] if row["resource"]["resourceType"] == "Basic")
    episode = next((row["valueString"] for row in basic["extension"] if row["url"] == EXT + "episode-id"), None)
    if episode is not None and episode != metadata["episode"]:
        raise ValueError("FHIR_REVIEW_EPISODE_BINDING_MISMATCH")
    return licensed_content({**metadata, "checkpoint": packet["target"]["checkpoint_id"],
            "revision": packet["packet_version"], "packet_sha256": packet["packet_sha256"],
            "evidence": [{"id": item["material_id"], "type": "许可文书", "source": f"文书 {index}",
                          "time": "", "text": item["text"]}
                         for index, item in enumerate(packet["materials"], 1) if item["text"]]})


def review_timeline(replay):
    intervals = {cp.checkpoint_id: decision_interval(cp) for cp in replay.archive.checkpoints.values()}
    steps = replay.schedule.steps
    return {
        "patient": replay.archive.alias,
        "episode": replay.episode_id,
        "checkpoints": [{
            "checkpoint": cp,
            "licensed_sha256": canonical_sha256(materialized_license(replay, cp)),
            "state_parent": parent,
            "predecessors": [other for other, _, _ in steps if other != cp
                             and intervals[other].relative_to(intervals[cp]) == "BEFORE"],
        } for cp, parent, _ in steps],
    }


def _target(identity, kind, label, *, text="", evidence=(), **fields):
    return {"id": identity, "kind": kind, "label": label, "text": text,
            "evidence": sorted(set(evidence)), **fields}


def _management_candidates(archive, evidence):
    """Read the source-bound Discovery nodes that fed V6 Construction."""
    name = "cp-construction-input.json"
    raw = (archive.path / name).read_bytes()
    if sha256(raw).hexdigest() != archive.hashes[name]:
        raise ValueError("MATERIAL_REVIEW_CANDIDATE_INPUT_CHANGED")
    rows = json.loads(raw)["input"]["input"]["clinical_events"]
    for row in rows:
        proposal = row["discovery_statement"]
        if proposal["event_kind"] != "ACTUAL_DECISION" or proposal["scope"] == "NO":
            continue
        anchors = []
        for ref in row["evidence"]:
            binding = archive.pool.resolve(ref["evidence_ref"])
            source = archive.pool.sources[binding.handle]
            anchor = binding.anchor
            if anchor is None:
                raise ValueError("MATERIAL_REVIEW_CANDIDATE_ANCHOR_REQUIRED")
            identity = "event-source-" + canonical_sha256(
                [binding.handle, anchor.start, anchor.end])[:24]
            evidence[identity] = _row(identity, source, binding.handle, anchor.exact_quote)
            anchors.append(identity)
        yield _target("event-" + row["candidate_handle"], "management_event",
                      "发现阶段提议的实际管理事件" + (" · 范围待核" if proposal["scope"] == "UNCERTAIN" else ""),
                      text=proposal["statement"], evidence=anchors)


def material_projection(replay, mode, audit_evidence=()):
    """Only the full-course review modes receive full records or cross-CP packets."""
    if mode not in {"origin", "material"}:
        raise ValueError("FULL_COURSE_REVIEW_MODE_REQUIRED")
    original = [_row("original-" + handle, source, handle, source.text)
                for source, handle in _document_index(replay).values() if source.authorized and source.text.strip()]
    declarations = replay.receipt["observation_scope"]
    observed = f'{declarations["start"]} 至 {declarations["end"]}'
    episode_id = replay.episode_id or "MATERIALIZED-EPISODE-" + canonical_sha256(replay.receipt)[:24]
    license = {"patient": replay.archive.alias, "episode": episode_id, "checkpoint": "episode",
               "revision": "development-1", "time": observed,
               "clinical_status": replay.receipt["clinical_status"],
               "question": "核对观察范围内病历记载的管理判断和研究资料。",
               "packet_sha256": canonical_sha256(replay.receipt), "evidence": original}
    if mode == "origin":
        return {"license": license}
    contexts = {cp: materialized_license(replay, cp) for cp, _, _ in replay.schedule.steps}
    evidence = {row["id"]: row for content in contexts.values() for row in content["evidence"]}
    evidence.update({row["id"]: row for row in original})
    by_source = {doc["source"]: doc["id"] for doc in original}
    groups = {"文书 " + handle: identity for handle, identity in replay.archive.pool.evidence_ids.items()}
    targets = [_target("episode", "episode", "病程轨迹与遗漏的决策机会")]
    intervals = {label: decision_interval(cp) for label, cp in replay.archive.checkpoints.items()}
    ordered = sorted(intervals, key=lambda label: (intervals[label] is None,
                     intervals[label].start.isoformat() if intervals[label] else "", label))
    for label in ordered:
        checkpoint = replay.archive.checkpoints[label]
        cp_id = checkpoint.checkpoint_id
        content = contexts.get(cp_id)
        targets.append(_target(cp_id, "checkpoint", f"{label} · 决策有效性与粒度",
             time=checkpoint.boundary_raw or "", text=checkpoint.decision_question or "",
             evidence=(by_source["文书 " + handle] for handle in checkpoint.trigger_spans
                       if "文书 " + handle in by_source)))
        if content:
            after = [row["id"] for row in content["evidence"]]
            sources = [by_source[row["source"]] for row in content["evidence"] if row["source"] in by_source]
            targets.append(_target(cp_id + "-packet", "packet", f"{label} · 信息忠实性",
                                   evidence=sources, after_evidence=after, time=content["time"]))
    labels = {cp.checkpoint_id: label for label, cp in replay.archive.checkpoints.items()}
    for cp, parent, _ in replay.schedule.steps:
        if parent is None:
            continue
        earlier, later = contexts[parent], contexts[cp]
        linked = labels[parent] + " → " + labels[cp]
        period = earlier["time"] + " → " + later["time"]
        old, new = defaultdict(set), defaultdict(set)
        for view, source_groups in ((earlier, old), (later, new)):
            for row in view["evidence"]:
                source_groups[groups[row["source"]]].add(row["id"])
        targets.append(_target(cp + "-link", "link", linked, time=earlier["time"] + " → " + later["time"],
                               before_evidence=sorted(set().union(*old.values())),
                               after_evidence=sorted(set().union(*new.values()))))
        for identity in sorted(old.keys() | new.keys()):
            before, after = old[identity], new[identity]
            if before == after:
                continue
            change = "新增交付" if not before else "撤回交付" if not after else "交付区段改变"
            sources = {by_source[evidence[ref]["source"]] for ref in before | after if evidence[ref]["source"] in by_source}
            targets.append(_target("change-" + canonical_sha256([parent, cp, identity])[:24], "change",
                                   f"{linked} · {change}", evidence=sources, time=period,
                                   before_evidence=sorted(before), after_evidence=sorted(after)))
    targets.extend(_management_candidates(replay.archive, evidence))
    # Explicit sampling selects evidence-by-CP units, including source spans omitted from release.
    for cp, doc_id in audit_evidence:
        if cp not in contexts or doc_id not in evidence:
            raise ValueError("MATERIAL_AUDIT_ITEM_OUTSIDE_COURSE")
        source = evidence[doc_id]["source"]
        current_excerpts = [row["id"] for row in contexts[cp]["evidence"] if row["source"] == source]
        original_id = by_source.get(source)
        targets.append(_target("audit-" + canonical_sha256([cp, doc_id])[:24], "evidence",
                               labels[cp] + " · " + source,
                               evidence=(doc_id, original_id) if original_id else (doc_id,),
                               after_evidence=current_excerpts, time=contexts[cp]["time"]))
    license["evidence"] = list(evidence.values())
    return {"license": license, "targets": targets}


def _scope(replay, frame):
    cp = frame.release.checkpoint_ref.artifact_id
    return SourcePermissions(frame.release, replay.harness.get_snapshot(cp)["snapshot"],
                             replay.harness.evidence_ledger(frame.memory.patient_id))


def _frame_context(replay, frame, artifacts, *, memory=None, decision_commitments=None):
    scope = _scope(replay, frame)
    memory = frame.memory if memory is None else memory
    decision_commitments = frame.commitments if decision_commitments is None else decision_commitments
    if frame.operation_execution is None:
        citations = {item.citation_id: item for item in frame.release.permitted_citations}
        evidence_by_object = {}
        for item in memory.evidence:
            _validate_evidence(item, citations)
            evidence_by_object[item.model_evidence_id] = {item.permitted_citation_id}
        for item in (*memory.beliefs, *memory.uncertainties):
            identity = item.belief_id if hasattr(item, "belief_id") else item.uncertainty_id
            basis = (*item.support_evidence_ids, *getattr(item, "conflict_evidence_ids", ()))
            evidence_by_object[identity] = set().union(*(evidence_by_object[key] for key in basis))
        commitments = []
        for item in decision_commitments:
            verify_sealed(item)
            if not set(item.depends_on_evidence_ids + item.depends_on_uncertainty_ids) <= evidence_by_object.keys():
                continue
            if item.checkpoint_ref == frame.release.checkpoint_ref:
                commitments.append(_commitment_text(item))
        return frozenset(evidence_by_object), evidence_by_object, commitments
    revisions = read_revisions(memory, artifacts.read)
    current = working_memory(memory, revisions, scope, typed=True)
    evidence_by_object = {key: {span.citation_id for span in revision.basis
                               if span.citation_id in scope.citations}
                          for key, revision in revisions.items() if key in current.ids}
    commitments = []
    for item in decision_commitments:
        dependencies = inspect_commitment(item, memory, revisions, current.ids, artifacts.read)
        projected = project_commitment(item, dependencies)
        if projected is None:
            continue
        if item.checkpoint_ref == frame.release.checkpoint_ref:
            commitments.append(_commitment_text(item))
        elif "management_logic" in projected:
            logic = projected["management_logic"]
            directions = {"ADVANCE_PLAN": "推进", "CONTINUE_CURRENT_PLAN": "维持当前管理",
                          "DEFER_AND_REASSESS": "暂缓并再评估", "REDIRECT_PLAN": "转入替代管理"}
            commitments.append("承接的条件性承诺\n" + "，".join(
                label + "：" + directions[logic[key]] for key, label in (
                    ("if_satisfied", "满足"), ("if_not_satisfied", "不满足"), ("if_undetermined", "未定"))))
    return current.ids, evidence_by_object, commitments


def _texts(values):
    return "\n".join(str(value) for value in values if value)


def _commitment_text(item):
    return _texts([item.original_expression, "下一步：" + item.constrained_next_step,
                   "满足：" + item.on_satisfied, "不满足：" + item.on_not_satisfied,
                   "未定：" + item.on_undetermined])


def plan_target(plan, information_codes, evidence_by_object, commitments, action_labels):
    keys = {*plan.supporting_evidence_refs, *plan.unresolved_issue_refs,
            *(ref.artifact_id for ref in plan.supporting_belief_refs)}
    actions = []
    numbers = {item.action_instance_id: i for i, item in enumerate(plan.actions, 1)}
    for item in plan.actions:
        keys.update(item.evidence_refs)
        keys.update(item.uncertainty_refs)
        constraints = [f"完成动作 {numbers[key]} 后" for key in item.depends_on_action_ids]
        label = action_labels.get(item.action_code, item.target)
        actions.append({"id": item.action_instance_id,
            "text": _texts([label, item.target if item.target != label else "", item.purpose,
                            item.timing, *(f"{key}：{value}" for key, value in item.parameters),
                            *item.prerequisites, *constraints]),
            "information": item.action_code in information_codes})
    refs = set().union(*(evidence_by_object.get(key, set()) for key in keys))
    return _target(plan.object_id, "plan", "管理计划", evidence=refs, mode=plan.mode.value,
        text=_texts([plan.proposed_next_step, plan.alternative_pathway, plan.reassessment_plan]),
        actions=actions, conditions="\n\n".join(commitments))


def _plan_text(plan):
    return _texts([MODES[plan["mode"]], *(a["text"] for a in plan["actions"]), plan["conditions"], plan["text"]])


def _memory_text(kind, item):
    uncertainty_status = {"UNRESOLVED": "未解决", "PARTIALLY_RESOLVED": "部分解决", "RESOLVED": "已解决",
                          "NO_LONGER_RELEVANT": "不再相关", "UNDETERMINED": "无法判断"}
    if kind == "E":
        return _texts([item.reported_clinical_object, item.exact_quote])
    if kind == "B":
        return _texts([item.state_value, item.reason])
    return _texts([item.question, item.next_key_step, item.potentially_decisive_evidence,
                   uncertainty_status[item.status.value],
                   {"YES": "阻断下一步", "NO": "不阻断下一步", "UNCERTAIN": "阻断性未定"}[item.blocking]])


def mechanism_targets(replay, frame, artifacts, visible, evidence_by_object, plan, previous=None):
    rows = []
    content = {}
    for identity, (kind, item) in model_objects(frame.memory).items():
        if identity in visible:
            content[identity] = _memory_text(kind, item)
            rows.append(_target(identity, kind, {"E": "证据感知", "B": "患者认知", "U": "未解决问题"}[kind],
                                text=content[identity], evidence=evidence_by_object[identity]))
    prior_content, prior_basis = {}, {}
    if previous is not None:
        scope = _scope(replay, frame)
        revisions = read_revisions(previous.memory, artifacts.read)
        prior = working_memory(previous.memory, revisions, scope, typed=True)
        for identity, (kind, item) in model_objects(previous.memory).items():
            if identity in prior.ids:
                prior_content[identity] = _memory_text(kind, item)
                prior_basis[identity] = {span.citation_id for span in revisions[identity].basis
                                         if span.citation_id in scope.citations}
    rows.append(_target(plan["id"], "decision", "管理推理", evidence=plan["evidence"], text=_plan_text(plan)))
    for item in frame.memory.update_log:
        if item.current_object_id not in visible:
            continue
        label = {"ADDED": "新增", "MODIFIED": "修订", "KEPT": "保持",
                 "NOT_REASSESSED": "本次未复核"}[item.update_type]
        earlier = item.previous_object_id
        basis = evidence_by_object[item.current_object_id] | prior_basis.get(earlier, set())
        rows.append(_target(item.update_id, "update", label, evidence=basis, text=item.reason,
                            before_text=prior_content.get(earlier, ""), after_text=content[item.current_object_id]))
    rows.append(_target("coverage-" + frame.release.checkpoint_ref.artifact_id, "coverage", "关键遗漏及跨时点未更新"))
    return rows


def _repaired_commitments(artifacts, plan):
    inherited = {}
    for ref in plan.inherited_commitment_refs:
        item = ConditionCommitment.model_validate_json(artifacts.read(ref), strict=True)
        verify_sealed(item)
        inherited[item.commitment_id] = item
    commitments = []
    for identity in plan.commitment_ids:
        if identity in inherited:
            commitments.append(inherited[identity])
            continue
        directory = artifacts.root / ("COMMITMENT-" + check_id(identity))
        matches = []
        for path in directory.glob("*/*.json"):
            item = ConditionCommitment.model_validate_json(path.read_bytes(), strict=True)
            if item.output_sha256 == plan.content_sha256:
                verify_sealed(item)
                if path.stem != object_ref(item).sha256 or item.commitment_id != identity:
                    raise ValueError("REVIEW_REPAIR_COMMITMENT_MISMATCH")
                matches.append(item)
        if len(matches) != 1:
            raise ValueError("REVIEW_REPAIR_COMMITMENT_NOT_UNIQUE")
        commitments.append(matches[0])
    return tuple(commitments)


def repair_target(path, replay, frame, archive, evidence_ids, action_labels):
    receipt = read(path / "repair.json")
    if (receipt["fixed_release"] != object_ref(frame.release).model_dump(mode="json")
            or receipt["fixed_replay_input_sha256"] != frame.replay.exact_input_sha256):
        raise ValueError("REVIEW_REPAIR_CONTEXT_MISMATCH")
    artifacts = RepairArtifacts(path / "artifacts", archive)
    memory = persisted(artifacts.root, receipt["memory_ref"], PatientMemorySnapshot)
    plan = persisted(artifacts.root, receipt["plan_ref"], DecisionPlan)
    if (memory.checkpoint_ref != frame.release.checkpoint_ref or memory.patient_id != frame.memory.patient_id
            or plan.checkpoint_ref != frame.release.checkpoint_ref or plan.patient_id != memory.patient_id
            or plan.memory_ref != object_ref(memory) or plan.input_packet_hash != frame.plan.input_packet_hash):
        raise ValueError("REVIEW_REPAIR_RESULT_MISMATCH")
    original = frame.operation_execution
    execution = json.loads(artifacts.read(ArtifactRef.model_validate(receipt["operation_execution_ref"])))
    if execution["output_memory_ref"] != receipt["memory_ref"]:
        raise ValueError("REVIEW_REPAIR_OPERATION_MISMATCH")
    before, after, citations, affected = [], [], set(), set()
    original_revisions = read_revisions(frame.memory, archive.read)
    repaired_revisions = read_revisions(memory, artifacts.read)
    permitted = {row.citation_id: row for row in frame.release.permitted_citations}
    for rejection in original["operation_attempts"]:
        if rejection["code"] != "QUOTE_OCCURRENCE_AMBIGUOUS":
            continue
        index = rejection["operation_index"]
        for output, record, revisions in ((before, original, original_revisions), (after, execution, repaired_revisions)):
            operation = next(row for row in record["changes"] if row["index"] == index)
            identity = operation["after_ref"]["artifact_id"]
            bound = revisions[identity].source
            affected.add(identity)
            if bound.citation_id not in evidence_ids:
                raise ValueError("REVIEW_REPAIR_SOURCE_OUTSIDE_LICENSE")
            citation = permitted[bound.citation_id]
            start, end = bound.start - citation.start, bound.end - citation.start
            text = citation.exact_quote
            if start < 0 or text[start:end] != bound.exact_quote:
                raise ValueError("REVIEW_REPAIR_ANCHOR_MISMATCH")
            output.append(text[max(0, start - 160):start] + "【" + text[start:end] + "】" + text[end:end + 160])
            citations.add(bound.citation_id)
    if not before or not after:
        raise ValueError("REVIEW_REPAIR_NO_COMPARABLE_OUTPUT")
    for output, state, decision, saved, store in (
        (before, frame.memory, frame.plan, frame.commitments, archive),
        (after, memory, plan, _repaired_commitments(artifacts, plan), artifacts),
    ):
        visible, basis, commitments = _frame_context(replay, frame, store, memory=state, decision_commitments=saved)
        for identity, (kind, item) in model_objects(state).items():
            if identity in visible and kind in {"B", "U"} and affected.intersection(item.support_evidence_ids):
                output.append(_memory_text(kind, item))
                citations.update(basis[identity])
        summary = plan_target(decision, set(), basis, commitments, action_labels)
        output.append("管理计划\n" + _plan_text(summary))
        citations.update(summary["evidence"])
    learning = {}
    candidate_path = path / "learning" / "candidate.json"
    if candidate_path.is_file():
        _, _, skill, unit, _, _ = candidate_strategy(candidate_path)
        retry, = (binding_ref(item) for item in unit.input_bindings if item.role == "actor-retry")
        if canonical_sha256(receipt) != retry.sha256:
            raise ValueError("REVIEW_REPAIR_LEARNING_BINDING_MISMATCH")
        learning["lesson"] = _texts([unit.transferable_rule, skill.trigger, *skill.procedure,
                                     skill.exit_and_uncertainty_conditions])
    return _target("repair-" + memory.revision_id, "repair", "匿名修复对照", left=_texts(before),
        right=_texts(after), evidence=citations,
        relationship="比较两份输出的原文定位、相关患者认知和管理计划。", **learning)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    source_arguments(parser, visibility_required=False)
    parser.add_argument("--doctor-bundle", type=Path)
    parser.add_argument("--packet-sha256", help="Expected packet digest from the independent assignment")
    parser.add_argument("--doctor-metadata", type=Path, help="Coordinator-approved patient, episode, time and question")
    parser.add_argument("--mode", choices=("timeline", "reference", "material", "origin", "plans", "mechanism", "rsi"),
                        required=True)
    parser.add_argument("--at", help="CP label for the individual review")
    parser.add_argument("--replay", type=Path, action="append", default=[])
    parser.add_argument("--repair", type=Path, help="Private directory of a matched original-actor retry")
    parser.add_argument("--audit-evidence", type=Path, help="JSON list of sampled [checkpoint id, evidence id] units")
    parser.add_argument("--information-codes", type=Path, help="Coordinator-approved JSON list of action codes for Q3")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.doctor_bundle:
        if (args.mode not in {"reference", "timeline"} or not args.packet_sha256 or not args.doctor_metadata
                or args.visibility_run or args.replay or args.review or args.dispositions or args.checkpoint or args.at):
            parser.error("doctor-bundle requires reference or timeline mode, metadata and trusted packet hash")
        license = fhir_license(read(args.doctor_bundle), read(args.doctor_metadata), args.packet_sha256)
        result = {"license": license} if args.mode == "reference" else {
            "patient": license["patient"], "episode": license["episode"],
            "checkpoints": [{"checkpoint": license["checkpoint"], "licensed_sha256": canonical_sha256(license)}],
        }
        write_once(private_destination(args.output), canonical_json(result))
        return
    if not args.visibility_run or args.packet_sha256 or args.doctor_metadata:
        parser.error("provide --visibility-run or a complete doctor-bundle assignment")
    if args.mode == "plans" and not (args.replay and args.information_codes):
        parser.error("plans requires one or more audited replays and an information action mapping")
    if args.mode == "mechanism" and len(args.replay) != 1:
        parser.error("mechanism requires exactly one audited replay")
    if args.mode == "rsi" and len(args.replay) != (1 if args.repair else 2):
        parser.error("rsi requires an original replay plus a repair, or two audited strategy runs")
    if args.mode in {"reference", "plans", "mechanism", "rsi"} and not args.at:
        parser.error("--at is required for a checkpoint review")
    trace = []
    if args.replay:
        paths = args.replay
        for args.replay in paths:
            case, frames, artifacts, schedule, _ = load_trace(
                args, allow_baselines=args.mode == "plans", purposes=("D_evo", "D_accept"))
            trace.append((case, frames, artifacts, schedule))
        replay = trace[0][0]
    else:
        replay = load_materialized(args.visibility_run, requested=args.checkpoint, review_paths=args.review,
                                   dispositions=args.dispositions, code_commit=git(ROOT, "rev-parse", "HEAD"))
    if replay.harness is None and args.mode not in {"material", "origin"}:
        raise ValueError("NO_REVIEWABLE_CP")
    if args.mode == "timeline":
        result = review_timeline(replay)
    elif args.mode in {"material", "origin"}:
        result = material_projection(replay, args.mode, read(args.audit_evidence) if args.audit_evidence else ())
    else:
        cp = replay.archive.checkpoints[args.at].checkpoint_id
        license = materialized_license(replay, cp)
        result = {"license": license}
        labels = {action["action_id"]: action["label"] for action in load_dictionary()["actions"]}
        action_codes = set(read(args.information_codes)) if args.information_codes else set()
        plans = []
        for case, frames, artifacts, schedule in trace:
            if materialized_license(case, cp) != license:
                raise ValueError("REVIEW_OUTPUT_LICENSE_MISMATCH")
            frame = next(row for row in frames if row.release.checkpoint_ref.artifact_id == cp)
            if args.mode == "rsi" and args.repair:
                result["targets"] = [repair_target(args.repair, case, frame, artifacts,
                                                   {row["id"] for row in license["evidence"]}, labels)]
                break
            visible, evidence_by_object, commitments = _frame_context(case, frame, artifacts)
            plan = plan_target(frame.plan, action_codes, evidence_by_object, commitments, labels)
            plans.append(plan)
            if args.mode == "mechanism":
                parent, _ = schedule[cp]
                previous = next((row for row in frames if row.release.checkpoint_ref.artifact_id == parent), None)
                result["targets"] = mechanism_targets(case, frame, artifacts, visible, evidence_by_object, plan, previous)
        if args.mode == "plans":
            result["targets"] = plans
        if args.mode == "rsi" and not args.repair:
            left, right = plans
            if left["id"] == right["id"]:
                raise ValueError("REVIEW_PAIRED_OUTPUTS_MUST_BE_DISTINCT")
            result["targets"] = [_target("strategy-" + canonical_sha256([left, right])[:24], "strategy",
                "匿名策略对照", left=_plan_text(left), right=_plan_text(right),
                evidence=left["evidence"] + right["evidence"],
                relationship="独立比较两个计划对当前许可资料和管理问题的处理。")]
    write_once(private_destination(args.output), canonical_json(result))


if __name__ == "__main__":
    main()
