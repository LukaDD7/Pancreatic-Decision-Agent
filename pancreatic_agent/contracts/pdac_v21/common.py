from __future__ import annotations

from enum import Enum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from . import PROTOCOL_VERSION, SCHEMA_SEMANTIC_VERSION

NonEmptyStr = Annotated[str, StringConstraints(min_length=1, strip_whitespace=False)]
Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ISODateTime = Annotated[str, StringConstraints(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})$")]


class ContractModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, allow_inf_nan=False,
        validate_assignment=True, validate_default=True,
    )


class DataOrigin(str, Enum):
    SYNTHETIC = "SYNTHETIC"
    REAL_CLINICAL = "REAL_CLINICAL"
    REAL_REVIEW = "REAL_REVIEW"


class ActorType(str, Enum):
    PROGRAM = "PROGRAM"
    MODEL = "MODEL"
    INDEPENDENT_HUMAN = "INDEPENDENT_HUMAN"
    COORDINATOR = "COORDINATOR"


class Producer(ContractModel):
    actor_type: ActorType = Field(description="主体类别；模型提案与独立人员意见不得混用。")
    actor_id: NonEmptyStr = Field(description="实际程序、模型运行或经授权人员的稳定标识。")
    run_id: NonEmptyStr | None = Field(description="产生对象的运行；无运行的人工提交为null。")
    code_commit: NonEmptyStr | None = Field(description="实际代码提交；未知时为null，禁止回填旧运行。")
    model: NonEmptyStr | None = Field(description="实际模型名称；非模型主体为null。")
    prompt_sha256: Sha256 | None = Field(description="实际提示词hash；未使用提示词为null。")
    config_sha256: Sha256 = Field(description="实际生效配置的规范JSON hash。")


class InputBinding(ContractModel):
    role: NonEmptyStr = Field(description="输入在生产过程中的用途。")
    artifact_id: NonEmptyStr = Field(description="输入对象稳定身份。")
    revision_id: NonEmptyStr = Field(description="输入对象确切版本。")
    sha256: Sha256 = Field(description="输入对象规范内容hash。")


class VersionedObject(ContractModel):
    schema_version: Literal[SCHEMA_SEMANTIC_VERSION] = Field(default=SCHEMA_SEMANTIC_VERSION, description="交换Schema语义版本。")
    protocol_version: Literal[PROTOCOL_VERSION] = Field(default=PROTOCOL_VERSION, description="研究方案版本。")
    object_id: NonEmptyStr = Field(description="对象稳定身份；内容修订不改变身份。")
    revision_id: NonEmptyStr = Field(description="本次内容修订身份。")
    parent_revision_id: NonEmptyStr | None = Field(description="父修订；首版为null。")
    created_at: ISODateTime = Field(description="对象创建时间，不是临床事实可用时间。")
    producer: Producer = Field(description="实际写入主体及代码、模型和配置绑定。")
    input_bindings: tuple[InputBinding, ...] = Field(default=(), description="生产该对象实际消费的不可变输入。")
    content_sha256: Sha256 | None = Field(default=None, description="除本字段外的规范JSON hash；null表示尚未封存。")


class ArtifactRef(ContractModel):
    artifact_id: NonEmptyStr = Field(description="不可变产物身份。")
    revision_id: NonEmptyStr = Field(description="不可变产物修订。")
    sha256: Sha256 = Field(description="产物字节或规范JSON hash，须配合hash_domain解释。")
    hash_domain: Literal["BYTE_SHA256", "CANONICAL_JSON_SHA256", "SOURCE_TEXT_SHA256", "PERMITTED_TEXT_SHA256"] = Field(description="hash计算域。")
    media_type: NonEmptyStr = Field(description="产物媒体类型。")


class ValidationIssue(ContractModel):
    issue_id: NonEmptyStr = Field(description="稳定问题或回归编号。")
    code: NonEmptyStr = Field(description="机器可读失败原因。")
    object_ref: NonEmptyStr | None = Field(description="受影响对象；全局问题为null。")
    field_path: NonEmptyStr | None = Field(description="JSON字段路径；无单一路径为null。")
    source_refs: tuple[NonEmptyStr, ...] = Field(default=(), description="相关来源身份。")
    first_observed_stage: NonEmptyStr = Field(description="首次发现问题的处理阶段。")
    blocks: tuple[NonEmptyStr, ...] = Field(default=(), description="该问题明确阻断的下游放行。")
    retryable: bool = Field(description="相同输入直接重试是否可能改变结果。")
    allowed_repair_scope: NonEmptyStr | None = Field(description="允许的修复边界；不可修复为null。")


