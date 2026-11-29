from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import Field

from .common import (
    ArtifactRef,
    ContractModel,
    DataOrigin,
    FreezeStatus,
    NonEmptyStr,
    Sha256,
    Usage,
    VersionedObject,
)


class DatasetAssignment(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份，split间不变。")
    dataset: Literal["D_evo", "D_cal", "D_accept", "D_transfer", "D_locked", "D_external"] = Field(description="患者级互斥用途。")
    calibration_role: Literal["CALIBRATION", "INDEPENDENT_VERIFICATION"] | None = Field(description="D_cal内部患者级拆分；其他数据集为null。")
    assigned_by_ref: ArtifactRef = Field(description="真实分配清单或程序记录。")
    data_origin: DataOrigin = Field(description="患者资料性质。")


class ExposureEvent(ContractModel):
    exposure_id: NonEmptyStr = Field(description="接触事件身份。")
    patient_id: NonEmptyStr = Field(description="被接触患者。")
    exposure_type: Literal["FIXED_TEN", "HARNESS_REVISION", "STRATEGY_DEVELOPMENT", "EVALUATOR_DEVELOPMENT", "REFERENCE_ACCESS", "OUTPUT_RELEASE", "UNAUTHORIZED_ACCESS"] = Field(description="真实接触类型。")
    actor_ref: ArtifactRef = Field(description="接触主体或运行记录。")
    object_refs: tuple[ArtifactRef, ...] = Field(description="实际访问对象及版本。")
    occurred_at: NonEmptyStr = Field(description="实际接触时间。")
    independent_eligibility_invalidated: bool = Field(description="该接触是否使患者失去相应独立验证资格。")


class ResearchRunManifest(VersionedObject):
    run_id: NonEmptyStr = Field(description="预定业务运行身份。")
    patient_ids: tuple[NonEmptyStr, ...] = Field(description="预定患者集合，不从成功输出倒推。")
    purposes: tuple[Literal["D_evo", "D_cal", "D_accept", "D_transfer", "D_locked", "D_external"], ...] = Field(description="本次允许用途。")
    planned_matrix: tuple[tuple[NonEmptyStr, NonEmptyStr, NonEmptyStr, int], ...] = Field(description="患者、临床CP、实验条件、独立重复R的预定矩阵。")
    checkpoint_refs: tuple[ArtifactRef, ...] = Field(description="预定临床CP版本。")
    transition_refs: tuple[ArtifactRef, ...] = Field(description="预定研究转换版本。")
    release_refs: tuple[ArtifactRef, ...] = Field(description="预定许可资料包。")
    questionnaire_refs: tuple[ArtifactRef, ...] = Field(default=(), description="预定表单版本。")
    system_version: NonEmptyStr = Field(description="系统版本。")
    code_commit: NonEmptyStr = Field(description="实际代码提交或开发工作树标识。")
    dependency_lock_sha256: Sha256 = Field(description="uv.lock字节hash。")
    schema_pack_sha256: Sha256 = Field(description="冻结Schema包hash。")
    dictionary_sha256: Sha256 = Field(description="实际字典包hash。")
    graph_topology_sha256: Sha256 = Field(description="LangGraph图拓扑hash。")
    prompt_sha256: Sha256 = Field(description="实际提示词hash。")
    provider_config_sha256: Sha256 = Field(description="脱敏provider配置hash。")
    tool_config_sha256: Sha256 = Field(description="工具权限配置hash。")
    budget_id: NonEmptyStr = Field(description="预算身份。")
    max_model_requests: int = Field(ge=0, description="全链请求上限，含记忆和格式修复。")
    max_total_tokens: int | None = Field(ge=0, description="全链token上限；未设置null，不是0。")
    seed: int = Field(description="实验顺序与抽样种子。")
    independent_repetitions: int = Field(gt=0, description="每个条件的独立重复R。")
    planned_evaluation_refs: tuple[ArtifactRef, ...] = Field(description="输出前预定的评价对象集合。")
    freeze_status: FreezeStatus = Field(description="运行配置冻结状态。")
    data_origin: DataOrigin = Field(description="运行数据性质。")


class RunReceipt(VersionedObject):
    planned_run_id: NonEmptyStr = Field(description="对应预定运行，不因失败消失。")
    run_status: Literal["COMPLETED", "REFUSED", "TIMEOUT", "PARSE_ERROR", "PROVIDER_ERROR", "BUDGET_EXHAUSTED", "EXTERNAL_OUTCOME_UNKNOWN", "NOT_RUN", "WAITING_FOR_REVIEW"] = Field(description="实际技术执行状态。")
    exact_visible_input_sha256: Sha256 | None = Field(description="精确可见输入hash；未运行null。")
    permitted_source_catalog_ref: ArtifactRef | None = Field(description="实际许可来源目录；未运行null。")
    model_response_raw_ref: ArtifactRef | None = Field(description="原始模型响应；无响应null。")
    parsed_output_ref: ArtifactRef | None = Field(description="结构校验后的输出；无有效输出null。")
    format_feedback_count: int = Field(ge=0, description="格式修复模型请求次数，单独计费。")
    error_path: tuple[NonEmptyStr, ...] = Field(default=(), description="实际错误处理链。")
    memory_state_ref: ArtifactRef | None = Field(description="实际承接的模型记忆对象；无则null。")
    cache_namespace: NonEmptyStr = Field(description="本次隔离缓存命名空间。")
    cache_hit: bool = Field(description="是否复用同运行精确请求缓存；独立重复禁止跨运行命中。")
    usage: Usage = Field(description="实际usage或未知，未知不为0。")
    final_output_sha256: Sha256 | None = Field(description="最终输出hash；无输出null。")
    no_model_replay: bool = Field(description="是否为无模型离线重放；不得计为新推理。")
    runtime_checkpoint_id: NonEmptyStr | None = Field(description="LangGraph运行快照ID，与临床CP严格区分。")
    data_origin: DataOrigin = Field(description="运行数据性质。")


class ExperimentDefinition(VersionedObject):
    experiment_id: NonEmptyStr = Field(description="实验定义身份。")
    family: Literal["A_Z0_Z3", "A_B1_B2", "S0_BASELINE", "B_F0_F2", "C_EVALUATOR", "RSI_S_LONG_SINGLE"] = Field(description="实验族。")
    condition: Literal["B1", "B2", "S0", "Z0", "Z1", "Z2", "Z3", "F0", "F1", "F2", "S_long", "S_single"] = Field(description="实验条件。")
    base_system_ref: ArtifactRef = Field(description="共同系统起点；S_long与S_single必须相同。")
    enabled_memory_components: tuple[Literal["E", "B", "U"], ...] = Field(description="结构化记忆消融范围。")
    guideline_access: bool = Field(description="是否允许冻结指南检索。")
    allowed_tool_names: tuple[NonEmptyStr, ...] = Field(description="显式工具allowlist。")
    measurement_isolated_from_decision: bool = Field(description="Z0等机制测量是否禁止反向进入决策。")
    critic_affects_current_output: bool = Field(description="S0中Critic是否影响本次最终输出，须预登记。")
    max_model_requests: int = Field(ge=0, description="含Memory/Decision/Critic和修复的预算。")
    freeze_status: FreezeStatus = Field(description="正式实验前配置冻结状态。")
    data_origin: DataOrigin = Field(description="实验定义数据性质。")


class FeedbackKind(str, Enum):
    FACT = "FACT"
    TEMPORAL_RELATION = "TEMPORAL_RELATION"
    CLINICAL_EVALUATION = "CLINICAL_EVALUATION"


class FeedbackClaim(VersionedObject):
    claim_id: NonEmptyStr = Field(description="反馈主张身份。")
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    episode_id: NonEmptyStr = Field(description="Episode身份。")
    subject_ref: ArtifactRef = Field(description="被质疑CP或转换。")
    subject_object_id: NonEmptyStr = Field(description="被质疑对象，区别于本反馈主张继承的版本化object_id。")
    defect_type: NonEmptyStr = Field(description="冻结缺陷字典代码。")
    feedback_kind: FeedbackKind = Field(description="事实、跨时点关系或临床评价。")
    field_path: NonEmptyStr = Field(description="被质疑字段路径。")
    claim: NonEmptyStr = Field(description="Critic主张原文。")
    evidence_refs: tuple[ArtifactRef, ...] = Field(description="主张引用的许可依据。")
    expected_local_change: NonEmptyStr = Field(description="预期局部修改，不是已核验修复标签。")
    critic_version: NonEmptyStr = Field(description="Learning Critic版本。")
    critic_input_sha256: Sha256 = Field(description="Critic精确输入hash。")
    condition: Literal["F0", "F1", "F2"] = Field(description="生成条件，原始产出跨条件保留。")
    dedup_key: NonEmptyStr = Field(description="患者、Episode、CP/转换、对象和缺陷类型构成的去重键。")
    data_origin: DataOrigin = Field(description="主张数据性质。")


class VerificationRecord(VersionedObject):
    claim_ref: ArtifactRef = Field(description="被核验主张确切版本。")
    status: Literal["SUPPORTED", "REFUTED", "UNDETERMINED"] = Field(description="独立核验支持、反驳或未定。")
    verifier_type: Literal["INDEPENDENT_PROGRAM", "INDEPENDENT_HUMAN", "CLINICAL_REFERENCE"] = Field(description="核验主体；Learning Critic不得自裁。")
    verifier_ref: ArtifactRef = Field(description="实际核验者或程序记录。")
    reference_ref: ArtifactRef = Field(description="原文、时间台账或临床参考确切版本。")
    reason: NonEmptyStr = Field(description="核验理由和范围。")
    evidence_refs: tuple[ArtifactRef, ...] = Field(description="支持核验结论的依据。")
    blinded_to_critic_rationale: bool = Field(description="是否按方案保持相应盲态。")
    data_origin: DataOrigin = Field(description="核验数据性质。")


class FeedbackContentEntry(ContractModel):
    content_id: NonEmptyStr = Field(description="共同内容清单稳定身份。")
    content_type: Literal["SOURCE_SEGMENT", "FACT_ATTRIBUTE", "OUTPUT_FIELD", "CONDITION_RECORD"] = Field(description="共同信息类别；关系表达另存。")
    content_sha256: Sha256 = Field(description="实际内容规范hash。")
    source_ref: ArtifactRef | None = Field(description="可追溯来源；纯输出字段可为null。")


class FeedbackInputManifest(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    transition_ref: ArtifactRef = Field(description="共同可评价研究转换。")
    condition: Literal["F1", "F2"] = Field(description="当前反馈条件。")
    common_content: tuple[FeedbackContentEntry, ...] = Field(description="F1/F2必须完全相同的来源、事实属性、输出和条件记录。")
    alignment_entries: tuple[tuple[NonEmptyStr, NonEmptyStr], ...] = Field(default=(), description="F2对象级关系表达，只能引用共同内容ID；F1为空。")
    session_namespace: NonEmptyStr = Field(description="每个条件独立会话及缓存命名空间。")
    preliminary_judgment_ref: ArtifactRef = Field(description="本条件会话先形成并锁定的临时判断。")
    data_origin: DataOrigin = Field(description="输入清单数据性质。")


class LocalRepairAttempt(VersionedObject):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    verification_ref: ArtifactRef = Field(description="已独立SUPPORTED的反馈核验；未定不得作确定修复。")
    original_output_ref: ArtifactRef = Field(description="原输出或记忆及hash。")
    allowed_field_paths: tuple[NonEmptyStr, ...] = Field(description="获准修改的E/B/U字段。")
    patch: tuple[tuple[NonEmptyStr, str], ...] = Field(description="实际字段路径到JSON值的补丁。")
    unchanged_content_sha256: Sha256 = Field(description="未修改组件hash。")
    fixed_input_ref: ArtifactRef = Field(description="固定许可输入；修复不得修改原文。")
    rerun_config_ref: ArtifactRef = Field(description="下游重跑配置及同等预算。")
    repaired_output_ref: ArtifactRef | None = Field(description="修复后输出；技术失败为null。")
    independent_evaluation_ref: ArtifactRef | None = Field(description="独立修复评价；未评价null。")
    defect_corrected: bool | None = Field(description="目标缺陷是否纠正；未评价null。")
    acceptable_plan_preserved: bool | None = Field(description="原本可接受计划是否未破坏；未知null。")
    data_origin: DataOrigin = Field(description="修复实验数据性质。")


class EvaluatorRelease(VersionedObject):
    evaluator_id: NonEmptyStr = Field(description="Evaluation Critic身份。")
    rubric_ref: ArtifactRef = Field(description="固定rubric及版本。")
    model: NonEmptyStr = Field(description="固定模型。")
    prompt_ref: ArtifactRef = Field(description="固定提示词。")
    tool_allowlist: tuple[NonEmptyStr, ...] = Field(description="固定工具范围。")
    action_mapping_ref: ArtifactRef = Field(description="冻结动作语义映射。")
    calibration_patient_set_sha256: Sha256 = Field(description="D_cal校准患者清单hash。")
    verification_patient_set_sha256: Sha256 = Field(description="D_cal独立核验患者清单hash，二者不重叠。")
    preregistered_thresholds_ref: ArtifactRef | None = Field(description="预登记门槛；未冻结null。")
    calibration_result_ref: ArtifactRef | None = Field(description="校准结果；未完成null。")
    independent_verification_result_ref: ArtifactRef | None = Field(description="一次独立核验结果；未完成null。")
    status: Literal["DRAFT", "CALIBRATING", "VERIFICATION_FAILED", "FROZEN"] = Field(description="评价器发布状态。")
    clinical_proxy_release: bool = Field(description="门槛未冻结或未通过时必须false。")
    allowed_scope: NonEmptyStr = Field(description="允许用途和患者范围。")
    data_origin: DataOrigin = Field(description="评价器数据性质。")


class LearningUnit(VersionedObject):
    learning_unit_id: NonEmptyStr = Field(description="学习单元身份。")
    source_dataset: Literal["D_evo"] = Field(description="仅允许D_evo已核验反馈进入通用学习。")
    supported_verification_refs: tuple[ArtifactRef, ...] = Field(min_length=1, description="已SUPPORTED且获准的反馈。")
    problem_pattern: NonEmptyStr = Field(description="可迁移问题模式，不包含病例答案。")
    evidence_scope: NonEmptyStr = Field(description="学习依据范围。")
    transferable_rule: NonEmptyStr = Field(description="通用规则，与患者事实分开。")
    patient_fact_refs: tuple[ArtifactRef, ...] = Field(default=(), description="来源追溯用私有依据，不写入通用技能文本。")
    data_origin: DataOrigin = Field(description="学习单元数据性质。")


class StrategyPatch(VersionedObject):
    patch_id: NonEmptyStr = Field(description="修改包身份。")
    parent_system_ref: ArtifactRef = Field(description="共同S0或父系统准确hash。")
    target_component: Literal["PROMPT", "SKILL", "STRATEGY_PARAMETER"] = Field(description="获准修改组件。")
    allowed_paths: tuple[NonEmptyStr, ...] = Field(description="获准文件或配置字段。")
    actual_diff: NonEmptyStr = Field(description="实际修改diff。")
    learning_unit_ids: tuple[NonEmptyStr, ...] = Field(description="依据学习单元。")
    hypothesis: NonEmptyStr = Field(description="预期改善与作用机制。")
    budget: int = Field(ge=0, description="修改与评价预算。")
    regression_risks: tuple[NonEmptyStr, ...] = Field(description="预定非目标和安全退化风险。")
    status: Literal["PROPOSED", "BUILT", "HARD_GATE_PASSED", "ACCEPTANCE_EVALUATED", "ACCEPTED", "REJECTED", "FAILED", "ROLLED_BACK"] = Field(description="append-only候选生命周期。")
    data_origin: DataOrigin = Field(description="修改包数据性质。")


class AcceptanceReceipt(VersionedObject):
    patch_ref: ArtifactRef = Field(description="被验收修改包及父版本。")
    evaluator_release_ref: ArtifactRef | None = Field(description="正式临床验收所需冻结评价器；技术模式可为null。")
    acceptance_dataset: Literal["D_accept"] = Field(description="固定内部验收数据集。")
    task_matrix_ref: ArtifactRef = Field(description="同批预定任务与预算。")
    target_check_ref: ArtifactRef = Field(description="目标缺陷检查结果。")
    non_target_check_ref: ArtifactRef = Field(description="非目标退化检查结果。")
    safety_check_ref: ArtifactRef = Field(description="安全门禁结果。")
    decision: Literal["ACCEPT", "REJECT", "ROLLBACK", "TECHNICAL_ONLY"] = Field(description="固定程序决定，学习主体不能自授PASS。")
    reason: NonEmptyStr = Field(description="接受、拒绝、回滚或仅技术验证理由。")
    returned_to_modifier: bool = Field(description="病例级参考禁止返回修改器；仅预登记汇总可返回。")
    data_origin: DataOrigin = Field(description="验收数据性质。")


class MetricSpec(ContractModel):
    metric_id: NonEmptyStr = Field(description="指标身份。")
    version: NonEmptyStr = Field(description="指标口径版本。")
    protocol_section: NonEmptyStr = Field(description="方案章节。")
    analysis_unit: Literal["PATIENT", "CLINICAL_CHECKPOINT", "TRANSITION", "OBJECT", "ACTION", "RUN"] = Field(description="分析单位。")
    unit: Literal["PROPORTION", "PERCENT", "PERCENTAGE_POINTS"] = Field(description="数值单位；比例不冒充百分点。")
    numerator_predicate: NonEmptyStr = Field(description="分子谓词及版本。")
    denominator_source: NonEmptyStr = Field(description="冻结分母清单来源，禁止默认使用输出结果行数。")
    reference_version: NonEmptyStr = Field(description="独立参考版本。")
    undetermined_policy: NonEmptyStr = Field(description="临床未定上下界处理。")
    failure_policy: NonEmptyStr = Field(description="技术失败处理。")
    unreviewed_policy: NonEmptyStr = Field(description="未审核处理。")
    aggregation_weight: Literal["PATIENT_EQUAL", "OBJECT_EQUAL", "PREREGISTERED"] = Field(description="聚合权重。")
    interval_method: Literal["PATIENT_PAIRED_BOOTSTRAP_2000", "GEE_PATIENT_CLUSTER", "NONE"] = Field(description="区间方法。")
    zero_denominator: Literal["NA_NOT_APPLICABLE"] = Field(description="零分母返回null，不输出0、100或NaN。")
    allowed_use: NonEmptyStr = Field(description="允许研究用途。")


class MetricResult(ContractModel):
    metric_id: NonEmptyStr = Field(description="指标身份。")
    metric_version: NonEmptyStr = Field(description="指标版本。")
    unit: Literal["PROPORTION", "PERCENT", "PERCENTAGE_POINTS"] = Field(description="与MetricSpec一致的数值单位。")
    value: float | None = Field(description="指标值；零分母为null。")
    numerator: int = Field(ge=0, description="实际分子。")
    denominator: int = Field(ge=0, description="实际冻结分母。")
    undetermined_count: int = Field(ge=0, description="未定数。")
    failure_count: int = Field(ge=0, description="技术失败数。")
    reference_coverage: float | None = Field(ge=0, le=1, description="参考覆盖率；零分母null。")
    patient_count: int = Field(ge=0, description="患者数。")
    status: Literal["OK", "NOT_APPLICABLE_ZERO_DENOMINATOR", "REFERENCE_NOT_EXHAUSTIVE"] = Field(description="指标可报告状态。")
    denominator_manifest_sha256: Sha256 = Field(description="实际冻结分母清单hash。")
    exclusion_reasons: tuple[tuple[NonEmptyStr, int], ...] = Field(default=(), description="排除原因及数量。")
