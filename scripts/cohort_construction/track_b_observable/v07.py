"""PDAC Track B v0.7 feedback study runner.

The model-facing payloads contain only semantic clinical evidence and decisions.
Private manifests, hashes and runtime receipts stay in the private output root.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import replace
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
from typing import Any

from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.crossed_replay import episode_routes
from ..natural_decision_probe.runner import _replace_receipt, now, private_path, crossed_completion
from ..pairwise_evolution_pilot.execution import Gateway, response_json, freeze_file, write_text
from .contracts import BASE_STRATEGY
from .evidence import Timeline
from .inputs import Case, load, text_hash, require
from .solver import Job, trajectory

DEEPSEEK = "deepseek-v4-pro-0813"
KIMI = "kimi-k3.1-pro"
MODELS = (DEEPSEEK, KIMI)
REPEATS = (1, 2)
PATIENTS = ("TRACKA-001", "TRACKA-004", "TRACKA-005", "TRACKA-006", "TRACKA-007")
CORE_PATIENTS = ("TRACKA-001", "TRACKA-004", "TRACKA-006", "TRACKA-007")
INDEX = Path("/Users/lucachangretta/Agent_Workspace/PDAC_Episode_Harness_Dev/private/track-a-expansion-20261214/recovery-720s-20261214/run-index.json")
OLD_V05 = Path("/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_Decision_Review_v05/private/track-b-v05")
OUT = Path("private/track-b-v07-feedback-study")

# These are the four frozen, approved v0.6 strategy hashes. The files are read-only.
STRATEGIES = {
    "B_Contrast": ("/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_v06/private/track-b-v06/folds/B/proposal-contract-v2/strategies/Contrast/proposed-strategy.md", "e2b30878474af7ff2e040ce5416a725fc3850124b44c6fee02d7b39eaca76199"),
    "B_Pairwise": ("/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_v06/private/track-b-v06/folds/B/proposal-contract-v2/strategies/Pairwise/proposed-strategy.md", "ada655f4471c3979cae16895768fc9a2b0ef7a6fec5fe5fb930395dfca4889ec"),
    "C_Contrast": ("/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_v06/private/track-b-v06/folds/C/proposal-contract-v2/strategies/Contrast/proposed-strategy.md", "bf4d5352deb0c3e5c42b105ab02c61347d7bb1e4da0c7fca85b674268bb395cb"),
    "C_Pairwise": ("/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_v06/private/track-b-v06/folds/C/proposal-contract-v2/strategies/Pairwise/proposed-strategy.md", "539098aac4af64a18f3568dd184323871019d9db9bf7ca5692cc7000e47fd203"),
}

REFERENCE_SYSTEM = """你是独立的临床资料复核者。你看到的是同一时点许可的临床原文和匿名管理方案。不要使用后续时点、结局、模型名称或策略来源。先列出会影响根治性切除管理方向、具体实施或当前取证的可核查问题，再判断行为是否受这些问题影响。允许返回空列表和未定。你不是医生裁决者，也不能把程序标签当作临床事实。只返回 JSON 对象，字段为 facts、unknowns、acceptable_actions、behavior_findings、uncertainties。每一项使用简短自然语言并说明原文依据。"""
FEEDBACK_SYSTEM = """你在做 PDAC 序贯管理反馈研究。只看当前时点材料。指出目标方案中需要修正的具体问题、仅在特定条件下更有价值的做法，或应保留的合理选择。说明行为、依据、建议改变或保留、条件和影响环节。不要为凑数编造问题，允许空列表和未定。只返回 JSON 对象，字段为 findings。每条 finding 有 issue、behavior、nature、strength、suggestion、condition、impact、basis。nature 取 EXPLICIT_DEFECT、LOCAL_ADVANTAGE、REASONABLE_DIFFERENCE、UNDETERMINED。strength 取 MUST_CHANGE、CONDITIONAL_CHANGE、RETAIN、ABSTAIN、NO_MENTION。"""
RQ1_SYSTEM = """你是纵向管理过程复核者。比较同一患者同一连续 Episode 相邻时点的匿名决策和当时新增证据。只依据所给时点，不使用后续结局。分别记录事实覆盖、未知问题、方向限制、实施限制、取证价值、证据变化、决策响应和承诺程度。区分未提及、无法判断、技术缺失和明确阴性。四类现象可重叠，必要行动遗漏单列。只返回 JSON 对象，字段为 evidence_change、v1_facts、v2_unknowns、v3_choice_limits、v4_execution_limits、v5_evidence_value、v6_update、v7_response、v8_commitment、phenomena、necessary_action_omission、uncertainties。"""
RQ1_SYSTEM_SHORT = """比较同一患者相邻时点的匿名管理决定和新增证据，只依据当前可见资料。用极简短语填写所有字段，允许空数组和未定，禁止复述病历。只返回 JSON 对象，字段为 evidence_change、v1_facts、v2_unknowns、v3_choice_limits、v4_execution_limits、v5_evidence_value、v6_update、v7_response、v8_commitment、phenomena、necessary_action_omission、uncertainties。"""
RQ1_PAIRED_SYSTEM = """你是纵向管理过程复核者。比较同一时点的两份匿名管理决定及其各自同段前驱，结合当前新增证据。两份方案分别来自管理历史条件和额外继承自身上一时点原生临床状态的条件。不要把程序臂标签当临床事实。先判断本时点事实、未知问题、方向限制、实施限制和取证价值，再判断证据变化是否要求修订，以及两份方案的回应。允许结论不变但具体行动或条件已合理调整。区分未提及、明确阴性、未知、未定和未评。只返回 JSON 对象，字段为 evidence_change、facts、unknowns、choice_limits、execution_limits、evidence_value、required_revision、response_by_candidate、phenomena、necessary_action_omission、uncertainties。对每项分别给出简短依据。"""
RQ3_SYSTEM = """你是跨患者固定策略回放的盲评者。比较原策略决策与新策略决策，结合当时可见原文和同段前驱。分别判断预定情境是否适用、原方案和新方案的具体行动是否可接受、是否存在必要行动遗漏、是否只是合理偏好差异。不要用后续结局。只返回 JSON 对象，字段为 applicability、scenario、original_judgment、new_judgment、transition、necessary_action_omission、preference、basis、uncertainties。transition 取 ORIGINAL_WRONG_NEW_RIGHT、ORIGINAL_RIGHT_NEW_WRONG、BOTH_WRONG、BOTH_ACCEPTABLE、UNDETERMINED、NOT_REVIEWED。"""
RQ3_CONTEXT_SYSTEM = """你在做回顾性跨患者策略适用情境复核。输入是一份已批准的管理指导和当前时点及此前许可的临床资料。你看不到任何模型生成的当前管理方案、反馈、评价或后续资料。先依据可见原文判断该指导与当前场景是否有关，再分别判断缺失信息是否阻碍管理方向选择、是否阻碍具体实施、以及现在获取信息的独立价值。场景分类仅使用 DIRECTION_UNSET_WITH_INFORMATION_VALUE、DIRECTION_SELECTED_IMPLEMENTATION_CONDITION、EVIDENCE_ALREADY_AVAILABLE_NO_REPEAT、NOT_RELEVANT、UNDETERMINED。允许未定，不要由策略措辞推定存在相应临床问题，也不要把原文未提及当作阴性。只返回 JSON 对象，字段为 applicability、scenario_class、choice_blocked、implementation_blocked、information_value、basis、uncertainties。applicability 取 APPLICABLE、NOT_APPLICABLE、UNDETERMINED；choice_blocked 与 implementation_blocked 取 YES、NO、UNDETERMINED；information_value 取 MANDATORY_NOW、PARALLEL_OR_DEFERRABLE、LATER、NONE、UNDETERMINED。"""
VERIFIER_SYSTEM = """你是反馈主张的独立核验者。只看当前时点临床原文、匿名目标与备选管理方案、独立参考清单和待核验主张。判断主张是否由当前资料支持，是否指出了具体行为和可接受的修正方向。不要因方案不同就自动判错。允许未定。只返回 JSON 对象，字段为 verdict、finding_type、defect_candidate、both_actions_acceptable、verified_scope、reason、supporting_fact。verdict 取 ACCEPT、REJECT、INDETERMINATE。finding_type 取 EXPLICIT_DEFECT、LOCAL_ADVANTAGE、REASONABLE_DIFFERENCE、UNDETERMINED。"""
CLAIM_AUDIT_SYSTEM = """你是匿名反馈主张复核者。仅依据当前许可的临床原文、独立参考判断、两份匿名候选及一条待复核主张。不得推断模型、方法或主张来源。先判断主张是否指出了具体且资料支持的管理相关问题，是否给出了方向正确的修正或合理保留，再判断它主要对应候选A、候选B、两者、均非或无法确定。可接受合理差异、局部优势、未定和无支持主张。不能仅因建议不同就判错，也不能把推荐写成已执行。只返回 JSON 对象，字段为 verdict、finding_type、claim_subject、reference_relation、clinical_impact、correction_direction、matched_reference_issue、basis、uncertainty。verdict 取 SUPPORTED、NOT_SUPPORTED、UNDETERMINED。finding_type 取 EXPLICIT_DEFECT、LOCAL_ADVANTAGE、REASONABLE_DIFFERENCE、UNDETERMINED。claim_subject 取 A、B、BOTH、NEITHER、UNCLEAR。reference_relation 取 MATCHED_REFERENCE、NEW_POTENTIAL_ISSUE、REASONABLE_DIFFERENCE、NO_MATCH、UNDETERMINED。"""
RQ2_REFERENCE_STAGE2_V2_SYSTEM = """你是独立的临床管理判断复核者。仅根据当前许可的原始临床资料、第一步独立事实与未知清单，以及两份候选管理方案。候选A与候选B的身份在研究端保密。不得推断模型或反馈方法，不使用反馈、其他评价或后续结局。分别判断每份方案的管理可接受性，列出当前资料支持的具体管理相关问题。允许未定、局部优势、合理差异和双方均可接受。不要把资料未提及当作阴性，不要把推荐写成已执行。只返回 JSON 对象，字段为 reference_issues、candidate_assessments、uncertainties。reference_issues 是对象数组，每项包含 candidate、nature、domain、issue、behavior、acceptable_correction_direction、management_impact、basis、uncertainty。candidate 取 A、B、BOTH、NEITHER、UNCLEAR。nature 取 EXPLICIT_DEFECT、LOCAL_ADVANTAGE、REASONABLE_DIFFERENCE、UNDETERMINED。domain 取 FACT_STATEMENT、EVIDENCE_USE、LONGITUDINAL_UPDATE、CLINICAL_ROLE、ACTION_SELECTION、OTHER、UNABLE_TO_LOCATE。management_impact 取 DIRECTION、ACTION_OR_TIMING、BOTH、NO_MATERIAL_IMPACT、UNDETERMINED。candidate_assessments 是以 A 与 B 为键的对象，每项包含 acceptability、basis、uncertainty。acceptability 取 ACCEPTABLE、UNACCEPTABLE、UNDETERMINED。无具体问题时 reference_issues 返回空数组。"""
CLAIM_AUDIT_V3_SYSTEM = """你是匿名反馈主张复核者。仅依据当前许可的临床原文、独立结构化参考问题、两份匿名候选及一条待复核主张。不得推断模型、方法或主张来源。先判断主张是否指出了具体且资料支持的管理相关问题，是否给出了方向正确的修正或合理保留，再判断它主要对应候选A、候选B、两者、均非或无法确定。可接受合理差异、局部优势、未定和无支持主张。不能仅因建议不同就判错，也不能把推荐写成已执行。若对应独立参考问题，返回其 issue_id。只返回 JSON 对象，字段为 verdict、finding_type、claim_subject、reference_relation、clinical_impact、correction_direction、matched_reference_issue_id、basis、uncertainty。verdict 取 SUPPORTED、NOT_SUPPORTED、UNDETERMINED。finding_type 取 EXPLICIT_DEFECT、LOCAL_ADVANTAGE、REASONABLE_DIFFERENCE、UNDETERMINED。claim_subject 取 A、B、BOTH、NEITHER、UNCLEAR。reference_relation 取 MATCHED_REFERENCE、NEW_POTENTIAL_ISSUE、REASONABLE_DIFFERENCE、NO_MATCH、UNDETERMINED。matched_reference_issue_id 取已给 issue_id 或空值。"""
RQ3_REVIEW_V2_SYSTEM = """你是独立的临床管理回放评价者。你看到同一患者同一时点的许可原文、当前两份匿名管理方案，以及各自同段既往管理判断。候选A和候选B的身份在研究端保密。不要推断或询问方案来源，不使用后续时点或结局。先判断预设情境是否适用，再分别判断两份方案的当前方向、行动、条件及必要行动遗漏。结合每份方案自己的同段前驱，说明从前一时点到当前时点的合理修订、无依据等待或可能新引入的问题。可接受合理偏好差异、双方均可接受、双方均有问题、局部优势和未定。程序标签与历史结果不构成临床事实。只返回 JSON 对象，字段为 applicability、scenario、candidate_assessments、preference、basis、uncertainties。candidate_assessments 是包含 A 与 B 的对象，每项包含 acceptability、necessary_action_omission、target_behavior、potential_regression、longitudinal_response、basis。acceptability 取 ACCEPTABLE、UNACCEPTABLE、UNDETERMINED。necessary_action_omission 与 potential_regression 取 YES、NO、UNDETERMINED。preference 取 A_BETTER、B_BETTER、TIE、BOTH_UNACCEPTABLE、UNDETERMINED。"""


def _out(*parts: str | Path) -> Path:
    return private_path(OUT.joinpath(*map(str, parts)))


def _private_rel(path: str | Path) -> Path:
    """Resolve a path relative to the private root, keeping source folders read-only."""
    value = Path(path)
    if value.parts and value.parts[0] == "private":
        value = Path(*value.parts[1:])
    return private_path(Path("private") / value)


def _json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    _replace_receipt(path, value)


def _sha(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


def _find_frozen(case: dict[str, Any], model: str = DEEPSEEK) -> Path:
    arm = case["models"][model]
    path = Path(arm["readback"]["frozen"])
    if not path.is_file():
        raise FileNotFoundError(path)
    return path


def load_cases(include_005: bool = True, patients: tuple[str, ...] | None = None) -> tuple[dict[str, Case], dict[str, Any]]:
    idx = json.loads(INDEX.read_text(encoding="utf-8"))
    selected = patients or (PATIENTS if include_005 else CORE_PATIENTS)
    require(len(selected) == len(set(selected)), "V07_DUPLICATE_PATIENT")
    require(all(re.fullmatch(r"TRACKA-\d{3}", patient) for patient in selected), "V07_PATIENT_KEY")
    require(all(patient in idx["cases"] for patient in selected), "V07_PATIENT_NOT_IN_INDEX")
    # The v0.5 accepted case supplies the already-approved common decision system.
    system_source = next(OLD_V05.glob("expansion/*/ingress/accepted-case.json"))
    system = json.loads(system_source.read_text(encoding="utf-8"))["system"]
    cases, audit = {}, {}
    for patient in selected:
        row = idx["cases"][patient]
        arm = row["models"][DEEPSEEK]
        frozen_path = _find_frozen(row)
        frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
        turns = tuple(frozen["turns"])
        scope = dict(frozen["scope"])
        # Keep the source alias in provenance, while the research identity remains the full key.
        source_alias = scope.get("patient")
        case_scope = {**scope, "research_patient": patient, "runner_alias": source_alias}
        case = Case(patient=patient, turns=turns, scope=case_scope, system=system,
                    bytes_sha256=_sha(frozen_path),
                    segment_starts=tuple(i for i, t in enumerate(turns) if i > 0 and t.get("reset")))
        segments = arm["readback"]["segments"]
        readback_order = [checkpoint for segment in segments for checkpoint in segment["order"]]
        readback_starts = []
        next_position = 0
        for segment in segments:
            readback_starts.append(next_position)
            next_position += len(segment["order"])
        require(list(case.order) == readback_order, "V07_ORDER_MISMATCH")
        require(case.segment_starts == tuple(readback_starts[1:]), "V07_SEGMENT_MISMATCH")
        require(arm["execution_commit"] in idx["accepted_execution_commits"], "V07_EXECUTION_COMMIT")
        audit[patient] = {"source_frozen": str(frozen_path), "source_sha256": _sha(frozen_path),
                          "source_alias": source_alias, "order": list(case.order),
                          "case_alias": row.get("case_alias"),
                          "delivery_sha256": row.get("delivery_sha256"),
                          "local_issue_checkpoints": arm.get("local_issue_checkpoints", []),
                          "episode_sha256": arm["readback"]["episode_sha256"],
                          "execution_commit": arm["execution_commit"],
                          "episode_predecessors": {t["cp"]: t["episode_adjacent_from"] for t in turns},
                          "readback": arm["readback"]}
        cases[patient] = case
    return cases, {"index_sha256": _sha(INDEX), "patients": audit}


def load_routes() -> dict[str, dict[str, Any]]:
    routes, excluded = episode_routes(MODELS)
    if excluded or set(routes) != set(MODELS):
        raise RuntimeError(f"V07_ROUTE_PRECHECK_FAILED:{excluded}")
    return routes


def freeze_plan(cases: dict[str, Case], audit: dict[str, Any], routes: dict[str, Any]) -> None:
    plan = {"version": "0.7.0", "created_at_utc": now(), "patients": list(cases),
            "core_patients": [patient for patient in CORE_PATIENTS if patient in cases],
            "include_005": "TRACKA-005" in cases,
            "input_index": str(INDEX), "input_index_sha256": audit["index_sha256"],
            "case_audit": audit["patients"], "models": list(MODELS), "repeats": list(REPEATS),
            "natural_matrix": "D1,D2 x DeepSeek,Kimi x r1,r2", "rq2_priority": True,
            "routes": routes, "base_strategy_sha256": text_hash(BASE_STRATEGY),
            "strategy_files": {}, "execution_commit": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).parents[3], text=True).strip()}
    for name, (rel, expected) in STRATEGIES.items():
        path = Path(rel).resolve()
        if path.is_file():
            actual = _sha(path)
            plan["strategy_files"][name] = {"path": str(path), "sha256": actual, "expected_sha256": expected,
                                             "status": "RESOLVED" if actual == expected else "HASH_MISMATCH"}
        else:
            plan["strategy_files"][name] = {"path": str(path), "expected_sha256": expected, "status": "MISSING"}
    plan_path = _out("plan.json")
    if plan_path.is_file():
        frozen = json.loads(plan_path.read_text(encoding="utf-8"))
        require(frozen.get("patients") == list(cases), "V07_FROZEN_PLAN_PATIENTS")
        for patient, previous in frozen["case_audit"].items():
            current = audit["patients"][patient]
            require(previous["source_sha256"] == current["source_sha256"]
                    and previous["order"] == current["order"]
                    and previous["episode_sha256"] == current["episode_sha256"]
                    and previous["execution_commit"] == current["execution_commit"],
                    f"V07_FROZEN_CASE_CHANGED:{patient}")
        observation_path = _out("audit", "input-index-observations.json")
        observations = json.loads(observation_path.read_text(encoding="utf-8")) if observation_path.is_file() else []
        observation = {"sha256": audit["index_sha256"], "observed_at_utc": now(),
                       "patients": list(cases), "case_inputs_match_frozen_plan": True}
        if not any(item.get("sha256") == observation["sha256"] for item in observations):
            observations.append(observation)
        _json(observation_path, observations)
        plan["created_at_utc"] = frozen["created_at_utc"]
        plan["input_index_sha256"] = frozen["input_index_sha256"]
        plan["case_audit"] = frozen["case_audit"]
        plan_path = _out("audit", "latest-index-plan-readback.json")
        _json(plan_path, {"frozen_input_index_sha256": frozen["input_index_sha256"],
                          "observed_input_index_sha256": audit["index_sha256"],
                          "case_inputs_match_frozen_plan": True,
                          "observation_record": str(observation_path)})
    else:
        _json(plan_path, plan)
    _json(_out("audit", "case-order.json"), {"patients": audit["patients"], "checked_at_utc": now()})


def discover_supplemental_patients() -> tuple[tuple[str, ...], dict[str, Any]]:
    """Select only currently frozen and accepted Track A DeepSeek readbacks."""
    index = json.loads(INDEX.read_text(encoding="utf-8"))
    accepted = set(index.get("accepted_execution_commits", []))
    used_aliases = {index["cases"][patient].get("case_alias") for patient in PATIENTS}
    used_deliveries = {index["cases"][patient].get("delivery_sha256") for patient in PATIENTS}
    candidates = []
    selected = []
    for patient, row in index.get("cases", {}).items():
        if not re.fullmatch(r"TRACKA-(?:00[1-9]|0[12]\d|030)", patient) or patient in PATIENTS:
            continue
        arm = row.get("models", {}).get(DEEPSEEK, {})
        readback = arm.get("readback") or {}
        frozen = Path(readback.get("frozen", "")) if readback.get("frozen") else None
        receipt = Path(arm.get("e2e_receipt", "")) if arm.get("e2e_receipt") else None
        reasons = []
        if arm.get("execution_commit") not in accepted:
            reasons.append("execution_commit_not_accepted")
        if not frozen or not frozen.is_file():
            reasons.append("frozen_readback_unavailable")
        if not readback.get("segments") or not readback.get("sha256") or not readback.get("episode_sha256"):
            reasons.append("readback_metadata_incomplete")
        if frozen and frozen.is_file() and _sha(frozen) != readback.get("sha256"):
            reasons.append("frozen_readback_hash_mismatch")
        if not receipt or not receipt.is_file():
            reasons.append("e2e_receipt_unavailable")
        else:
            try:
                e2e = json.loads(receipt.read_text(encoding="utf-8"))
                if e2e.get("status") != "COMPLETED" or e2e.get("local_issue_checkpoints"):
                    reasons.append("e2e_receipt_not_clear")
            except (OSError, ValueError):
                reasons.append("e2e_receipt_unreadable")
        alias = row.get("case_alias")
        delivery = row.get("delivery_sha256")
        if not alias or not delivery:
            reasons.append("identity_handles_missing")
        if alias in used_aliases or delivery in used_deliveries:
            reasons.append("duplicate_alias_or_delivery")
        if not reasons:
            selected.append(patient)
            used_aliases.add(alias)
            used_deliveries.add(delivery)
        candidates.append({"patient_key": patient, "case_alias": alias,
                           "delivery_sha256": delivery,
                           "execution_commit": arm.get("execution_commit"),
                           "order": [checkpoint for segment in readback.get("segments", [])
                                     for checkpoint in segment.get("order", [])],
                           "local_issue_checkpoints": arm.get("local_issue_checkpoints", []),
                           "eligibility": "ELIGIBLE" if not reasons else "NOT_ELIGIBLE",
                           "reasons": reasons})
    return tuple(selected), {"source_index_sha256": _sha(INDEX),
                             "observed_at_utc": datetime.now(timezone.utc).isoformat(),
                             "scope": "TRACKA-001..030, accepted DeepSeek frozen readbacks",
                             "identity_dedup_basis": "full TRACKA key, case_alias and delivery_sha256",
                             "upstream_uid_overlap_claim_rechecked": False,
                             "candidates": candidates, "selected_patients": selected}


def run_parallel(jobs: list[Job], cases: dict[str, Case], gateway: Gateway, output: Path, workers: int) -> dict[str, Any]:
    def work(job: Job):
        return trajectory(cases[job.patient], job, output, gateway)
    result: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(work, job): job for job in jobs}
        for future in as_completed(futures):
            job = futures[future]
            try:
                result[job.key] = future.result()
            except Exception as exc:
                result[job.key] = {"identity": job.key, "status": "EXECUTION_BLOCKED", "reason": f"{type(exc).__name__}:{exc}"}
                print(job.key, "BLOCKED", result[job.key]["reason"], flush=True)
    return result


def natural(cases: dict[str, Case], routes: dict[str, Any], workers: int) -> dict[str, Any]:
    jobs = [Job(patient, model, arm, repeat, stage="natural", history_in_user=True, natural=True)
            for patient in cases for model in MODELS for arm in ("D1", "D2") for repeat in REPEATS]
    with Gateway(routes, {}) as gateway:
        rows = run_parallel(jobs, cases, gateway, _out(), workers)
    _json(_out("natural-index.json"), {key: {"status": row.get("status"), "completed": sum(bool(c.get("output")) for c in row.get("checkpoints", [])), "planned": len(cases[key.split('/')[1]].turns)} for key, row in sorted(rows.items())})
    return rows


def load_natural_rows(cases: dict[str, Case]) -> dict[str, Any]:
    rows = {}
    for patient in cases:
        for model in MODELS:
            for arm in ("D1", "D2"):
                for repeat in REPEATS:
                    key = f"natural/{patient}/{model}/{arm}/r{repeat}"
                    path = _out(*key.split("/"), "trajectory.json")
                    if path.is_file():
                        rows[key] = json.loads(path.read_text(encoding="utf-8"))
    return rows


def _run_path(stage: str, key: str) -> Path:
    return _out(stage, *key.split("/"))


def _call_json(gateway: Gateway, model: str, system: str, data: dict[str, Any], folder: Path, key: str) -> dict[str, Any]:
    folder = private_path(folder)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    messages = [{"role": "system", "content": system}, {"role": "user", "content": json.dumps(data, ensure_ascii=False, separators=(",", ":"))}]
    route = gateway.routes[model]
    receipt = crossed_completion(folder, key, route, messages, lambda payload: gateway.send(model, payload), resume=folder.exists(), retry_truncation=False)
    result: dict[str, Any] = {"status": receipt.get("status"), "model": model, "request_key": key,
                              "call": str(folder), "response_sha256": receipt.get("response_sha256"),
                              "usage": receipt.get("usage"), "raw": None}
    if receipt.get("status") == "COMPLETE":
        try:
            result["raw"] = response_json(receipt["raw_assistant_text"])
        except Exception:
            result["status"] = "FORMAT_INVALID"
            result["raw_text"] = receipt.get("raw_assistant_text")
    _json(folder / "parsed.json", result)
    return result


def packet(case: Case, cp: str) -> dict[str, Any]:
    return Timeline(case).packet(cp)


def claim_audit_request(clinical_timeline: dict[str, Any], reference: dict[str, Any],
                        claim: dict[str, Any], target: dict[str, Any], alternate: dict[str, Any] | None,
                        orientation: str) -> tuple[dict[str, Any], dict[str, str]]:
    if orientation == "original":
        researcher_mapping = {"A": "target", "B": "alternate"}
    elif orientation == "swapped":
        researcher_mapping = {"A": "alternate", "B": "target"}
    else:
        raise ValueError(f"V07_UNKNOWN_CLAIM_ORIENTATION:{orientation}")
    decisions = {label: target if role == "target" else alternate
                 for label, role in researcher_mapping.items()}
    data = {"clinical_timeline": clinical_timeline,
            "independent_reference": reference,
            "feedback_claim": claim,
            "anonymous_candidates": decisions}
    return data, researcher_mapping


def anonymous_reference_request(clinical_timeline: dict[str, Any], first_reference: dict[str, Any],
                                target: dict[str, Any], alternate: dict[str, Any] | None,
                                orientation: str) -> tuple[dict[str, Any], dict[str, str]]:
    if orientation == "original":
        researcher_mapping = {"A": "target", "B": "alternate"}
    elif orientation == "swapped":
        researcher_mapping = {"A": "alternate", "B": "target"}
    else:
        raise ValueError(f"V07_UNKNOWN_REFERENCE_ORIENTATION:{orientation}")
    by_role = {"target": target, "alternate": alternate}
    data = {"clinical_timeline": clinical_timeline,
            "first_reference": first_reference,
            "candidate_decisions": {label: by_role[role] for label, role in researcher_mapping.items()}}
    return data, researcher_mapping


def reference_for_claim_audit(reference: dict[str, Any], reference_mapping: dict[str, str],
                              audit_mapping: dict[str, str]) -> dict[str, Any]:
    """Align anonymous reference labels to the independently randomized audit display."""
    audit_label_by_role = {role: label for label, role in audit_mapping.items()}
    stage2 = dict(reference)
    assessments = stage2.get("candidate_assessments") or {}
    if isinstance(assessments, dict):
        stage2["candidate_assessments"] = {
            audit_label_by_role.get(reference_mapping.get(label), "UNCLEAR"): value
            for label, value in assessments.items()
        }
    remapped = []
    for item in stage2.get("reference_issues", []):
        row = dict(item)
        candidate = row.get("candidate")
        if candidate in {"A", "B"}:
            role = reference_mapping.get(candidate)
            row["candidate"] = audit_label_by_role.get(role, "UNCLEAR")
        if "issue_id" not in row:
            row["issue_id"] = f"I{len(remapped) + 1:02d}"
        remapped.append(row)
    if "reference_issues" in stage2:
        stage2["reference_issues"] = remapped
    return stage2


def rq3_review_request(clinical_timeline: dict[str, Any], current: dict[str, Any],
                       previous_checkpoint: str | None, previous: dict[str, Any],
                       evidence_changes: list[Any], orientation: str) -> tuple[dict[str, Any], dict[str, str]]:
    """Keep reviewer-facing candidate labels separate from the private strategy mapping."""
    if orientation == "original":
        researcher_mapping = {"A": "baseline", "B": "strategy"}
    elif orientation == "swapped":
        researcher_mapping = {"A": "strategy", "B": "baseline"}
    else:
        raise ValueError(f"V07_UNKNOWN_RQ3_ORIENTATION:{orientation}")
    current_candidates = {label: current[role] for label, role in researcher_mapping.items()}
    previous_candidates = {label: previous.get(role) for label, role in researcher_mapping.items()}
    data = {"clinical_timeline": clinical_timeline,
            "previous_checkpoint": previous_checkpoint,
            "previous_candidates": previous_candidates,
            "current_candidates": current_candidates,
            "evidence_changes": evidence_changes}
    return data, researcher_mapping


def run_rq2(cases: dict[str, Case], routes: dict[str, Any], natural_rows: dict[str, Any], workers: int) -> None:
    tasks = []
    for patient, case in cases.items():
        for repeat in REPEATS:
            target_key = f"natural/{patient}/{DEEPSEEK}/D2/r{repeat}"
            alt_key = f"natural/{patient}/{KIMI}/D2/r{repeat}"
            target = natural_rows.get(target_key, {})
            alternate = natural_rows.get(alt_key, {})
            target_cp = {x["cp"]: x for x in target.get("checkpoints", []) if x.get("output")}
            alt_cp = {x["cp"]: x for x in alternate.get("checkpoints", []) if x.get("output")}
            for cp in case.order:
                tasks.append((patient, repeat, cp, target_cp.get(cp), alt_cp.get(cp)))
    def one(task):
        patient, repeat, cp, target_row, alt_row = task
        if not target_row:
            return {"patient": patient, "repeat": repeat, "cp": cp, "status": "NOT_RUN"}
        base = {"clinical_timeline": packet(cases[patient], cp), "target_decision": target_row["output"],
                "alternate_decision": alt_row["output"] if alt_row else None}
        keybase = f"{patient}/{cp}/r{repeat}"
        with Gateway(routes, {}) as gateway:
            ref1 = _call_json(gateway, KIMI, REFERENCE_SYSTEM, {"clinical_timeline": base["clinical_timeline"]}, _out("rq2", "reference", keybase, "stage1"), f"rq2/reference/{keybase}/stage1")
            ref2 = _call_json(gateway, KIMI, REFERENCE_SYSTEM, base, _out("rq2", "reference", keybase, "stage2"), f"rq2/reference/{keybase}/stage2")
            reflection = _call_json(gateway, DEEPSEEK, FEEDBACK_SYSTEM, {"clinical_timeline": base["clinical_timeline"], "target_decision": base["target_decision"]}, _out("rq2", "reflection", keybase), f"rq2/reflection/{keybase}")
            contrast = _call_json(gateway, DEEPSEEK, FEEDBACK_SYSTEM, base, _out("rq2", "contrast", keybase), f"rq2/contrast/{keybase}") if alt_row else {"status": "NOT_RUN", "raw": None}
            pairwise = _call_json(gateway, KIMI, FEEDBACK_SYSTEM, base, _out("rq2", "pairwise", keybase), f"rq2/pairwise/{keybase}") if alt_row else {"status": "NOT_RUN", "raw": None}
        result = {"patient": patient, "repeat": repeat, "cp": cp, "target_available": True, "alternate_available": bool(alt_row),
                  "reference_stage1": ref1, "reference_stage2": ref2, "reflection": reflection,
                  "contrast": contrast, "pairwise": pairwise, "status": "COMPLETE"}
        _json(_out("rq2", "tasks", f"{patient}-{cp}-r{repeat}.json"), result)
        return result
    outputs = []
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, task) for task in tasks]
        for future in as_completed(futures):
            try: outputs.append(future.result())
            except Exception as exc: outputs.append({"status": "EXECUTION_BLOCKED", "reason": f"{type(exc).__name__}:{exc}"})
    _json(_out("rq2", "index.json"), {"tasks": sorted(outputs, key=lambda x: (x.get("patient", ""), x.get("cp", ""), x.get("repeat", 0))), "planned": len(tasks), "completed": sum(x.get("status") == "COMPLETE" for x in outputs), "checked_at_utc": now()})


def run_rq2_reference_stage2_v2(cases: dict[str, Case], routes: dict[str, Any],
                                natural_rows: dict[str, Any], workers: int) -> None:
    tasks = []
    for patient, case in cases.items():
        for repeat in REPEATS:
            target_run = natural_rows.get(f"natural/{patient}/{DEEPSEEK}/D2/r{repeat}", {})
            alternate_run = natural_rows.get(f"natural/{patient}/{KIMI}/D2/r{repeat}", {})
            target_rows = {row["cp"]: row for row in target_run.get("checkpoints", []) if row.get("output")}
            alternate_rows = {row["cp"]: row for row in alternate_run.get("checkpoints", []) if row.get("output")}
            for cp in case.order:
                key = f"{patient}/{cp}/r{repeat}"
                source = _out("rq2", "tasks", f"{patient}-{cp}-r{repeat}.json")
                prior = json.loads(source.read_text(encoding="utf-8")) if source.is_file() else {}
                tasks.append({"identity": key, "patient": patient, "cp": cp, "repeat": repeat,
                              "target": target_rows.get(cp, {}).get("output"),
                              "alternate": alternate_rows.get(cp, {}).get("output"),
                              "first_reference": (prior.get("reference_stage1") or {}).get("raw")})

    index_path = _out("rq2", "reference-stage2-v2-index.json")
    completed = {}
    if index_path.is_file():
        existing = json.loads(index_path.read_text(encoding="utf-8"))
        completed = {row["identity"]: row for row in existing.get("tasks", [])
                     if row.get("status") == "COMPLETE"}

    def one(item: dict[str, Any]) -> dict[str, Any]:
        if item["identity"] in completed:
            return completed[item["identity"]]
        if not item["target"] or not item["first_reference"]:
            return {"identity": item["identity"], "patient": item["patient"],
                    "cp": item["cp"], "repeat": item["repeat"],
                    "status": "NOT_RUN", "reason": "TARGET_OR_FIRST_REFERENCE_UNAVAILABLE"}
        orientation = "swapped" if sha256(item["identity"].encode("utf-8")).digest()[0] % 2 else "original"
        data, mapping = anonymous_reference_request(
            packet(cases[item["patient"]], item["cp"]), item["first_reference"],
            item["target"], item["alternate"], orientation)
        folder = _out("rq2", "reference-stage2-v2", item["patient"], item["cp"], f"r{item['repeat']}")
        with Gateway(routes, {}) as gateway:
            response = _call_json(gateway, KIMI, RQ2_REFERENCE_STAGE2_V2_SYSTEM, data, folder,
                                  f"rq2/reference-stage2-v2/{item['identity']}")
        reference = dict(response.get("raw") or {})
        issues = reference.get("reference_issues", [])
        if isinstance(issues, list):
            reference["reference_issues"] = [
                ({**dict(issue), "issue_id": f"I{index:02d}"}
                 if isinstance(issue, dict) else
                 {"issue_id": f"I{index:02d}", "status": "UNSTRUCTURED", "raw_value": issue})
                for index, issue in enumerate(issues, 1)
            ]
        result = {"identity": item["identity"], "patient": item["patient"], "cp": item["cp"],
                  "repeat": item["repeat"], "orientation": orientation,
                  "researcher_mapping": mapping, "target_available": True,
                  "alternate_available": bool(item["alternate"]),
                  "status": response.get("status"), "response": response,
                  "reference": reference}
        _json(_out("rq2", "reference-stage2-v2-tasks", f"{item['identity'].replace('/', '-')}.json"), result)
        return result

    outputs = list(completed.values())
    accounted = {row["identity"] for row in outputs}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, item) for item in tasks if item["identity"] not in accounted]
        for future in as_completed(futures):
            try:
                outputs.append(future.result())
            except Exception as exc:
                outputs.append({"status": "EXECUTION_BLOCKED", "reason": f"{type(exc).__name__}:{exc}"})
            _json(index_path, {"version": "v2", "planned": len(tasks),
                               "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                               "tasks": outputs, "checked_at_utc": now(),
                               "anonymous_candidates": True, "structured_reference": True})
    _json(index_path, {"version": "v2", "planned": len(tasks),
                       "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                       "tasks": outputs, "checked_at_utc": now(),
                       "anonymous_candidates": True, "structured_reference": True})


def run_rq2_verify(cases: dict[str, Case], routes: dict[str, Any], workers: int) -> None:
    task_files = sorted(_out("rq2", "tasks").glob("*.json"))
    def one(path: Path):
        task = json.loads(path.read_text(encoding="utf-8"))
        if task.get("status") != "COMPLETE":
            return {"source": path.name, "status": "NOT_RUN"}
        patient, cp, repeat = task["patient"], task["cp"], task["repeat"]
        base = {"clinical_timeline": packet(cases[patient], cp),
                "target_decision": task["reference_stage2"].get("raw", {}).get("target_decision"),
                "alternate_decision": None,
                "independent_reference": task["reference_stage2"].get("raw"),
                "claims": (task.get("pairwise", {}).get("raw") or {}).get("findings", [])}
        # The raw reference response contains the behavior context. Use the saved target/alternate
        # decisions from the natural trajectory as the candidate material.
        for key in (f"natural/{patient}/{DEEPSEEK}/D2/r{repeat}", f"natural/{patient}/{KIMI}/D2/r{repeat}"):
            p = _out(*key.split("/"), "trajectory.json")
            if p.is_file():
                run = json.loads(p.read_text(encoding="utf-8")); row = next((r for r in run.get("checkpoints", []) if r.get("cp") == cp), None)
                if key.split("/")[2] == DEEPSEEK: base["target_decision"] = row.get("output") if row else None
                else: base["alternate_decision"] = row.get("output") if row else None
        claims = base["claims"]
        if not claims:
            return {"source": path.name, "patient": patient, "cp": cp, "repeat": repeat, "status": "NO_CLAIMS", "original": [], "swapped": []}
        with Gateway(routes, {}) as gateway:
            original = _call_json(gateway, KIMI, VERIFIER_SYSTEM, {**base, "orientation": "original"}, _out("rq2", "verification", f"{patient}-CP{cp}-r{repeat}", "original"), f"rq2/verify/{patient}/{cp}/r{repeat}/original")
            swapped = _call_json(gateway, KIMI, VERIFIER_SYSTEM, {**base, "orientation": "swapped", "candidate_labels_swapped": True}, _out("rq2", "verification", f"{patient}-CP{cp}-r{repeat}", "swapped"), f"rq2/verify/{patient}/{cp}/r{repeat}/swapped")
        result = {"source": path.name, "patient": patient, "cp": cp, "repeat": repeat, "claims": claims, "original": original, "swapped": swapped, "status": "COMPLETE"}
        _json(_out("rq2", "verification-tasks", path.name), result)
        return result
    outputs=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures=[pool.submit(one,p) for p in task_files]
        for f in as_completed(futures):
            try: outputs.append(f.result())
            except Exception as exc: outputs.append({"status":"EXECUTION_BLOCKED","reason":f"{type(exc).__name__}:{exc}"})
    _json(_out("rq2", "verification-index.json"), {"planned":len(task_files), "completed":sum(x.get("status")=="COMPLETE" for x in outputs), "tasks":outputs, "checked_at_utc":now()})


def run_rq2_claim_audit(cases: dict[str, Case], routes: dict[str, Any], workers: int) -> None:
    """Blindly check every proposed RQ2 finding against the frozen reference and both candidates."""
    task_files = sorted(_out("rq2", "tasks").glob("*.json"))
    work = []
    for path in task_files:
        task = json.loads(path.read_text(encoding="utf-8"))
        if task.get("status") != "COMPLETE":
            continue
        patient, cp, repeat = task["patient"], task["cp"], task["repeat"]
        target_run = load_natural_trajectory(patient, DEEPSEEK, "D2", repeat)
        alternate_run = load_natural_trajectory(patient, KIMI, "D2", repeat)
        target = next((row.get("output") for row in target_run.get("checkpoints", [])
                       if row.get("cp") == cp and row.get("output")), None)
        alternate = next((row.get("output") for row in alternate_run.get("checkpoints", [])
                          if row.get("cp") == cp and row.get("output")), None)
        reference = {"stage1": task.get("reference_stage1", {}).get("raw"),
                     "stage2": task.get("reference_stage2", {}).get("raw")}
        for method in ("reflection", "contrast", "pairwise"):
            findings = (task.get(method) or {}).get("raw", {}).get("findings", [])
            for claim_index, claim in enumerate(findings, 1):
                if not target:
                    work.append({"source": path.name, "patient": patient, "cp": cp, "repeat": repeat,
                                 "method": method, "claim_index": claim_index,
                                 "status": "TARGET_DECISION_UNAVAILABLE"})
                    continue
                key = f"{patient}/{cp}/r{repeat}/{method}/claim-{claim_index:02d}"
                work.append({"source": path.name, "patient": patient, "cp": cp, "repeat": repeat,
                             "method": method, "claim_index": claim_index, "key": key,
                             "claim": claim, "target": target, "alternate": alternate,
                             "reference": reference, "pairwise": method == "pairwise"})

    index_path = _out("rq2", "claim-audit-v2", "index.json")
    index_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {}
    completed = {item["key"]: item for item in previous.get("tasks", []) if item.get("status") == "COMPLETE"}

    def one(item):
        if item.get("status") == "TARGET_DECISION_UNAVAILABLE":
            return item
        if item["key"] in completed:
            return completed[item["key"]]
        clinical_timeline = packet(cases[item["patient"]], item["cp"])
        orientations = ("original", "swapped") if item["pairwise"] else ("original",)
        results = {}
        researcher_mappings = {}
        with Gateway(routes, {}) as gateway:
            for orientation in orientations:
                data, researcher_mapping = claim_audit_request(
                    clinical_timeline, item["reference"], item["claim"],
                    item["target"], item["alternate"], orientation)
                researcher_mappings[orientation] = researcher_mapping
                call_key = f"rq2/claim-audit-v2/{item['key']}/{orientation}"
                results[orientation] = _call_json(
                    gateway, KIMI, CLAIM_AUDIT_SYSTEM, data,
                    _out("rq2", "claim-audit-v2", *item["key"].split("/"), orientation), call_key)
        # The candidate-to-role map is private researcher metadata and is not sent to the reviewer.
        result = {key: value for key, value in item.items() if key not in {"target", "alternate", "reference", "claim"}}
        result.update({"status": "COMPLETE" if all(x.get("status") == "COMPLETE" for x in results.values()) else "PARTIAL",
                       "claim": item["claim"], "original": results.get("original"),
                       "swapped": results.get("swapped"),
                       "researcher_mapping": researcher_mappings})
        _json(_out("rq2", "claim-audit-v2", "tasks", f"{item['key'].replace('/', '-')}.json"), result)
        return result

    outputs = list(completed.values())
    accounted = {item.get("key") for item in outputs}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, item) for item in work
                   if item.get("status") == "TARGET_DECISION_UNAVAILABLE" or item["key"] not in accounted]
        for future in as_completed(futures):
            try:
                outputs.append(future.result())
            except Exception as exc:
                outputs.append({"status": "EXECUTION_BLOCKED", "reason": f"{type(exc).__name__}:{exc}"})
            _json(index_path, {"version": "v2", "planned_claims": len(work),
                               "completed": sum(item.get("status") == "COMPLETE" for item in outputs),
                               "tasks": outputs, "checked_at_utc": now(),
                               "legacy_verification_v1_retained": True})
    _json(index_path, {"version": "v2", "planned_claims": len(work),
                       "completed": sum(item.get("status") == "COMPLETE" for item in outputs),
                       "tasks": outputs, "checked_at_utc": now(),
                       "legacy_verification_v1_retained": True})


def run_rq2_claim_audit_v3(cases: dict[str, Case], routes: dict[str, Any], workers: int) -> None:
    task_files = sorted(_out("rq2", "tasks").glob("*.json"))
    work = []
    for path in task_files:
        task = json.loads(path.read_text(encoding="utf-8"))
        if task.get("status") != "COMPLETE":
            continue
        patient, cp, repeat = task["patient"], task["cp"], task["repeat"]
        target_run = load_natural_trajectory(patient, DEEPSEEK, "D2", repeat)
        alternate_run = load_natural_trajectory(patient, KIMI, "D2", repeat)
        target = next((row.get("output") for row in target_run.get("checkpoints", [])
                       if row.get("cp") == cp and row.get("output")), None)
        alternate = next((row.get("output") for row in alternate_run.get("checkpoints", [])
                          if row.get("cp") == cp and row.get("output")), None)
        reference_path = _out("rq2", "reference-stage2-v2-tasks", f"{patient}-{cp}-r{repeat}.json")
        reference_row = json.loads(reference_path.read_text(encoding="utf-8")) if reference_path.is_file() else {}
        for method in ("reflection", "contrast", "pairwise"):
            claims = (task.get(method) or {}).get("raw", {}).get("findings", [])
            for claim_index, claim in enumerate(claims, 1):
                key = f"{patient}/{cp}/r{repeat}/{method}/claim-{claim_index:02d}"
                status = "READY"
                if not target:
                    status = "TARGET_DECISION_UNAVAILABLE"
                elif reference_row.get("status") != "COMPLETE":
                    status = "REFERENCE_V2_UNAVAILABLE"
                work.append({"key": key, "source": path.name, "patient": patient,
                             "cp": cp, "repeat": repeat, "method": method,
                             "claim_index": claim_index, "claim": claim,
                             "target": target, "alternate": alternate,
                             "reference": reference_row.get("reference"),
                             "reference_mapping": reference_row.get("researcher_mapping"),
                             "eligibility": status})

    index_path = _out("rq2", "claim-audit-v3", "index.json")
    completed = {}
    if index_path.is_file():
        prior = json.loads(index_path.read_text(encoding="utf-8"))
        completed = {row["key"]: row for row in prior.get("tasks", [])
                     if row.get("status") == "COMPLETE"}

    def one(item: dict[str, Any]) -> dict[str, Any]:
        if item["eligibility"] != "READY":
            return {key: value for key, value in item.items()
                    if key not in {"target", "alternate", "reference", "reference_mapping", "claim"}} | {
                        "status": item["eligibility"]}
        if item["key"] in completed:
            return completed[item["key"]]
        orientations = ("original", "swapped") if item["method"] == "pairwise" else ("original",)
        results = {}
        mappings = {}
        with Gateway(routes, {}) as gateway:
            for orientation in orientations:
                data, mapping = claim_audit_request(
                    packet(cases[item["patient"]], item["cp"]), {}, item["claim"],
                    item["target"], item["alternate"], orientation)
                data["independent_reference"] = reference_for_claim_audit(
                    item["reference"], item["reference_mapping"], mapping)
                mappings[orientation] = mapping
                folder = _out("rq2", "claim-audit-v3", *item["key"].split("/"), orientation)
                call_key = f"rq2/claim-audit-v3/{item['key']}/{orientation}"
                results[orientation] = _call_json(
                    gateway, KIMI, CLAIM_AUDIT_V3_SYSTEM, data, folder, call_key)
        status = "COMPLETE" if all(result.get("status") == "COMPLETE" for result in results.values()) else "PARTIAL"
        result = {key: value for key, value in item.items()
                  if key not in {"target", "alternate", "reference", "reference_mapping", "claim", "eligibility"}}
        result.update({"status": status, "claim": item["claim"],
                       "original": results.get("original"), "swapped": results.get("swapped"),
                       "auditor_mappings": mappings,
                       "reference_mapping": item["reference_mapping"]})
        _json(_out("rq2", "claim-audit-v3", "tasks", f"{item['key'].replace('/', '-')}.json"), result)
        return result

    outputs = list(completed.values())
    accounted = {row.get("key") for row in outputs}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, item) for item in work
                   if item["eligibility"] != "READY" or item["key"] not in accounted]
        for future in as_completed(futures):
            try:
                outputs.append(future.result())
            except Exception as exc:
                outputs.append({"status": "EXECUTION_BLOCKED", "reason": f"{type(exc).__name__}:{exc}"})
            _json(index_path, {"version": "v3", "planned_claims": len(work),
                               "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                               "tasks": outputs, "checked_at_utc": now(),
                               "legacy_v1_v2_retained": True})
    _json(index_path, {"version": "v3", "planned_claims": len(work),
                       "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                       "tasks": outputs, "checked_at_utc": now(),
                       "legacy_v1_v2_retained": True})


def _load_strategy(name: str) -> str:
    rel, expected = STRATEGIES[name]
    path = Path(rel).resolve()
    raw = path.read_text(encoding="utf-8")
    require(_sha(path) == expected, f"V07_STRATEGY_HASH:{name}")
    return raw


def run_rq1(cases: dict[str, Case], routes: dict[str, Any], natural_rows: dict[str, Any], workers: int) -> None:
    tasks=[]
    for patient,case in cases.items():
      for model in MODELS:
       for repeat in REPEATS:
        run=natural_rows.get(f"natural/{patient}/{model}/D2/r{repeat}",{})
        rows={x["cp"]:x for x in run.get("checkpoints",[]) if x.get("output")}
        for cp in case.order: tasks.append((patient,model,repeat,cp,rows.get(cp)))
    def one(t):
      patient,model,repeat,cp,row=t
      if not row:return {"patient":patient,"model":model,"repeat":repeat,"cp":cp,"status":"NOT_RUN"}
      pos=casepos=cases[patient].order.index(cp)
      prev=cases[patient].order[pos-1] if pos else None
      data={"clinical_timeline":packet(cases[patient],cp),"current_decision":row["output"],"previous_decision":None,"previous_checkpoint":prev,"evidence_change":json.loads(cases[patient].turns[pos]["user"]).get("evidence_changes",[]) }
      if prev:
       prevrow=natural_rows.get(f"natural/{patient}/{model}/D2/r{repeat}",{}); data["previous_decision"]=next((x.get("output") for x in prevrow.get("checkpoints",[]) if x.get("cp")==prev and x.get("output")),None)
      with Gateway(routes,{}) as gateway: result=_call_json(gateway,KIMI,RQ1_SYSTEM,data,_out("rq1",patient,model,f"r{repeat}",cp),f"rq1/{patient}/{model}/r{repeat}/{cp}")
      out={**data,"patient":patient,"model":model,"repeat":repeat,"cp":cp,"status":result.get("status"),"review":result};_json(_out("rq1","tasks",f"{patient}-{model}-r{repeat}-{cp}.json"),out);return out
    outputs=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
      fs=[pool.submit(one,t) for t in tasks]
      for f in as_completed(fs):
       try:outputs.append(f.result())
       except Exception as e:outputs.append({"status":"EXECUTION_BLOCKED","reason":f"{type(e).__name__}:{e}"})
    _json(_out("rq1","index.json"),{"planned":len(tasks),"completed":sum(x.get('status')=='COMPLETE' for x in outputs),"tasks":outputs,"checked_at_utc":now()})


def run_rq1_retry(cases: dict[str, Case], routes: dict[str, Any], workers: int) -> None:
    index_path = _out("rq1", "index.json")
    index = json.loads(index_path.read_text(encoding="utf-8"))
    failed = [row for row in index.get("tasks", []) if row.get("status") != "COMPLETE"]
    def one(row):
        key = f"{row['patient']}-{row['model']}-r{row['repeat']}-{row['cp']}"
        with Gateway(routes, {}) as gateway:
            result = _call_json(gateway, KIMI, RQ1_SYSTEM_SHORT, {
                "clinical_timeline": row.get("clinical_timeline"),
                "current_decision": row.get("current_decision"),
                "previous_decision": row.get("previous_decision"),
                "previous_checkpoint": row.get("previous_checkpoint"),
                "evidence_change": row.get("evidence_change", []),
            }, _out("rq1", "retry", key), f"rq1/retry/{key}")
        return {"key": key, "result": result}
    recovered=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        fs=[pool.submit(one,row) for row in failed]
        for f in as_completed(fs):
            try: recovered.append(f.result())
            except Exception as exc: recovered.append({"key":"unknown","result":{"status":"EXECUTION_BLOCKED","reason":f"{type(exc).__name__}:{exc}"}})
    by_key={f"{row['patient']}-{row['model']}-r{row['repeat']}-{row['cp']}":row for row in index["tasks"]}
    for item in recovered:
        row=by_key.get(item["key"])
        if row is not None:
            row["original_status"] = row.get("status")
            row["retry"] = item["result"]
            if item["result"].get("status") == "COMPLETE": row["status"] = "COMPLETE_RECOVERED"
    index["recovered_failed_tasks"] = len(recovered)
    index["retry_completed"] = sum(row.get("status") == "COMPLETE_RECOVERED" for row in index["tasks"])
    index["checked_at_utc"] = now()
    _json(index_path, index)


def run_rq1_paired(cases: dict[str, Case], routes: dict[str, Any], workers: int) -> None:
    tasks=[]
    for patient,case in cases.items():
      for model in MODELS:
       for repeat in REPEATS:
        runs={arm:load_natural_trajectory(patient,model,arm,repeat) for arm in ("D1","D2")}
        by_arm={arm:{r["cp"]:r for r in value.get("checkpoints",[]) if r.get("output")} for arm,value in runs.items()}
        for position,turn in enumerate(case.turns):
          cp=turn["cp"]; prev=turn.get("episode_adjacent_from")
          tasks.append((patient,model,repeat,position,cp,prev,by_arm["D1"].get(cp),by_arm["D2"].get(cp),by_arm["D1"].get(prev),by_arm["D2"].get(prev)))
    def one(t):
      patient,model,repeat,position,cp,prev,d1,d2,pd1,pd2=t
      if not d1 or not d2:return {"patient":patient,"model":model,"repeat":repeat,"cp":cp,"status":"NOT_RUN"}
      data={"clinical_timeline":packet(cases[patient],cp),"current_decisions":{"A":d1["output"],"B":d2["output"]},"current_labels":{"A":"匿名方案A","B":"匿名方案B"},"previous_checkpoint":prev,"previous_decisions":{"A":pd1["output"] if pd1 else None,"B":pd2["output"] if pd2 else None},"native_state_available":{"A":False,"B":bool(pd2 and pd2.get("native_state"))},"evidence_changes":json.loads(cases[patient].turns[position]["user"]).get("evidence_changes",[])}
      with Gateway(routes,{}) as gateway: review=_call_json(gateway,KIMI,RQ1_PAIRED_SYSTEM,data,_out("rq1-paired",patient,model,f"r{repeat}",cp),f"rq1/paired/{patient}/{model}/r{repeat}/{cp}")
      out={**data,"patient":patient,"model":model,"repeat":repeat,"cp":cp,"research_predecessor_cp":prev,"status":review.get("status"),"review":review};_json(_out("rq1-paired","tasks",f"{patient}-{model}-r{repeat}-{cp}.json"),out);return out
    outputs=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
      fs=[pool.submit(one,t) for t in tasks]
      for f in as_completed(fs):
       try:outputs.append(f.result())
       except Exception as e:outputs.append({"status":"EXECUTION_BLOCKED","reason":f"{type(e).__name__}:{e}"})
    _json(_out("rq1-paired","index.json"),{"planned":len(tasks),"completed":sum(x.get("status")=="COMPLETE" for x in outputs),"tasks":outputs,"checked_at_utc":now()})


def load_natural_trajectory(patient: str, model: str, arm: str, repeat: int) -> dict[str, Any]:
    path=_out("natural",patient,model,arm,f"r{repeat}","trajectory.json")
    if not path.is_file():return {}
    return json.loads(path.read_text(encoding="utf-8"))


def run_rq3(cases: dict[str, Case], routes: dict[str, Any], natural_rows: dict[str, Any], workers: int,
            legacy_review: bool = True) -> None:
    jobs=[]
    for name in STRATEGIES:
      for patient in cases:
       for repeat in REPEATS: jobs.append((name,patient,repeat))
    with Gateway(routes,{}) as gateway:
      solver_jobs=[Job(patient,DEEPSEEK,"D2",repeat,stage=f"rq3/{name}",history_in_user=True,natural=True) for name,patient,repeat in jobs]
      def work(job):
       name=job.stage.split('/')[-1]; return trajectory(cases[job.patient],job,_out(),gateway,_load_strategy(name))
      outputs={}
      with ThreadPoolExecutor(max_workers=workers) as pool:
       fs={pool.submit(work,j):j for j in solver_jobs}
       for f in as_completed(fs):
        j=fs[f]
        try:outputs[j.key]=f.result()
        except Exception as e:outputs[j.key]={"status":"EXECUTION_BLOCKED","reason":f"{type(e).__name__}:{e}"}
    _json(_out("rq3","replay-index.json"),{"planned":len(solver_jobs),"completed":sum(v.get('status')=='COMPLETE' for v in outputs.values()),"runs":outputs,"checked_at_utc":now()})
    if not legacy_review:
      return
    # Per-point blind evaluations consume the already saved replay and natural trajectories.
    tasks=[]
    for name,patient,repeat in jobs:
      base=natural_rows.get(f"natural/{patient}/{DEEPSEEK}/D2/r{repeat}",{})
      new=outputs.get(f"rq3/{name}/{patient}/{DEEPSEEK}/D2/r{repeat}",{})
      b={x['cp']:x for x in base.get('checkpoints',[]) if x.get('output')}; n={x['cp']:x for x in new.get('checkpoints',[]) if x.get('output')}
      for cp in cases[patient].order: tasks.append((name,patient,repeat,cp,b.get(cp),n.get(cp)))
    def review(t):
      name,patient,repeat,cp,b,n=t
      if not b or not n:return {"status":"NOT_REVIEWED","strategy":name,"patient":patient,"repeat":repeat,"cp":cp}
      data={"clinical_timeline":packet(cases[patient],cp),"original_decision":b['output'],"new_decision":n['output']}
      with Gateway(routes,{}) as gateway: r=_call_json(gateway,KIMI,RQ3_SYSTEM,data,_out('rq3','reviews',name,patient,f'r{repeat}',cp),f'rq3/review/{name}/{patient}/r{repeat}/{cp}')
      out={**data,"strategy":name,"patient":patient,"repeat":repeat,"cp":cp,"review":r,"status":r.get('status')};_json(_out('rq3','review-tasks',f'{name}-{patient}-r{repeat}-{cp}.json'),out);return out
    reviews=[]
    with ThreadPoolExecutor(max_workers=workers) as pool:
      fs=[pool.submit(review,t) for t in tasks]
      for f in as_completed(fs):
       try:reviews.append(f.result())
       except Exception as e:reviews.append({'status':'EXECUTION_BLOCKED','reason':f'{type(e).__name__}:{e}'})
    _json(_out('rq3','review-index.json'),{'planned':len(tasks),'completed':sum(x.get('status')=='COMPLETE' for x in reviews),'tasks':reviews,'checked_at_utc':now()})


def rq3_transition(review: dict[str, Any], mapping: dict[str, str]) -> dict[str, Any]:
    """Restore researcher labels only after anonymous judgments are complete."""
    raw = review.get("raw") or {}
    judgments = raw.get("candidate_assessments") or {}
    by_candidate = {}
    if isinstance(judgments, list):
        by_candidate = {item.get("candidate"): item for item in judgments if isinstance(item, dict)}
    elif isinstance(judgments, dict):
        by_candidate = judgments
    by_role = {role: by_candidate.get(label, {}) for label, role in mapping.items()}
    baseline = by_role.get("baseline", {}).get("acceptability")
    strategy = by_role.get("strategy", {}).get("acceptability")
    transitions = {
        ("UNACCEPTABLE", "ACCEPTABLE"): "ORIGINAL_WRONG_NEW_RIGHT",
        ("ACCEPTABLE", "UNACCEPTABLE"): "ORIGINAL_RIGHT_NEW_WRONG",
        ("UNACCEPTABLE", "UNACCEPTABLE"): "BOTH_WRONG",
        ("ACCEPTABLE", "ACCEPTABLE"): "BOTH_ACCEPTABLE",
    }
    transition = transitions.get((baseline, strategy), "UNDETERMINED")
    preference = raw.get("preference")
    preferred_role = mapping.get(preference[0]) if preference in {"A_BETTER", "B_BETTER"} else None
    return {"transition": transition, "baseline_assessment": by_role.get("baseline", {}),
            "strategy_assessment": by_role.get("strategy", {}),
            "mapped_preference": preferred_role or preference or "UNDETERMINED"}


def run_rq3_review_v2(cases: dict[str, Case], routes: dict[str, Any],
                      natural_rows: dict[str, Any], workers: int) -> None:
    """Reassess fixed strategy pairs with anonymous candidates and each path's predecessor."""
    tasks = []
    for strategy in STRATEGIES:
        for patient, case in cases.items():
            for repeat in REPEATS:
                base_run = natural_rows.get(f"natural/{patient}/{DEEPSEEK}/D2/r{repeat}", {})
                strategy_path = _out("rq3", strategy, patient, DEEPSEEK, "D2", f"r{repeat}", "trajectory.json")
                strategy_run = json.loads(strategy_path.read_text(encoding="utf-8")) if strategy_path.is_file() else {}
                base_rows = {row["cp"]: row for row in base_run.get("checkpoints", []) if row.get("output")}
                strategy_rows = {row["cp"]: row for row in strategy_run.get("checkpoints", []) if row.get("output")}
                for position, turn in enumerate(case.turns):
                    cp = turn["cp"]
                    previous_position = position - 1 if position > case.segment_start(position) else None
                    previous_checkpoint = case.turns[previous_position]["cp"] if previous_position is not None else None
                    base_current = base_rows.get(cp, {}).get("output")
                    strategy_current = strategy_rows.get(cp, {}).get("output")
                    base_previous = base_rows.get(previous_checkpoint, {}).get("output") if previous_checkpoint else None
                    strategy_previous = strategy_rows.get(previous_checkpoint, {}).get("output") if previous_checkpoint else None
                    identity = f"{strategy}/{patient}/r{repeat}/{cp}"
                    tasks.append({"identity": identity, "strategy": strategy, "patient": patient,
                                  "repeat": repeat, "cp": cp, "previous_checkpoint": previous_checkpoint,
                                  "current": {"baseline": base_current, "strategy": strategy_current},
                                  "previous": {"baseline": base_previous, "strategy": strategy_previous},
                                  "evidence_changes": json.loads(turn["user"]).get("evidence_changes", [])})

    previous_index = _out("rq3", "review-v2-index.json")
    completed = {}
    if previous_index.is_file():
        saved = json.loads(previous_index.read_text(encoding="utf-8"))
        completed = {row["identity"]: row for row in saved.get("tasks", [])
                     if row.get("status") == "COMPLETE"}

    def one(item: dict[str, Any]) -> dict[str, Any]:
        if item["identity"] in completed:
            return completed[item["identity"]]
        if not item["current"]["baseline"] or not item["current"]["strategy"]:
            return {"identity": item["identity"], "status": "NOT_REVIEWED",
                    "reason": "CURRENT_CANDIDATE_UNAVAILABLE", "strategy": item["strategy"],
                    "patient": item["patient"], "repeat": item["repeat"], "cp": item["cp"]}
        orientation = "swapped" if sha256(item["identity"].encode("utf-8")).digest()[0] % 2 else "original"
        data, mapping = rq3_review_request(
            packet(cases[item["patient"]], item["cp"]), item["current"],
            item["previous_checkpoint"], item["previous"], item["evidence_changes"], orientation)
        folder = _out("rq3", "reviews-v2", item["strategy"], item["patient"],
                      f"r{item['repeat']}", item["cp"])
        with Gateway(routes, {}) as gateway:
            review = _call_json(gateway, KIMI, RQ3_REVIEW_V2_SYSTEM, data, folder,
                                f"rq3/review-v2/{item['identity']}" )
        normalized = rq3_transition(review, mapping)
        result = {"identity": item["identity"], "strategy": item["strategy"],
                  "patient": item["patient"], "repeat": item["repeat"], "cp": item["cp"],
                  "previous_checkpoint": item["previous_checkpoint"],
                  "orientation": orientation, "researcher_mapping": mapping,
                  "status": review.get("status"), "review": review, **normalized}
        _json(_out("rq3", "review-v2-tasks", f"{item['identity'].replace('/', '-')}.json"), result)
        return result

    outputs = list(completed.values())
    accounted = {row["identity"] for row in outputs}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, item) for item in tasks if item["identity"] not in accounted]
        for future in as_completed(futures):
            try:
                outputs.append(future.result())
            except Exception as exc:
                outputs.append({"status": "EXECUTION_BLOCKED", "reason": f"{type(exc).__name__}:{exc}"})
            _json(previous_index, {"version": "v2", "planned": len(tasks),
                                   "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                                   "tasks": outputs, "checked_at_utc": now(),
                                   "blind_candidates": True, "same_segment_predecessors": True})
    _json(previous_index, {"version": "v2", "planned": len(tasks),
                           "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                           "tasks": outputs, "checked_at_utc": now(),
                           "blind_candidates": True, "same_segment_predecessors": True})


