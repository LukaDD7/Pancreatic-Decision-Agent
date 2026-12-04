"""Read-only import of the aliased historical delivery; no re-adjudication."""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from pathlib import Path

from .binding import BindingError, SourceBinding
from .pipeline import run_construction
from .registry import RuleRegistry, StageSkills
from .runtime import (
    ConstructionInput,
    LegacySeed,
    RecordedResponse,
    SourceRecord,
    digest,
)


def byte_hash(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def write_result(result: dict, output: Path, *, include_model_inputs: bool = True):
    output.mkdir(parents=True, exist_ok=False)
    exported = dict(result)
    model_inputs = exported.pop("model_inputs", {})
    (output / "construction.json").write_text(
        json.dumps(exported, ensure_ascii=False, indent=2) + "\n"
    )
    if include_model_inputs:
        (output / "model_inputs.json").write_text(
            json.dumps(model_inputs, ensure_ascii=False, indent=2) + "\n"
        )


def delivered_source(
    alias: str, row: dict, source_file: Path
) -> tuple[SourceRecord, dict]:
    """The export README specifies equal-length masking and distinct hash domains."""
    exported_sha = hashlib.sha256(row["text"].encode()).hexdigest()
    upstream_sha = row.get("text_sha256")
    source = SourceRecord(
        patient_id=alias,
        source_id=row["key"],
        source_version=row["version"],
        text=row["text"],
        source_type=row.get("type", "UNKNOWN"),
        text_sha256=exported_sha,
        authorized=True,
        authorization_basis="USER_AUTHORIZED_LOCAL_ALIASED_HISTORY_OFFLINE_ONLY",
        clocks=row.get("clocks", []),
        file_handle=str(source_file),
    )
    provenance = {
        "patient_alias": alias,
        "source_id": row["key"],
        "source_version": row["version"],
        "upstream_claimed_body_sha256": upstream_sha,
        "delivered_body_sha256": exported_sha,
        "same_hash": upstream_sha == exported_sha,
        "upstream_bytes_verification": "MISSING_NOT_RECONSTRUCTED",
        "binding_hash_domain": "DELIVERED_ALIASED_TEXT_UTF8",
        "basis": "README.md#脱敏与复核; equal Unicode length masking; original file manifest retained",
    }
    return source, provenance


def delivered_citation(
    binding: SourceBinding, anchor: dict, source_domains: list[dict]
):
    """Rebind an exact export quote without asserting that original bytes were read."""
    sid = anchor.get("source", anchor.get("source_id"))
    version = anchor.get("version", anchor.get("source_version"))
    domains = [
        d
        for d in source_domains
        if d["source_id"] == sid and (version is None or d["source_version"] == version)
    ]
    if len(domains) != 1:
        raise BindingError("DEEP-I04: export hash domain missing or ambiguous")
    domain = domains[0]
    expected = anchor.get("body_sha256", anchor.get("source_sha256"))
    if expected not in {
        domain["upstream_claimed_body_sha256"],
        domain["delivered_body_sha256"],
    }:
        raise BindingError(
            "DEEP-I05: anchor hash is outside both declared export domains"
        )
    # cite_anchor still verifies delivered bytes, exact coordinates and quote.
    return binding.cite_anchor(
        {**anchor, "body_sha256": domain["delivered_body_sha256"]}
    )


def preproject_history(
    package: Path, output: Path, *, registry=None, skills=None
) -> dict:
    """New directory only. Imported labels do not become new semantic verdicts."""
    if output.exists():
        raise FileExistsError("DEEP-I01: refusing to overwrite any output directory")
    package = package.resolve(strict=True)
    if output.resolve().is_relative_to(package):
        raise ValueError("DEEP-I02: historical input tree is read-only")
    registry = registry or RuleRegistry()
    skills = skills or StageSkills(registry)
    manifest = {}

    def read(relative):
        path = package / relative
        raw = path.read_bytes()
        manifest[relative] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw)

    # Mandatory methodology/lineage sources are fingerprinted separately from
    # clinical data and are never passed to Discovery as patient evidence.
    for relative in [
        "README.md",
        "原因与实例索引.md",
        "implementation_lineage.md",
        "mode_a/Mode_A_协议与工作量.md",
    ]:
        manifest[relative] = byte_hash(package / relative)
    for name in [
        "CP_VALID",
        "CP_INVALID",
        "CP_UNRESOLVED",
        "Transition_INVALID",
        "Transition_UNRESOLVED",
    ]:
        read("examples/" + name + ".json")
    cp_audit = read("cp_audit.json")
    transition_audit = read("transition_audit.json")
    episode_audit = read("episode_audit.json")
    output.mkdir(parents=True, exist_ok=False)
    results, import_issues, migration, source_hash_domains = [], [], [], []
    all_candidate_dispositions = Counter()
    imported_discovery_scopes = Counter()
    candidate_origin_counts = Counter()
    cp_positions = {
        cp["checkpoint_id"]: i for i, cp in enumerate(cp_audit["checkpoints"])
    }
    for alias in sorted({c["patient_alias"] for c in cp_audit["checkpoints"]}):
        prefix = "annex/" + alias + "/"
        source_file = prefix + "aliased_sources.json"
        sources_data = read(source_file)
        adapted = [
            delivered_source(alias, s, package / source_file)
            for s in sources_data["sources"]
        ]
        sources = [s for s, _ in adapted]
        local_domains = [d for _, d in adapted]
        source_hash_domains.extend(local_domains)
        binding = SourceBinding(alias, sources)
        case_file = prefix + "raw_run/case_result.json"
        raw_case = read(case_file)
        records, discovery_rows = {}, []
        for collection in (
            "events",
            "out_of_scope_candidates",
            "rejected_mentions",
            "evidence_inventory",
        ):
            for row in raw_case.get(collection, []):
                records[digest(row)] = row
        # This is an explicit field adapter, not clinical keyword recognition.
        function_map = {
            "new_decision": "ACTUAL_DECISION",
            "reassessment": "REASSESSMENT",
            "repeat": "REPEATED_STATEMENT",
            "execution": "EXECUTION",
        }
        for row in records.values():
            try:
                span = row.get("span") or {}
                source_id = span.get("source_id")
                handle = binding.handle(source_id)
                quote = span.get("quote")
                if span.get("start") is not None:
                    citation = binding.cite_anchor(
                        {
                            "source_id": source_id,
                            "start": span["start"],
                            "end": span.get("end"),
                            "quote": quote,
                        }
                    )
                else:
                    from .semantic import Citation

                    citation = Citation(source_handle=handle, quote=quote)
                    binding.bind(citation)
                evidence = row.get("object_kind") == "evidence_artifact"
                discovery_rows.append(
                    {
                        "citations": [citation.model_dump(mode="json")],
                        "event_kind": "DIAGNOSTIC_EVIDENCE"
                        if evidence
                        else function_map.get(row.get("record_function"), "UNKNOWN"),
                        "scope": {"yes": "YES", "no": "NO"}.get(
                            row.get("scope"), "UNCERTAIN"
                        ),
                        "reason": "历史分类显式导入；新协议的临床语义识别尚未运行。",
                        "clinical_phase": "UNKNOWN",
                        "decision_domain": "UNKNOWN",
                        "trigger": {},
                        "uncertainties": [
                            "HISTORICAL_AGENT_PROVISIONAL",
                            "MISSING_NEW_PROTOCOL_DISCOVERY",
                        ],
                    }
                )
            except (ValueError, TypeError) as exc:
                import_issues.append(
                    {
                        "patient_alias": alias,
                        "legacy_event_id": row.get("event_id"),
                        "code": str(exc),
                        "raw_input_file": case_file,
                        "raw_input_row_sha256": digest(row),
                        "disposition": "RETAINED_IN_ORIGINAL_INPUT_NOT_SILENTLY_DROPPED",
                    }
                )
        seeds = []
        for cp in (c for c in cp_audit["checkpoints"] if c["patient_alias"] == alias):
            citations = []
            for anchor in cp["source_anchors"]:
                try:
                    citations.append(
                        delivered_citation(binding, anchor, local_domains).model_dump(
                            mode="json"
                        )
                    )
                except BindingError as exc:
                    import_issues.append(
                        {
                            "patient_alias": alias,
                            "legacy_cp_id": cp["checkpoint_id"],
                            "code": str(exc),
                            "raw_input_file": "cp_audit.json",
                            "anchor_sha256": digest(anchor),
                        }
                    )
            history = cp.get("adjudication_and_revision_history", {})
            phase = ((cp.get("E") or {}).get("legacy_evidence_state") or {}).get(
                "phase", "UNKNOWN"
            )
            seed = LegacySeed(
                legacy_id=cp["checkpoint_id"],
                opportunity_type=cp["cp_type"],
                cp_origin=cp["cp_origin"],
                clinical_phase=phase,
                decision_question=cp["management_question"],
                citations=citations,
                historical_status=str(
                    history.get("historical_agent_judgment") or "MISSING"
                ),
                # Exact historical reason stays in immutable input; an opaque
                # pointer avoids copying deeply nested identity-bearing strings.
                historical_reason="cp_audit.json#/checkpoints/"
                + str(cp_positions[cp["checkpoint_id"]])
                + "/adjudication_and_revision_history/historical_agent_reason",
                input_sha256=digest(cp),
            )
            seeds.append(seed)
        containers = [
            {
                "legacy_episode_id": e["episode_id"],
                "input_sha256": digest(e),
                "operation": "RETAIN_AS_GOAL_COURSE_REFERENCE",
                "clinical_episode_boundary_status": "MISSING",
                "legacy_member_cp_ids": e["member_cp_ids"],
            }
            for e in episode_audit["episodes"]
            if e["patient_alias"] == alias
        ]
        transitions = [
            {
                "legacy_transition_id": t["transition_id"],
                "from_legacy_cp_id": t["from_cp_id"],
                "to_legacy_cp_id": t["to_cp_id"],
                "input_sha256": digest(t),
            }
            for t in transition_audit["transitions"]
            if t["patient_alias"] == alias
        ]
        inputs = ConstructionInput(
            patient_alias=alias,
            data_origin="HISTORICAL_REAL_CLINICAL",
            sources=sources,
            legacy_seeds=seeds,
            legacy_containers=containers,
            legacy_transitions=transitions,
            responses=[
                RecordedResponse(
                    stage="discovery",
                    origin="HISTORICAL_IMPORT",
                    response_text=json.dumps(discovery_rows, ensure_ascii=False),
                    run_id="OFFLINE-FIELD-ADAPTER-v1",
                )
            ],
            input_provenance=[
                {"file": source_file, "byte_sha256": manifest[source_file]},
                {"file": case_file, "byte_sha256": manifest[case_file]},
                {"file": "cp_audit.json", "byte_sha256": manifest["cp_audit.json"]},
                {
                    "source_hash_domain_file": "../source_hash_domains.json",
                    "binding_hash_domain": "DELIVERED_ALIASED_TEXT_UTF8",
                    "upstream_bytes_verification": "MISSING_NOT_RECONSTRUCTED",
                },
            ],
        )
        result = run_construction(inputs, registry=registry, skills=skills)
        write_result(result, output / alias, include_model_inputs=False)
        all_candidate_dispositions.update(result["counts"]["cp_dispositions"])
        imported_discovery_scopes.update(result["counts"]["scope"])
        candidate_origin_counts.update(
            "LEGACY_SEED" if c["migration"] else "SOURCE_BOUND_PROJECTION"
            for c in result["opportunities"]
        )
        for candidate in result["opportunities"]:
            for old in candidate["migration"]:
                migration.append(
                    {
                        "patient_alias": alias,
                        "legacy_id": old["legacy_id"],
                        "candidate_handle": candidate["candidate_handle"],
                        "checkpoint_id": candidate["checkpoint_id"],
                        "operation": old["operation"],
                        "new_disposition": candidate["semantic_disposition"],
                        "new_projection_status": candidate["projection_status"],
                        "rule_ids": candidate["rule_ids"],
                        "original_record_sha256": old["input_sha256"],
                    }
                )
        results.append(
            dict(
                patient_alias=alias,
                **result["counts"],
                registry_rule_match_candidates=sum(
                    bool(c["rule_ids"]) for c in result["opportunities"]
                ),
                legacy_cp_count=len(seeds),
                legacy_transition_count=len(transitions),
                input_source_versions=len(sources),
                new_semantic_adjudication="MISSING",
            )
        )
    verified = {relative: byte_hash(package / relative) for relative in manifest}
    unchanged = verified == manifest
    summary = {
        "classification": "ENGINEERING",
        "protocol_version": "PDAC_DECISION_EPISODE_PROTOCOL_v1.0",
        "purpose": "HISTORICAL_OFFLINE_PREPROJECTION_NOT_NEW_MODEL_OR_CLINICAL_REVIEW",
        "cases": results,
        "legacy_counts": {
            "episodes": len(episode_audit["episodes"]),
            "checkpoints": len(cp_audit["checkpoints"]),
            "transitions": len(transition_audit["transitions"]),
        },
        "historical_cp_status_counts": cp_audit["historical_agent_status_counts"],
        "new_rule_semantic_identification": "MISSING; historical record_function only; no inferred clinical signals",
        "source_files_read_unchanged": unchanged,
        "real_model_requests": 0,
        "independent_eligibility_grants": 0,
        "physician_tasks_created": 0,
        "legacy_seed_new_dispositions": dict(
            Counter(m["new_disposition"] for m in migration)
        ),
        "all_candidate_dispositions": dict(all_candidate_dispositions),
        "imported_discovery_scope_counts": dict(imported_discovery_scopes),
        "candidate_origin_counts": dict(candidate_origin_counts),
        "totals": {
            "cases": len(results),
            **{
                key: sum(row[key] for row in results)
                for key in (
                    "sources",
                    "discovery",
                    "opportunities",
                    "registry_rule_match_candidates",
                    "episodes",
                    "relations",
                    "temporal_pass",
                    "research_transition_candidates",
                )
            },
            "import_issues": len(import_issues),
            "input_files_read": len(manifest),
        },
        "limitations": [
            "NAT_CONSENSUS_MISSING",
            "NEW_SEMANTIC_RESPONSES_MISSING",
            "FIRST_CLINICAL_AVAILABILITY_MISSING",
            "LEGACY_CONTAINER_BOUNDARIES_MISSING",
            "NO_ACCURACY_ESTIMATE",
            "CURRENT_REFERENCE_IS_NOT_RECOVERED_HISTORICAL_SOURCE",
        ],
        "input_package": str(package),
        "registry_sha256": registry.sha256,
        "source_hash_domain_counts": {
            "delivered_source_versions": len(source_hash_domains),
            "different_from_upstream_claimed_hash": sum(
                not d["same_hash"] for d in source_hash_domains
            ),
            "upstream_original_byte_verification": "MISSING_NOT_RECONSTRUCTED",
        },
    }
    (output / "offline_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
    )
    (output / "migration_lineage.json").write_text(
        json.dumps(migration, ensure_ascii=False, indent=2) + "\n"
    )
    (output / "import_issues.json").write_text(
        json.dumps(import_issues, ensure_ascii=False, indent=2) + "\n"
    )
    (output / "source_hash_domains.json").write_text(
        json.dumps(source_hash_domains, ensure_ascii=False, indent=2) + "\n"
    )
    (output / "input_manifest.json").write_text(
        json.dumps(
            {
                "hash_domain": "DELIVERY_FILE_BYTE_SHA256_NOT_HISTORICAL_ORIGINAL",
                "before": manifest,
                "after": verified,
                "unchanged": unchanged,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    )
    lines = [
        "# 十例历史离线预投影",
        "",
        "**[ENGINEERING]** 本轮只承接历史字段并执行新程序；没有新模型语义判断或独立临床结论。",
        "旧十个容器只作为 GoalCourse 引用。原117 CP逐一保留为未定旧候选，原71关系只保留迁移引用。",
        "本次规则匹配缺少新协议临床阶段/触发语义，不能用旧动作名或原文关键词补成新语义；这部分标为MISSING。候选增减不代表准确率。",
        "",
        "| 别名 | 来源版本 | 导入发现表述 | 新候选(含旧种子) | 新Episode | 时间通过 |",
        "|---|---:|---:|---:|---:|---:|",
    ]
    lines += [
        f"| {r['patient_alias']} | {r['sources']} | {r['discovery']} | {r['opportunities']} | {r['episodes']} | {r['temporal_pass']} |"
        for r in results
    ]
    lines += [
        "",
        f"全部候选分母为 {summary['totals']['opportunities']}：来源绑定投影 {candidate_origin_counts['SOURCE_BOUND_PROJECTION']}，历史 CP 种子 {candidate_origin_counts['LEGACY_SEED']}。全部候选裁定计数：{dict(all_candidate_dispositions)}；旧种子裁定计数仅以 {len(migration)} 为分母。",
        f"已导入发现表述 {summary['totals']['discovery']} 条，scope 分布 {dict(imported_discovery_scopes)}；NO/UNCERTAIN 均保留。注册表特定临床规则匹配候选 {summary['totals']['registry_rule_match_candidates']}；这表示新语义输入 MISSING，不表示病例没有对应机会。",
        "",
        f"[ENGINEERING] 本次来源绑定使用脱敏交付正文的 UTF-8 hash。{len(source_hash_domains)} 个来源版本中，{summary['source_hash_domain_counts']['different_from_upstream_claimed_hash']} 个交付正文 hash 与历史上游声明值不同；逐项双 hash 域见 source_hash_domains.json。等 Unicode 长度脱敏声明见原资料包 README。上游未脱敏原始字节核验为 MISSING_NOT_RECONSTRUCTED，未声称恢复或复核该原始字节。",
        "",
        f"已读取的 {len(manifest)} 个输入文件前后字节hash一致：{unchanged}。原文引用绑定问题见 import_issues.json；保留原输入路径和条目hash，未静默删除。",
        "真实模型请求、医生任务和资格授予均为0。INDEPENDENT_CLINICAL=MISSING。",
        "",
        "下一步需要新协议的许可语义裁定和临床可用时间核验。本轮合成验收只验证程序契约，不验证真实病例识别准确率。",
    ]
    (output / "十例离线预投影报告.md").write_text("\n".join(lines) + "\n")
    if not unchanged:
        raise RuntimeError("DEEP-I03: input bytes changed; output is not accepted")
    return summary