class ValidationReceipt(ContractModel):
    status: Literal["PASS", "FAIL", "REVIEW_REQUIRED"] = Field(description="结构或语义核验结果，不代表临床有效性。")
    issues: tuple[ValidationIssue, ...] = Field(default=(), description="逐项问题；局部问题不清空其他合法对象。")
    input_sha256: Sha256 = Field(description="实际核验输入hash。")
    output_sha256: Sha256 | None = Field(description="实际输出hash；无输出为null。")


class StageStatus(str, Enum):
    COMPLETED = "COMPLETED"
    WAITING_FOR_REVIEW = "WAITING_FOR_REVIEW"
    FAILED = "FAILED"
    EXTERNAL_OUTCOME_UNKNOWN = "EXTERNAL_OUTCOME_UNKNOWN"


class StageResultBase(ContractModel):
    run_id: NonEmptyStr = Field(description="业务运行身份。")
    unit_id: NonEmptyStr = Field(description="当前处理单位，禁止继承其他单位输出。")
    attempt_id: NonEmptyStr = Field(description="当前尝试身份。")
    input_sha256: Sha256 = Field(description="当前单位精确输入hash。")
    partial_refs: tuple[ArtifactRef, ...] = Field(default=(), description="当前单位保留的半成品，不是完成输出。")


class CompletedStageResult(StageResultBase):
    status: Literal[StageStatus.COMPLETED] = StageStatus.COMPLETED
    output_ref: ArtifactRef = Field(description="当前单位已提交完成输出。")
    receipt_ref: ArtifactRef = Field(description="当前单位提交回执。")


class WaitingStageResult(StageResultBase):
    status: Literal[StageStatus.WAITING_FOR_REVIEW] = StageStatus.WAITING_FOR_REVIEW
    assignment_ref: ArtifactRef = Field(description="稳定人工审核分配。")


class FailedStageResult(StageResultBase):
    status: Literal[StageStatus.FAILED] = StageStatus.FAILED
    error_ref: ArtifactRef = Field(description="当前单位错误回执。")


class UnknownStageResult(StageResultBase):
    status: Literal[StageStatus.EXTERNAL_OUTCOME_UNKNOWN] = StageStatus.EXTERNAL_OUTCOME_UNKNOWN
    invocation_ref: ArtifactRef = Field(description="已发出但外部结果未知的调用记录。")


StageResult = Annotated[
    CompletedStageResult | WaitingStageResult | FailedStageResult | UnknownStageResult,
    Field(discriminator="status"),
]


class FreezeStatus(str, Enum):
    DRAFT = "DRAFT"
    FROZEN = "FROZEN"
    SUPERSEDED = "SUPERSEDED"


class NextStep(ContractModel):
    status: Literal["DEFINED", "UNDETERMINED"] = Field(description="下一关键步骤是否已有依据。")
    description: NonEmptyStr | None = Field(description="步骤原文或结构化描述；未定为null。")
    provider_ref: NonEmptyStr | None = Field(description="步骤提供者及依据对象；未定为null。")
    evidence_refs: tuple[ArtifactRef, ...] = Field(default=(), description="支持该步骤的当时可见依据。")