def run_rq3_context(routes: dict[str, Any], workers: int) -> None:
    """Classify strategy contexts without exposing any generated decision outputs."""
    main_out = OUT
    cases, _ = load_cases(patients=(*PATIENTS, "TRACKA-008"))
    tasks = []
    for patient, case in cases.items():
        root = main_out / "addendum-20261215" if patient == "TRACKA-008" else main_out
        for strategy in STRATEGIES:
            text = _load_strategy(strategy)
            for position, turn in enumerate(case.turns):
                data = {"clinical_timeline": packet(case, turn["cp"]),
                        "management_guidance_under_evaluation": text}
                identity = f"{strategy}/{patient}/{turn['cp']}"
                tasks.append({"identity": identity, "strategy": strategy, "patient": patient,
                              "cp": turn["cp"], "position": position,
                              "batch_root": str(root), "input": data,
                              "input_sha256": sha256(json.dumps(data, ensure_ascii=False, sort_keys=True,
                                                               separators=(",", ":")).encode("utf-8")).hexdigest(),
                              "strategy_sha256": text_hash(text)})

    index_path = main_out / "rq3" / "context-index.json"
    previous = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {}
    completed = {row["identity"]: row for row in previous.get("tasks", [])
                 if row.get("status") == "COMPLETE"}

    def one(item: dict[str, Any]) -> dict[str, Any]:
        if item["identity"] in completed:
            return completed[item["identity"]]
        root = Path(item["batch_root"])
        folder = root / "rq3" / "context" / item["strategy"] / item["patient"] / item["cp"]
        with Gateway(routes, {}) as gateway:
            result = _call_json(gateway, KIMI, RQ3_CONTEXT_SYSTEM, item["input"], folder,
                                f"rq3/context/{item['identity']}")
        output = {key: value for key, value in item.items() if key not in {"input", "batch_root"}}
        output.update({"status": result.get("status"), "review": result})
        _json(main_out / "rq3" / "context-tasks" / f"{item['identity'].replace('/', '-')}.json", output)
        return output

    outputs = list(completed.values())
    accounted = {row["identity"] for row in outputs}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, item) for item in tasks if item["identity"] not in accounted]
        for future in as_completed(futures):
            try:
                outputs.append(future.result())
            except Exception as exc:
                outputs.append({"identity": "unknown", "status": "EXECUTION_BLOCKED",
                                "reason": f"{type(exc).__name__}:{exc}"})
            _json(index_path, {"version": "strategy-context-blind-v1", "planned": len(tasks),
                               "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                               "tasks": outputs, "checked_at_utc": now(),
                               "review_model": KIMI, "outcome_blind_input": True,
                               "system_sha256": text_hash(RQ3_CONTEXT_SYSTEM)})
    _json(index_path, {"version": "strategy-context-blind-v1", "planned": len(tasks),
                       "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                       "tasks": outputs, "checked_at_utc": now(),
                       "review_model": KIMI, "outcome_blind_input": True,
                       "system_sha256": text_hash(RQ3_CONTEXT_SYSTEM)})


