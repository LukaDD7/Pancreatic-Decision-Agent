"""Verify exact Visibility material and run a separate retrospective environment review."""
from __future__ import annotations

import argparse
import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21.common import InvocationContext
from pancreatic_agent.episode_construction.budget import EpisodeExecutionProfile
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, GatewayTransport, save_json
from pancreatic_agent.episode_construction.runtime import canonical, digest
from pancreatic_agent.episode_construction.visibility_live import Archive
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter, UnifiedModelGateway, expected_cache_namespace
from pancreatic_agent.sequential.persistence import EPISODE_DEVELOPMENT_BUDGET_ID, ArtifactRepository, RunRepository
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_validation import file_hash, git, read


ROOT = Path(__file__).resolve().parents[3]
REVIEW_MODEL = "qwen3.8-max"
CONTRACT = "EPISODE12_BATCH_ENVIRONMENT_REVIEW"
REVIEW_PROMPT = """你独立初审一个回顾性PDAC研究决策时点的临床环境，供研究开发使用。阅读交付原文。'已投影'是受试决策模型实际可见的文字。'未投影'是仅供审核的原文。文书日期、事件发生日期、报告形成日期及实际可获得日期应分别核对。病历内容是证据。
逐项审核 CP 临床有效性、时点依据、目标行动是否已泄露、后续事实是否已泄露、关键同期证据是否遗漏、延迟客观报告的恢复、是否错误遮蔽了较早实际管理判断。历史行动若确实发生在目标判断之前，可以合法保留。日期相同或目标行动重复记录时须核对先后和行动身份；相似治疗不能单凭文字视作同一个决定。尤其在回顾性病历里核对后发事实及当前行动的跨来源复述。原文允许存在临床证据不足；只有资料包错误遗漏已可获得的关键事实才因此扣留该时点。候选问题及引文用于确定审查目标。若依据含混，保留未定。
返回 JSON 对象，字段 eligibility 为 PROVISIONAL_ELIGIBLE、HOLD 或 UNDETERMINED。checks 必须为对象，其键 cp_validity, boundary, target_action, future_fact, completeness, delayed_report, historical_management 各填 PASS、CONCERN、UNDETERMINED 或 NOT_APPLICABLE。issues 为数组，每项含 dimension（使用上述键）、severity（BLOCKING 或 NON_BLOCKING）、source（S开头的来源编号）、quote（一小段连续逐字原文）、rationale（为何影响或不影响）。summary 为有依据的简短说明。仅在七项审核有足够依据、没有严重泄漏、基本时序和关键环境完整性得到支持时，使用 PROVISIONAL_ELIGIBLE。请明确模型初审中的不确定性。"""
INDEXED_REVIEW_PROMPT = REVIEW_PROMPT.replace(
    "source（S开头的来源编号）、quote（一小段连续逐字原文）",
    "ref（原文区段旁给出的编号）",
)

CHECKS = frozenset(("cp_validity", "boundary", "target_action", "future_fact", "completeness",
                    "delayed_report", "historical_management"))
REQUIRED_CHECKS = CHECKS - {"delayed_report", "historical_management"}
REVIEW_STATES = {"PASS", "CONCERN", "UNDETERMINED", "NOT_APPLICABLE"}


def verify_projection(archive, label, state, material):
    if (state["checkpoint_id"] != archive.checkpoints[label].checkpoint_id
            or state["checkpoint_id"] != material["checkpoint_id"]
            or state["memory_content_sha256"] != digest(material)):
        raise ValueError("MATERIAL_CONTENT_OR_CHECKPOINT_MISMATCH")
    provenance = state["memory_projection"]["provenance"]
    spans = defaultdict(list)
    if set(provenance) != {entry["version"] for entry in material["evidence"]}:
        raise ValueError("MATERIAL_VERSION_COVERAGE_MISMATCH")
    for entry in material["evidence"]:
        indexed = set()
        for row in provenance[entry["version"]]:
            handle, i = row["source_handle"], row["excerpt"]
            source = archive.pool.sources[handle]
            start, end = row["start"], row["end"]
            if (not source.authorized or source.patient_id != archive.alias
                    or source.source_id != row["source_id"] or source.source_version != row["source_version"]
                    or source.clinical_source_type != entry["type"] or archive.pool.evidence_ids[handle] != entry["evidence"]
                    or not 0 <= i < len(entry["excerpts"]) or not 0 <= start < end <= len(source.text)
                    or source.text[start:end] != entry["excerpts"][i]["text"]):
                raise ValueError("MATERIAL_EXACT_PROVENANCE_MISMATCH")
            indexed.add(i)
            spans[handle].append((start, end))
        if indexed != set(range(len(entry["excerpts"]))):
            raise ValueError("MATERIAL_EXCERPT_WITHOUT_PROVENANCE")
    return spans