class TaskContract(VersionedObject):
    task_id: NonEmptyStr = Field(description="研究任务稳定身份。")
    task_version: NonEmptyStr = Field(description="任务定义版本。")
    management_goal: NonEmptyStr = Field(description="该管理问题服务的目标。")
    management_question_id: NonEmptyStr = Field(description="管理问题稳定身份。")
    assessment_purpose: NonEmptyStr = Field(description="本时点评估目的。")
    task_next_key_step: NextStep = Field(description="任务定义的下一关键步骤，与模型提议分离。")
    time_boundary: ISODateTime | None = Field(description="带timezone的精确资料检索界限；旧精度或timezone待核时为null。")
    time_boundary_status: Literal["EXACT", "REVIEW_REQUIRED"] = Field(default="EXACT", description="精确界限与待核界限分开；待核不得进入正式可见性判断。")
    time_boundary_raw: NonEmptyStr | None = Field(default=None, description="迁移时保留的旧时间界限原文，不改写为已核实available时间。")
    time_boundary_precision: Literal["SECOND", "MINUTE", "DAY", "MONTH", "UNKNOWN"] = Field(default="SECOND", description="时间界限原始精度，不以补零提高精度。")
    guideline_id: NonEmptyStr | None = Field(description="获准指南身份；未使用为null。")
    guideline_version: NonEmptyStr | None = Field(description="获准指南版本；未使用为null。")
    guideline_sha256: Sha256 | None = Field(description="获准指南内容hash；未使用为null。")
    allowed_source_policy_version: NonEmptyStr = Field(description="来源许可政策版本。")
    visibility_policy_version: NonEmptyStr = Field(description="时间可见性政策版本。")
    task_scope: Literal["PRIMARY", "NON_PRIMARY", "UNDETERMINED"] = Field(description="研究主评价范围。")
    freeze_status: FreezeStatus = Field(description="任务临床定义的冻结状态。")
    data_origin: DataOrigin = Field(description="任务数据性质；正式门禁拒绝合成对象冒充真实研究。")

    @model_validator(mode="after")
    def consistent_time_boundary(self):
        if self.time_boundary_status == "EXACT":
            if self.time_boundary is None or self.time_boundary_precision not in {"SECOND", "MINUTE"}:
                raise ValueError("Exact task boundary requires a timezone-aware second/minute value")
        elif self.time_boundary is not None or self.time_boundary_raw is None:
            raise ValueError("Unresolved task boundary requires raw text and a null exact value")
        return self


class FunctionToolArguments(ContractModel):
    name: NonEmptyStr = Field(description="模型请求的函数名称。")
    arguments: str = Field(description="供应商原样返回的参数字符串，由调用方校验。")


class FunctionToolCall(ContractModel):
    id: NonEmptyStr = Field(description="供应商分配的工具调用身份。")
    type: Literal["function"] = "function"
    function: FunctionToolArguments


class ModelMessage(ContractModel):
    role: Literal["system", "user", "assistant", "tool"] = Field(description="OpenAI兼容消息角色。")
    content: str | None = Field(description="实际发送文本；模型只请求工具时可为null。")
    name: NonEmptyStr | None = Field(default=None, description="可选工具或参与者名称。")
    tool_call_id: NonEmptyStr | None = Field(default=None, description="工具响应对应调用身份。")
    tool_calls: tuple[FunctionToolCall, ...] = Field(default=(), exclude_if=lambda calls: not calls,
        description="模型原始函数调用，按供应商返回顺序保存。")

    @model_validator(mode="after")
    def consistent_message(self):
        if self.tool_calls and self.role != "assistant":
            raise ValueError("Only assistant messages can request tool calls")
        if not self.content and not self.tool_calls:
            raise ValueError("Model messages require content or assistant tool calls")
        if self.role == "tool" and not self.tool_call_id:
            raise ValueError("Tool responses require the matching call ID")
        return self


class ModelRequest(ContractModel):
    request_id: NonEmptyStr = Field(description="请求稳定身份。")
    messages: tuple[ModelMessage, ...] = Field(min_length=1, description="准确模型输入消息。")
    tools: tuple[dict[str, Any], ...] = Field(default=(), description="获准工具定义；发送前另做JSON安全检查。")
    tool_choice: Literal["auto", "none"] | None = Field(default=None, exclude_if=lambda mode: mode is None,
        description="显式的函数调用模式；无工具的旧请求保持原有序列化。")
    model: NonEmptyStr = Field(description="请求模型。")
    temperature: float = Field(default=0, ge=0, le=2, description="采样温度。")
    max_output_tokens: int = Field(gt=0, description="输出token上限。")
    timeout_seconds: float = Field(gt=0, description="单次HTTP请求超时。")
    wire_schema: dict[str, Any] | None = Field(default=None, description="供应商支持的结构化输出子集，不替代完整研究Schema。")
    output_contract: NonEmptyStr = Field(description="本地完整输出契约名称及版本。")
    response_mode: Literal["JSON_OBJECT", "JSON_SCHEMA", "TEXT"] = Field(default="JSON_OBJECT", description="预登记的供应商输出模式。")