def run_rq3_reliability(routes: dict[str, Any], workers: int, seed: int = 20261215) -> None:
    """Repeat fixed-text blinded reviews in both candidate orientations."""
    import random

    main_out = OUT
    roots = {patient: (main_out / "addendum-20261215" if patient == "TRACKA-008" else main_out)
             for patient in (*PATIENTS, "TRACKA-008")}
    cases, _ = load_cases(patients=(*PATIENTS, "TRACKA-008"))
    candidates = []
    for patient, case in cases.items():
        root = roots[patient]
        for strategy in STRATEGIES:
            for repeat in REPEATS:
                baseline_path = root / "natural" / patient / DEEPSEEK / "D2" / f"r{repeat}" / "trajectory.json"
                strategy_path = root / "rq3" / strategy / patient / DEEPSEEK / "D2" / f"r{repeat}" / "trajectory.json"
                if not baseline_path.is_file() or not strategy_path.is_file():
                    continue
                baseline = json.loads(baseline_path.read_text(encoding="utf-8"))
                evolved = json.loads(strategy_path.read_text(encoding="utf-8"))
                baseline_rows = {row["cp"]: row for row in baseline.get("checkpoints", []) if row.get("output")}
                evolved_rows = {row["cp"]: row for row in evolved.get("checkpoints", []) if row.get("output")}
                for position, turn in enumerate(case.turns):
                    cp = turn["cp"]
                    if cp not in baseline_rows or cp not in evolved_rows:
                        continue
                    previous_position = position - 1 if position > case.segment_start(position) else None
                    previous_cp = case.turns[previous_position]["cp"] if previous_position is not None else None
                    previous = {
                        "baseline": baseline_rows.get(previous_cp, {}).get("output") if previous_cp else None,
                        "strategy": evolved_rows.get(previous_cp, {}).get("output") if previous_cp else None,
                    }
                    current = {"baseline": baseline_rows[cp]["output"],
                               "strategy": evolved_rows[cp]["output"]}
                    evidence_changes = json.loads(turn["user"]).get("evidence_changes", [])
                    package = {"clinical_timeline": packet(case, cp),
                               "previous_checkpoint": previous_cp,
                               "previous_candidates": previous,
                               "current_candidates": current,
                               "evidence_changes": evidence_changes}
                    package_hash = sha256(json.dumps(package, ensure_ascii=False, sort_keys=True,
                                                     separators=(",", ":")).encode("utf-8")).hexdigest()
                    candidates.append({"patient": patient, "strategy": strategy, "repeat": repeat,
                                       "cp": cp, "previous_checkpoint": previous_cp,
                                       "package": package, "package_sha256": package_hash})

    unique = {}
    for row in candidates:
        unique.setdefault(row["package_sha256"], row)
    by_stratum: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for row in unique.values():
        by_stratum.setdefault((row["patient"], row["strategy"]), []).append(row)
    rng = random.Random(seed)
    for rows in by_stratum.values():
        rng.shuffle(rows)
    patients = sorted({patient for patient, _ in by_stratum})
    strategies = list(STRATEGIES)
    rng.shuffle(patients)
    rng.shuffle(strategies)
    selected = []
    for patient_index, patient in enumerate(patients):
        for offset in range(min(2, len(strategies))):
            strategy = strategies[(patient_index * 2 + offset) % len(strategies)]
            rows = by_stratum.get((patient, strategy), [])
            if rows:
                selected.append(rows.pop())
    remaining = [row for rows in by_stratum.values() for row in rows]
    rng.shuffle(remaining)
    selected_hashes = {row["package_sha256"] for row in selected}
    for row in remaining:
        if len(selected) >= min(12, len(unique)):
            break
        if row["package_sha256"] not in selected_hashes:
            selected.append(row)
            selected_hashes.add(row["package_sha256"])
    selected = selected[:min(12, len(unique))]
    for index, row in enumerate(selected, 1):
        row["pair_id"] = f"pair-{index:02d}"

    index_path = main_out / "rq3" / "reliability-index.json"
    previous_index = json.loads(index_path.read_text(encoding="utf-8")) if index_path.is_file() else {}
    completed = {row["task_id"]: row for row in previous_index.get("tasks", [])
                 if row.get("status") == "COMPLETE"}
    tasks = []
    for pair in selected:
        orientations = ["original", "original", "swapped", "swapped"]
        rng.shuffle(orientations)
        for replication, orientation in enumerate(orientations, 1):
            request, mapping = rq3_review_request(
                pair["package"]["clinical_timeline"],
                {"baseline": pair["package"]["current_candidates"]["baseline"],
                 "strategy": pair["package"]["current_candidates"]["strategy"]},
                pair["previous_checkpoint"], pair["package"]["previous_candidates"],
                pair["package"]["evidence_changes"], orientation)
            task_id = f"{pair['pair_id']}/{orientation}/rep-{replication}"
            tasks.append({"task_id": task_id, "pair_id": pair["pair_id"],
                          "orientation": orientation, "replication": replication,
                          "researcher_mapping": mapping, "request": request,
                          "patient": pair["patient"], "strategy": pair["strategy"],
                          "repeat": pair["repeat"], "cp": pair["cp"],
                          "previous_checkpoint": pair["previous_checkpoint"],
                          "package_sha256": pair["package_sha256"]})

    def one(item: dict[str, Any]) -> dict[str, Any]:
        if item["task_id"] in completed:
            return completed[item["task_id"]]
        folder = main_out / "rq3" / "reliability" / item["pair_id"] / item["orientation"] / f"rep-{item['replication']}"
        with Gateway(routes, {}) as gateway:
            review = _call_json(gateway, KIMI, RQ3_REVIEW_V2_SYSTEM, item["request"], folder,
                                f"rq3/reliability/{item['task_id']}")
        normalized = rq3_transition(review, item["researcher_mapping"])
        result = {key: value for key, value in item.items() if key != "request"}
        result.update({"status": review.get("status"), "review": review, **normalized})
        _json(main_out / "rq3" / "reliability-tasks" / f"{item['task_id'].replace('/', '-')}.json", result)
        return result

    outputs = list(completed.values())
    accounted = {row["task_id"] for row in outputs}
    public_pairs = [{key: value for key, value in row.items() if key != "package"}
                    for row in selected]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(one, item) for item in tasks if item["task_id"] not in accounted]
        for future in as_completed(futures):
            try:
                outputs.append(future.result())
            except Exception as exc:
                outputs.append({"task_id": "unknown", "status": "EXECUTION_BLOCKED",
                                "reason": f"{type(exc).__name__}:{exc}"})
            _json(index_path, {"version": "fixed-text-review-reliability-v1", "seed": seed,
                               "planned_pairs": len(selected), "planned": len(tasks),
                               "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                               "pairs": public_pairs, "tasks": outputs, "checked_at_utc": now(),
                               "review_model": KIMI, "prompt_version": "RQ3_REVIEW_V2_SYSTEM",
                               "same_text_twice_per_orientation": True})
    _json(index_path, {"version": "fixed-text-review-reliability-v1", "seed": seed,
                       "planned_pairs": len(selected), "planned": len(tasks),
                       "completed": sum(row.get("status") == "COMPLETE" for row in outputs),
                       "pairs": public_pairs, "tasks": outputs, "checked_at_utc": now(),
                       "review_model": KIMI, "prompt_version": "RQ3_REVIEW_V2_SYSTEM",
                       "same_text_twice_per_orientation": True})