def source_view(source, spans):
    sections = []
    end = 0
    for start, next_end in sorted(spans):
        if start > end:
            sections.append({"未投影": source.text[end:start]})
        if next_end > end:
            sections.append({"已投影": source.text[max(start, end):next_end]})
            end = next_end
    if end < len(source.text):
        sections.append({"未投影": source.text[end:]})
    return sections


def review_payload(archive, label, spans):
    cp = archive.checkpoints[label]
    result = {"候选问题": cp.decision_question, "决策时点": cp.boundary_raw,
              "日期精度": cp.boundary.precision, "原文锚点": archive.anchor_context[label], "来源": []}
    for group in archive.pool.duplicate_groups.values():
        group = [h for h in group if archive.pool.sources[h].authorized]
        if not group:
            continue
        source = archive.pool.sources[group[0]]
        occupied = {tuple(sorted(set(spans.get(h, ())))) for h in group}
        if len(occupied) != 1:
            raise ValueError("EXACT_DUPLICATE_PROJECTION_DIFFERS")
        clocks = [(c.raw.get("role"), c.raw.get("original_value_as_permitted") or c.raw.get("parsed_value"))
                  for c in archive.pool.clocks[group[0]] if c.window is not None]
        result["来源"].append({"来源": group, "文书类型": source.clinical_source_type,
            "来源时间": [f"{role} {value}" for role, value in dict.fromkeys(clocks)],
            "原文": source_view(source, next(iter(occupied)))})
    return result


def index_review_passages(payload):
    """Identify exact passages already present in the retrospective review input."""
    references = {}
    for document in payload["来源"]:
        source = document["来源"][0]
        passages, offset = [], 0
        for section in document["原文"]:
            channel, text = next(iter(section.items()))
            lines = text.splitlines(keepends=True)
            for start in range(0, len(lines), 5):
                quote = "".join(lines[start:start + 5])
                end = offset + len(quote)
                if quote.strip():
                    ref = f"{source}:{len(passages) + 1}"
                    passages.append({"编号": ref, channel: quote})
                    references[ref] = {"source": source, "quote": quote, "start": offset, "end": end}
                else:
                    passages.append({channel: quote})
                offset = end
        document["原文"] = passages
    return references


def bind_review_passages(vote, references):
    if not isinstance(vote, dict) or not isinstance(vote.get("issues"), list):
        raise ValueError("INDEXED_REVIEW_ISSUES_INVALID")
    issues = []
    for issue in vote["issues"]:
        if (not isinstance(issue, dict) or set(issue) != {"dimension", "severity", "ref", "rationale"}
                or not isinstance(issue["ref"], str) or issue["ref"] not in references):
            raise ValueError("INDEXED_REVIEW_REFERENCE_NOT_OFFERED")
        span = references[issue["ref"]]
        issues.append({k: v for k, v in issue.items() if k != "ref"} |
                      {"source": span["source"], "quote": span["quote"]})
    return {**vote, "issues": issues}


def technical_recheck_candidate(prior):
    vote = prior.get("vote") or {}
    return (prior["status"] == "HELD_REVIEW_REFERENCE_UNVERIFIED"
            and vote.get("eligibility") == "PROVISIONAL_ELIGIBLE"
            and all(vote.get("checks", {}).get(k) == "PASS" for k in ("cp_validity", "boundary", "target_action", "future_fact"))
            and all(issue.get("severity") == "NON_BLOCKING" for issue in vote.get("issues", [])))