class InvocationContext(ContractModel):
    patient_id: NonEmptyStr = Field(description="患者稳定研究身份。")
    purpose: Literal["D_evo", "D_cal", "D_accept", "D_transfer", "D_locked", "D_external"] = Field(description="患者数据用途。")
    condition: NonEmptyStr = Field(description="实验条件。")
    repetition: int = Field(ge=0, description="独立重复编号。")
    run_id: NonEmptyStr = Field(description="运行身份。")
    budget_id: NonEmptyStr = Field(description="预算预留与核算身份。")
    cache_namespace: NonEmptyStr = Field(description="按用途、患者、条件、重复隔离的缓存命名空间。")


class Usage(ContractModel):
    prompt_tokens: int | None = Field(ge=0, description="供应商报告的输入token；未知为null。")
    completion_tokens: int | None = Field(ge=0, description="供应商报告的输出token；未知为null。")
    total_tokens: int | None = Field(ge=0, description="供应商报告的总token；未知为null。")
    status: Literal["REPORTED", "UNKNOWN"] = Field(description="usage是否实际获得；未知不得写0。")


class HTTPAttempt(ContractModel):
    attempt: int = Field(ge=1, description="Gateway统一管理的HTTP尝试序号。")
    status: Literal["SUCCESS", "FAILED", "OUTCOME_UNKNOWN"] = Field(description="该次外部调用观察结果。")
    reason_code: NonEmptyStr | None = Field(description="脱敏错误分类；成功为null。")
    http_status: int | None = Field(default=None, ge=100, le=599, description="实际HTTP状态；未获得为null。")


class ModelCallResult(ContractModel):
    request_id: NonEmptyStr = Field(description="对应ModelRequest身份。")
    invocation_id: NonEmptyStr = Field(description="调用回执身份。")
    request_sha256: Sha256 = Field(description="准确请求规范hash。")
    status: Literal["SUCCESS", "TOOL_CALLS", "REFUSED", "FAILED", "PARSE_ERROR", "PROVIDER_ERROR", "BUDGET_EXHAUSTED", "EXTERNAL_OUTCOME_UNKNOWN"] = Field(description="技术调用结果。")
    raw_content: str | None = Field(description="供应商可见原始输出；无输出为null。")
    raw_content_sha256: Sha256 | None = Field(description="原始输出UTF-8字节hash；无输出为null。")
    parsed_json: dict[str, Any] | None = Field(description="严格JSON解析结果；不是对象或失败为null。")
    tool_calls: tuple[FunctionToolCall, ...] = Field(default=(), exclude_if=lambda calls: not calls,
        description="模型返回的原始函数调用；任何本地执行需另行核验。")
    refusal: NonEmptyStr | None = Field(description="供应商拒绝原因；无拒绝为null。")
    finish_reason: NonEmptyStr | None = Field(description="供应商完成原因；未知为null。")
    provider_request_id: NonEmptyStr | None = Field(description="供应商请求ID；未提供为null。")
    usage: Usage = Field(description="实际usage或显式未知。")
    attempts: tuple[HTTPAttempt, ...] = Field(description="全部实际HTTP尝试，与预算账一致。")
    error_code: NonEmptyStr | None = Field(description="脱敏技术错误码；成功为null。")
    cache_hit: bool = Field(default=False, description="是否复用同一运行、同一精确请求的已封存结果。")
    provider_invocation_occurred: bool = Field(default=True, description="本次返回是否伴随新的供应商调用；缓存命中为false。")
    response_mode: Literal["TEXT"] | None = Field(default=None, exclude_if=lambda mode: mode is None,
        description="仅标记预登记的自然文本请求；既有结构化回执继续按JSON校验。")

    @model_validator(mode="after")
    def consistent_payload(self):
        if self.status == "SUCCESS":
            if self.response_mode == "TEXT":
                if not self.raw_content or not self.raw_content.strip() or self.parsed_json is not None:
                    raise ValueError("TEXT success requires nonempty unmodified text")
            elif self.raw_content is None or self.parsed_json is None:
                raise ValueError("JSON success requires raw content and parsed object")
        if self.status == "TOOL_CALLS" and (not self.tool_calls or self.parsed_json is not None):
            raise ValueError("TOOL_CALLS requires calls and no final JSON result")
        if self.status == "EXTERNAL_OUTCOME_UNKNOWN" and self.usage.status != "UNKNOWN":
            raise ValueError("Unknown external outcome cannot assert usage")
        return self