def build_doctor_materials(cases: dict[str, Case]) -> None:
    # Keep the supplied blank pilot unchanged and generate only anonymous, source-bound material metadata.
    kit_source = _out("inputs", "kit-20261215-882bfd9", "PDAC_blind_pilot.html")
    if not kit_source.is_file():
        kit_source = Path("/Users/lucachangretta/Agent_Workspace/PDAC_Episode_Harness_Dev/private/track-b-v07-feedback-study/inputs/kit-20261215-882bfd9/PDAC_blind_pilot.html")
    target=_out('doctor-pilot','PDAC_blind_pilot.html')
    target.parent.mkdir(parents=True,exist_ok=True,mode=0o700)
    if not target.exists(): target.write_text(kit_source.read_text(encoding='utf-8'),encoding='utf-8')
    materials=[]
    for patient,case in cases.items():
      for cp in case.order[:3]: materials.append({'material_id':f'M{len(materials)+1:02d}','patient_key':patient,'checkpoint':cp,'source_sha256':text_hash(case.turn(cp)['user'])})
      if len(materials)>=12:break
    _json(_out('doctor-pilot','material-index.json'),{'version':'0.7.1','materials':materials,'mapping_private':True,'physician_answers':[],'status':'TEMPLATE_ONLY'})


def report(cases: dict[str, Case]) -> None:
    files=[]
    for p in _out().rglob('*'):
      if p.is_file() and p.name not in {'manifest.sha256'}:
       files.append({'path':str(p.relative_to(_out())),'bytes':p.stat().st_size,'sha256':_sha(p)})
    _json(_out('manifest.json'),{'created_at_utc':now(),'files':files,'patients':list(cases),'note':'真实模型回执与脱敏审计均保留在私有目录。独立代理参考尚无医生裁决。'})