def check_vote(vote, archive):
    checks = vote.get("checks")
    if (vote.get("eligibility") not in {"PROVISIONAL_ELIGIBLE", "HOLD", "UNDETERMINED"}
            or not isinstance(checks, dict) or set(checks) != CHECKS
            or any(not isinstance(x, str) or x not in REVIEW_STATES for x in checks.values())
            or not isinstance(vote.get("summary"), str) or not vote["summary"].strip()
            or not isinstance(vote.get("issues"), list)):
        return "HELD_INVALID_REVIEW_STRUCTURE"
    for issue in vote["issues"]:
        if not isinstance(issue, dict) or not all(isinstance(issue.get(k), str) and issue[k].strip()
                for k in ("dimension", "severity", "source", "quote", "rationale")):
            return "HELD_INVALID_REVIEW_STRUCTURE"
        source = archive.pool.sources.get(issue["source"])
        if (issue["dimension"] not in CHECKS or issue["severity"] not in {"BLOCKING", "NON_BLOCKING"}
                or source is None or not source.authorized or issue["quote"] not in source.text):
            return "HELD_REVIEW_REFERENCE_UNVERIFIED"
    if (vote["eligibility"] != "PROVISIONAL_ELIGIBLE" or any(checks[k] == "NOT_APPLICABLE" for k in REQUIRED_CHECKS)
            or "UNDETERMINED" in checks.values() or any(i["severity"] == "BLOCKING" for i in vote["issues"])):
        return "HELD_INDEPENDENT_REVIEW"
    if any(checks[k] == "CONCERN" and not any(i["dimension"] == k for i in vote["issues"]) for k in CHECKS):
        return "HELD_UNEXPLAINED_CONCERN"
    if any(checks[k] != "PASS" for k in ("boundary", "cp_validity", "target_action", "future_fact")):
        return "HELD_INDEPENDENT_REVIEW"
    return "PROVISIONAL_ELIGIBLE"


def with_archive(path, cases):
    manifest = read(path / "run-manifest.json")
    if (manifest["model"] == REVIEW_MODEL or manifest["clinical_status"] != "DEVELOPMENT_PROVISIONAL"
            or manifest["policy_version"] != "evidence-visibility-v0.4" or manifest["review_mode"] != "AUTONOMOUS"):
        raise ValueError("INDEPENDENT_REVIEW_REQUIRES_BASELINE_AUTONOMOUS_VISIBILITY")
    archive = Archive(Path(manifest["archive"]))
    if (manifest["patient_alias"] != archive.alias or manifest["archive_file_sha256"] != archive.hashes
            or cases[archive.alias]["delivery_sha256"] != archive.ingress["delivery_file_sha256"]):
        raise ValueError("VISIBILITY_ARCHIVE_NOT_FROM_FROZEN_DELIVERY")
    return archive, manifest


def review_one(path, archive, label, target, provider, plan, prior_reference=None):
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (receipt := target / "review.json").exists():
            return read(receipt)["status"]
        state_path = path / "research" / label / "evidence-state.json"
        material_path = path / "memory" / (label + ".json")
        outcome = {"clinical_status": "DEVELOPMENT_PROVISIONAL", "alias": archive.alias, "checkpoint": label,
                   "visibility_run": str(path), "audit_plan_sha256": digest(plan), "review_model": REVIEW_MODEL}
        if not state_path.is_file():
            return "WAITING_FOR_VISIBILITY_RECEIPT"
        state = read(state_path)
        outcome.update(visibility_agent_status=state["agent"]["status"], state_sha256=file_hash(state_path),
                       construction_status=archive.candidate_statuses[label])
        if archive.checkpoints[label].boundary is None:
            outcome["status"] = "HELD_UNKNOWN_BOUNDARY"
        elif not material_path.is_file():
            # Evidence state is written just before memory/progress by the active process.
            if label not in (read(path / "research/progress.json") if (path / "research/progress.json").exists() else {}):
                return "WAITING_FOR_VISIBILITY_RECEIPT"
            outcome["status"] = "HELD_NO_PROJECTED_MATERIAL"
        elif state["agent"]["status"] not in {"COMPLETED", "COMPLETED_WITH_SELECTION_ISSUES"}:
            outcome["status"] = "HELD_VISIBILITY_EXECUTION_INCOMPLETE"
        else:
            material = read(material_path)
            outcome["material_sha256"] = file_hash(material_path)
            spans = verify_projection(archive, label, state, material)
            payload = review_payload(archive, label, spans)
            if prior_reference is not None:
                prior_path, prior_hash = prior_reference
                prior = read(prior_path)
                if (file_hash(prior_path) != prior_hash or prior["visibility_run"] != str(path)
                        or prior["state_sha256"] != outcome["state_sha256"]
                        or prior["material_sha256"] != outcome["material_sha256"]
                        or not technical_recheck_candidate(prior)):
                    raise ValueError("INDEXED_REVIEW_ORIGINAL_SCOPE_CHANGED")
                references = index_review_passages(payload)
                outcome["prior_review_sha256"] = prior_hash
            outcome.update(excerpts=sum(len(r["excerpts"]) for r in material["evidence"]),
                           projected_sources=len(spans), audit_input_sha256=digest(payload))
            try:
                options = ({"stage": "batch-environment-indexed-review", "prompt": INDEXED_REVIEW_PROMPT}
                           if prior_reference is not None else {})
                raw, call = audit_call(archive, label, target, provider, plan, payload, **options)
                vote = json.loads(raw)
                outcome.update(invocation_id=call["invocation_id"], audit_request_sha256=call["request_sha256"])
                if prior_reference is not None:
                    outcome["indexed_vote"] = vote
                    vote = bind_review_passages(vote, references)
                    outcome["review_citations"] = {
                        row["ref"]: {k: v for k, v in references[row["ref"]].items() if k != "quote"}
                        for row in outcome["indexed_vote"]["issues"]
                    }
                outcome["vote"] = vote
                status = check_vote(vote, archive) if isinstance(vote, dict) else "HELD_INVALID_REVIEW_STRUCTURE"
                outcome["status"] = ("HELD_CONSTRUCTION_REVIEW_REQUIRED" if archive.candidate_statuses[label] != "verified"
                                     else status)
                outcome["independent_review_status"] = status
            except (ValueError, RuntimeError) as exc:
                outcome.update(status="HELD_AUDIT_EXECUTION", issue=type(exc).__name__, detail=str(exc))
        save_json(receipt, outcome, immutable=True)
        return outcome["status"]