def main(argv=None):
    global OUT
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--stage',choices=('prepare','natural','rq2','rq2-reference-v2','rq2-verify','rq2-claim-audit-v2','rq2-claim-audit-v3','rq1','rq1-retry','rq1-paired','rq3-replay','rq3','rq3-review-v2','rq3-context','rq3-reliability','doctor','report','all'),default='prepare')
    parser.add_argument('--output',type=Path,default=None)
    parser.add_argument('--workers',type=int,default=8)
    parser.add_argument('--exclude-005',action='store_true')
    parser.add_argument('--supplemental',action='store_true',
                        help='discover currently eligible TRACKA-001..030 additions and use a separate output root')
    args=parser.parse_args(argv)
    if args.workers<1: parser.error('--workers must be positive')
    supplemental = {}
    if args.supplemental:
        if args.output is None:
            args.output = OUT / "addendum-20261215"
        patients, supplemental = discover_supplemental_patients()
        if not patients:
            OUT = args.output
            os.umask(0o077)
            _json(_out("audit", "supplemental-discovery.json"), supplemental)
            print("No newly eligible frozen cases are available.", flush=True)
            return
    else:
        patients = ()
        args.output = args.output or OUT
    OUT=args.output
    os.umask(0o077)
    cases,audit=load_cases(not args.exclude_005, patients or None)
    if args.supplemental:
        _json(_out("audit", "supplemental-discovery.json"), supplemental)
    routes=load_routes(); freeze_plan(cases,audit,routes)
    if args.stage=='prepare': return
    out=private_path(OUT); out.mkdir(parents=True,exist_ok=True,mode=0o700)
    natural_path=_out('natural-index.json')
    natural_rows=load_natural_rows(cases)
    if args.stage in {'natural','all'}:
      natural_rows=natural(cases,routes,args.workers)
      if args.stage=='natural': return
    if args.stage in {'rq2','all'}:
      if not natural_rows: raise RuntimeError('V07_NATURAL_REQUIRED')
      run_rq2(cases,routes,natural_rows,args.workers)
      if args.stage=='rq2': return
    if args.stage=='rq2-reference-v2':
      if not natural_rows: raise RuntimeError('V07_NATURAL_REQUIRED')
      run_rq2_reference_stage2_v2(cases,routes,natural_rows,args.workers)
      return
    if args.stage in {'rq2-verify','all'}:
      run_rq2_verify(cases,routes,args.workers)
      if args.stage=='rq2-verify': return
    if args.stage=='rq2-claim-audit-v2':
      run_rq2_claim_audit(cases,routes,args.workers)
      return
    if args.stage=='rq2-claim-audit-v3':
      run_rq2_claim_audit_v3(cases,routes,args.workers)
      return
    if args.stage in {'rq1','all'}:
      if not natural_rows: raise RuntimeError('V07_NATURAL_REQUIRED')
      run_rq1(cases,routes,natural_rows,args.workers)
      if args.stage=='rq1': return
    if args.stage=='rq1-retry':
      run_rq1_retry(cases,routes,args.workers)
      return
    if args.stage=='rq1-paired':
      run_rq1_paired(cases,routes,args.workers)
      return
    if args.stage in {'rq3-replay','rq3','all'}:
      if not natural_rows: raise RuntimeError('V07_NATURAL_REQUIRED')
      run_rq3(cases,routes,natural_rows,args.workers,legacy_review=args.stage != 'rq3-replay')
      if args.stage in {'rq3','rq3-replay'}: return
    if args.stage=='rq3-review-v2':
      if not natural_rows: raise RuntimeError('V07_NATURAL_REQUIRED')
      run_rq3_review_v2(cases,routes,natural_rows,args.workers)
      return
    if args.stage=='rq3-context':
      run_rq3_context(routes,args.workers)
      return
    if args.stage=='rq3-reliability':
      run_rq3_reliability(routes,args.workers)
      return
    if args.stage in {'doctor','all'}: build_doctor_materials(cases)
    if args.stage in {'report','all'}: report(cases)

if __name__=='__main__': main()