def audit_call(archive, label, target, provider, plan, payload, *,
               stage="batch-environment-review", prompt=REVIEW_PROMPT, model=REVIEW_MODEL):
    adapter = OpenAISDKAdapter(api_key=provider.api_key, thinking=provider.thinking,
        base_url=provider.chat_completions_url.removesuffix("/chat/completions"))
    with asyncio.Runner() as runner, closing(RunRepository(target / "runs.sqlite3", ArtifactRepository(target / "artifacts"))) as repository:
        try:
            profile = EpisodeExecutionProfile.for_development(adapter, model, max_output_tokens=16384, http_max_attempts=2)
            is_environment_review = stage == "batch-environment-review"
            gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=profile.http_max_attempts,
                                          record_attempts=not is_environment_review)
            run_id = ("B-ENVIRONMENT-" if is_environment_review else stage + "-") + archive.checkpoints[label].checkpoint_id
            ctx = InvocationContext(patient_id=archive.alias, purpose="D_evo", condition="EPISODE_CONSTRUCTION_RETROSPECTIVE",
                repetition=0, run_id=run_id, budget_id=EPISODE_DEVELOPMENT_BUDGET_ID, cache_namespace="pending")
            ctx = ctx.model_copy(update={"cache_namespace": expected_cache_namespace(ctx)})
            binding = [plan, profile.run_config(), gateway.provider_profile, label, digest(payload)]
            if not is_environment_review:
                binding.extend((stage, digest(prompt)))
            config_hash = digest(binding)
            repository.ensure_run(run_id, archive.alias, "D_evo", max_model_requests=0)
            scope = [{"source_handle": internal, "patient_alias": archive.alias, "body_sha256": source.text_sha256,
                      "source_version": source.source_version, "deidentification_receipt_sha256": digest(archive.ingress),
                      "authorization_basis": source.authorization_basis}
                     for internal, source in archive.pool.binding.sources.items()]
            contract = "EPISODE12_" + stage.replace("-", "_").upper()
            gateway.start_source_construction(ctx, scope, model, [contract], config_hash,
                authorized_by=DEVELOPMENT_SCOPE, expires_at=None)
            transport = GatewayTransport(gateway, ctx, scope, config_hash, model, target / "requests",
                contract_prefix="EPISODE12", request_prefix="ENV", execution=profile, runner=runner)
            transport.stage, transport.unit = stage, label
            return transport.complete([{"role": "system", "content": prompt},
                                       {"role": "user", "content": canonical(payload)}])
        finally:
            runner.run(adapter.aclose())


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--visibility", type=Path, action="append")
    group.add_argument("--retry-technical", type=Path, action="append",
                       help="Recheck only unresolved provisional votes with unbound references in separate conditions")
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    output, matrix = args.output.resolve(), args.matrix.resolve()
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if not output.is_relative_to(matrix) or matrix == output or not matrix.is_relative_to(private):
        parser.error("output must be under the ignored private matrix")
    baseline = read(matrix / "manifest.json")
    cases = {row["alias"]: row for row in baseline["cases"] if row["alias"] in baseline["layer2_aliases"]}
    previous, selected = {}, {}
    if args.retry_technical:
        for directory in map(Path.resolve, args.retry_technical):
            if directory in (matrix, output) or not directory.is_relative_to(matrix):
                parser.error("technical holds must come from separate private audit conditions")
            parent = read(directory / "plan.json")
            if parent["cohort_manifest_sha256"] != file_hash(matrix / "manifest.json"):
                raise ValueError("INDEXED_REVIEW_COHORT_CHANGED")
            for alias, row in parent["visibility_runs"].items():
                path = Path(row["path"]).resolve()
                if (path != selected.setdefault(alias, path)
                        or row["manifest_sha256"] != file_hash(path / "run-manifest.json")):
                    raise ValueError("INDEXED_REVIEW_VISIBILITY_SCOPE_CHANGED")
            for receipt in sorted(directory.glob("*/*/review.json")):
                vote = read(receipt)
                if not technical_recheck_candidate(vote):
                    continue
                subject = vote["alias"], vote["checkpoint"]
                if subject in previous or vote["audit_plan_sha256"] != digest(parent):
                    raise ValueError("INDEXED_REVIEW_PRIOR_RECEIPT_AMBIGUOUS")
                previous[subject] = receipt, file_hash(receipt)
    paths = list(selected.values()) if args.retry_technical else args.visibility
    sources = [(p.resolve(), *with_archive(p.resolve(), cases)) for p in paths]
    if len({a.alias for _, a, _ in sources}) != len(sources):
        parser.error("freeze one autonomous Visibility run per patient for this condition")
    output.mkdir(mode=0o700, parents=True, exist_ok=True)
    plan = {"cohort_manifest_sha256": file_hash(matrix / "manifest.json"), "review_model": REVIEW_MODEL,
            "review_prompt_sha256": digest(INDEXED_REVIEW_PROMPT if args.retry_technical else REVIEW_PROMPT),
            "review_code_sha256": file_hash(Path(__file__)),
            "execution_commit": git(ROOT, "rev-parse", "HEAD"),
            "visibility_runs": {archive.alias: {"path": str(p), "manifest_sha256": file_hash(p / "run-manifest.json")}
                                for p, archive, _ in sources}}
    if args.retry_technical:
        plan["reference_recheck_targets"] = {f"{alias}/{label}": sha for (alias, label), (_, sha) in previous.items()}
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=REVIEW_MODEL)

    def review(job):
        path, archive, label = job
        target = output / archive.alias / label
        try:
            status = review_one(path, archive, label, target, provider, plan, previous.get((archive.alias, label)))
        except (OSError, KeyError, ValueError, TypeError) as exc:
            status = f"HELD_MECHANICAL_{type(exc).__name__}"
            save_json(target / "mechanical-failure.json", {"status": status, "detail": str(exc)}, immutable=True)
        print(json.dumps({"alias": archive.alias, "checkpoint": label, "status": status}), flush=True)

    jobs = [(p, a, label) for p, a, m in sources for label in m["checkpoints"]
            if not args.retry_technical or (a.alias, label) in previous]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(review, sorted(jobs, key=lambda job: (job[2], job[1].alias))))


if __name__ == "__main__":
    main()
