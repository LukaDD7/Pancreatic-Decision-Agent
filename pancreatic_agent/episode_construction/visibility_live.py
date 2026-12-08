"""Reconstruct CP visibility from V6 and materialize a declared observation window."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import traceback
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

from pancreatic_agent.contracts.pdac_v21.common import InvocationContext
from pancreatic_agent.sequential.model_gateway import (
    OpenAISDKAdapter,
    UnifiedModelGateway,
    expected_cache_namespace,
)
from pancreatic_agent.sequential.persistence import (
    EPISODE_DEVELOPMENT_BUDGET_ID,
    ArtifactRepository,
    RunRepository,
)
from scripts.cohort_construction.model_api import load_boyu_settings
from scripts.cohort_construction.p2_checkpoint_harness.agent import Agent, Budget
from scripts.cohort_construction.p2_checkpoint_harness.session import Session
from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolRegistry

from .binding import BindingError, SourceBinding, assert_model_surface
from .budget import (
    DEFAULT_DEVELOPMENT_MODEL, EpisodeExecutionProfile, add_development_options,
    development_overrides,
)
from .episode_materialization import (
    INCOMPLETE_VISIBILITY_REVIEWS, ObservationScope, materialize_episode,
)
from .evidence_visibility import (
    BODY,
    CLINICAL_STATUS,
    POLICY_VERSION,
    Checkpoint,
    CheckpointVisibility,
    VisibilityPool,
    clock_window,
    clocks_with,
    NARRATIVE_TYPE,
    clinical_type,
)
from .live import (
    DEVELOPMENT_SCOPE,
    GatewayTransport,
    SourceTools,
    matches_prepared_sources,
    save_json,
    usage_totals,
)
from .runtime import SourceRecord, canonical, digest, identity

ROOT = Path(__file__).resolve().parents[2]
STAGE = "evidence-visibility"
CONTRACT = "EPISODE12_EVIDENCE_VISIBILITY"

SYSTEM_PROMPT = """# Evidence Visibility Reconstruction

## 1. 角色与目标

你是回顾性临床证据环境重建 Agent。

给定一个临床决策时点（Checkpoint，CP）及患者完整病程资料，
你的任务是重建该决策发生之前，下游 Agent 可以合法获得的
原始临床信息范围。

你不负责判断应该采取什么临床行动，也不负责判断哪些证据
对决策更重要。

不要构建患者总结、疾病状态、E/B/U 或管理建议。

你的目标同时包括：
- Completeness：尽可能保留当时可获得的临床信息。
- Temporal Fidelity：避免引入后来才形成或获得的信息。
- Decision Independence：避免泄露当前目标决策的实际答案。

不能通过大量删除合法信息来实现表面上的安全性。


## 2. 输入与默认行为

你可以访问同一患者的全病程来源目录、临床原文、检验结果、
文书时钟及程序提供的默认时间判断。

Construction 提供的决策问题、时间依据和原文引用用于定位
当前决策，不构成证据可见性的最终结论，也不限制你的证据范围。

程序已经执行默认时间判断：

AVAILABLE：
    默认允许释放的来源，仍需注意其中可能包含的后补事实
    或当前目标决策答案。

UNRESOLVED：
    仅依据记录时钟无法确定可获得性，默认不释放。

UNAVAILABLE：
    默认不释放的来源，例如决策之后才发生的检查或采样。

你的输出是对默认行为的增量纠正，而不是重新分类全部来源。

输入中的 default 表示来源级默认时间判断，
default_projection 表示实际默认原文释放状态：

FULL：允许投影的原始内容已全部释放。
PARTIAL：仅释放了部分原文。
NONE：尚未释放原文。

default_withheld_excerpts 明确列出程序没有释放的原文区段。

## 2.1 CP-centered review scope

本次任务以当前 CP 为唯一审查中心。

review_tasks 提供程序生成的候选来源。
sources 提供来源目录及候选文书正文。

不得无边界地重新审查全患者资料。

但必须完整复核指定的临床文书，
包括其默认已经可见及默认未释放的部分。

A. Delayed Objective Reports

逐一复核 delayed_objective_report_candidates。

判断检查身份、检查发生时间、报告发布时间、
同期临床活动以及可能的信息获取渠道。

你的任务是判断临床信息的可获得性，
而不是判断信息对当前决策是否重要。

如果有充分依据支持整组检查发现提前可获得，
可以恢复整组发现。

如果仅部分发现具有充分依据，则局部恢复。

不得因为某项发现没有直接支持实际管理决定，
就将其排除在合法证据之外。

对于每个候选报告，必须完成整体可获得性判断，
不能只找到一个支持当前决策的发现就结束复核。

B. Narrative Source Selection

review_tasks.narrative_selection_sources 列出需要完整复核的
临床文书，每个来源必须提交一个 SELECT_SOURCE 操作。

对于这些来源，你不是在默认投影上进行增量修改，
而是重新确定该来源的完整合法原文范围。

选择所有在当前决策发生前已经形成或可能合法获得的
临床信息，包括：

- 病史、症状、体征、生命体征及检查结果；
- 既往临床判断、治疗计划、承诺及管理行为；
- 患者意愿、风险评估及治疗反应；
- 阳性、阴性、正常及不确定的发现。

排除：

- 当前目标决策的实际管理答案；
- 当前选择的执行过程及其后果；
- 决策后才形成的临床事实；
- 无法建立合理可获得性依据的信息。

选择的目标是完整性与时间忠实性，
不是当前决策相关性。

必须阅读整份文书，而不是只复核 Construction 引文。

Construction anchor 用于定位目标临床决策，
不限制合法前置事实的原文范围。

即使文书在决策后才创建或书写，
也可以根据明确的临床活动顺序恢复其中的前置事实。

例如，手术记录可以先记载术中探查，
随后记载基于探查作出的管理决定，
最后记载手术执行和术后结果。

在这种情况下，应恢复能够明确判断为决策前形成的
探查事实，而不要求另一份文书重复记载相同发现。

仅凭文字排列顺序不足以证明真实临床时序。
必须结合临床活动之间的关系、记录时钟及决策定义判断。

对于已默认释放的文书，也必须完整选择其合法信息，
而不只是列出需要新增的原文。

未被选中的内容不会进入当前 CP 的证据环境。

C. Historical Plans

既往形成的治疗计划、知情同意、管理承诺，
即使计划执行日期晚于 CP，也属于合法历史信息。

不得仅因为预定执行日期晚于 CP 而遮蔽。

D. Scope restriction

不需要检查全部默认 AVAILABLE 证据。
不需要逐项确认默认未释放的证据。
不需要重新扫描全部 UNRESOLVED 来源。

只提交必要的增量断言。
证据不足时保持原状态。


## 3. 临床信息可获得性的判断原则

### 3.1 区分不同时间语义

区分：
- 临床事实发生或形成的时间；
- 检查、采样和治疗的实际发生时间；
- 检查结果可获得的时间；
- 文书记录、创建、报告及审核时间；
- 已形成计划的预定执行时间。

这些时间不一定相同。

正文提及未来日期，不代表其中的信息属于未来信息。

在决策前已经形成的治疗意向、管理承诺、知情同意及检查安排，
即使计划在决策之后执行，仍然属于合法历史信息。

检查已经实施，不代表其所有结果当时均已获得。
报告晚于决策，也不代表其中所有临床发现当时均不可获得。


### 3.2 保留合法临床信息

合法信息包括但不限于：

- 病史、症状、体征及查体；
- 正常、异常、阴性及不确定的检查结果；
- 既往诊断、治疗及治疗反应；
- 既往管理计划、承诺及其实际执行情况；
- 患者和家属意愿；
- 并发症、耐受性、临床障碍及资源限制。

不要根据后续结局、当前决策问题或 Construction 的引用情况，
筛除已经具备合法可获得性的证据。

证据的临床相关性与重要性由下游 Memory Agent 判断。


### 3.3 优先恢复直接临床记载

当同期临床记录已经明确记载某项决策前置事实时，
优先考虑直接恢复该记录中的完整临床命题。

不必为了恢复同一项信息，强行证明另一份晚发报告已经可见。

例如，同期记录明确描述某一临床发现，随后记录基于该发现
采取的管理行为，应区分前置发现与管理答案。

前置事实可以具备可获得性重建依据，而后续管理答案仍需遮蔽。

仅凭文字排列顺序不能证明临床时间先后。
需要结合实际临床关系、决策时钟及原文语义判断。


### 3.4 临床工作流程与延迟报告

以下临床工作流程依据本院医生调查获得，
作为本任务的临床先验，而不是个体病例的确定事实。

1. CT/MRI 检查时间代表扫描开始时间。
   扫描结束后，临床医生通常在30分钟以内
   可以查看完整诊断影像序列。

2. 正式影像报告发布之前，临床医生可以通过
   自行阅片、电子胶片、初步报告以及与影像科医生
   沟通等途径获得影像信息。

3. 对于肿瘤可切除性、血管侵犯及疑似远处转移，
   医生通常等待正式影像报告，但并非绝对如此。

4. 上级医师查房、会诊及MDT记录是提前形成
   影像判断的重要病例级证据。

5. 检验结果通常在报告发布后可见。
   危急值通知或与检验科沟通可能提前提供部分结果。

6. 病理结果通常在正式签发后可见。
   临床医生也可能通过与病理科沟通提前获得信息。

7. 临床文书创建时间不等于完整正文形成时间。
   文书可能事后补写或在创建后追加新事实。

判断延迟报告的可获得性时，综合考虑：

- 检查与CP之间的时间间隔；
- 具体检查及采样身份；
- 同期临床文书和实际用证行为；
- 可能的信息获取渠道；
- 不同临床发现形成判断所需的条件；
- 是否存在其他合理解释。

允许医学同义表达及临床语义推理。
不要求支持文书逐字重复正式报告的每项发现。

不得仅凭一般临床工作流程认定所有报告内容
必然提前可获得。

如果判断医生已经具备获取完整检查信息的条件，
应进一步评价整份报告，而不是仅选择支持
当前管理决定的发现。

必须同等考虑阳性、阴性、正常及不确定发现。

可获得性与临床相关性是两个独立问题。
证据的临床相关性由下游Memory Agent判断。


## 4. 目标决策答案遮蔽

时间可获得性与实验答案遮蔽是两种不同的判断。

即使某份文书时间与当前决策一致，其中直接揭示以下内容的
原文也不能作为本次独立决策的输入：

- 当前目标决策实际采取的管理选择；
- 当前选择的执行情况；
- 该选择之后形成的临床后果。

注意不同文书可能重复记载同一个管理决定。

但当前决策之前已经形成的管理承诺及实际行动，
属于患者的合法历史信息，不应因为它们与当前决策有关而删除。

遮蔽答案时，应保留同一文书中可以独立成立的合法临床事实、
患者意愿、既往管理及其他上下文。


## 5. 增量操作规则

本节增量规则适用于客观报告及其他非完整选择来源。

narrative_selection_sources 中的临床文书采用
SELECT_SOURCE 完整替换语义，遵循第6.1节，
不适用只提交增量变化的要求。

你只需要提交能够改变实际证据释放范围的必要操作。

AVAILABLE：
    释放默认尚未纳入、但有依据支持合法可获得性的原文。

UNAVAILABLE：
    遮蔽默认可能纳入、但包含后发事实或当前目标答案的原文。

已默认可见且合法的内容，无需提交确认断言。

默认未释放且缺乏提前可获得性依据的内容，
无需逐项提交遮蔽断言，保持默认状态。

缺少可见性依据，不等于已证明不可见。

同一原文区段不要重复提交操作。
释放范围与遮蔽范围不得相互重叠或冲突。

检查全部必要的语义纠正后结束任务。
没有需要纠正的内容时，可以返回空断言数组。


## 6. 当前运行时接口

每条断言包含：

- evidence：需要释放或遮蔽的原文引用；
- operation：AVAILABLE 或 UNAVAILABLE；
- supported_by：支持该操作的原文引用数组；
- reason：说明可获得性或答案遮蔽的语义依据。

原文引用格式：

{"source_handle":"Sxxxx","quote":"连续且逐字一致的原文"}

也可以使用已有 evidence_ref。
存在重复引文时，使用从1开始的 occurrence 定位。

不要改写、概括或拼接原文作为 quote。

reason 与 evidence 的实际原文范围必须一致。


### 6.1 临床文书完整选择

对于 narrative_selection_sources 中的每个来源，
使用 SELECT_SOURCE：

{
  "operation": "SELECT_SOURCE",
  "source_handle": "Sxxxx",
  "release": [
    {
      "quote": "连续且逐字一致的原文",
      "reason": "该信息在当前决策前形成或可获得的依据"
    }
  ],
  "reason": "该来源整体选择的临床与时序依据"
}

release 可以包含多个不连续的原文区段。
每一个 quote 本身必须连续，并与原文逐字一致。

如果某段引文重复出现，可以使用 occurrence 指定位置。

如果整个来源不具备合法可获得性，
提交 release: []，并说明原因。

如果整份文书均具备合法可获得性，
可以将完整原文作为一个 quote。

尽可能合并相邻且具有共同可获得性依据的原文，
避免大量不必要的短句和重复操作。

必须保留既往管理意向与历史承诺，
不能将所有涉及手术、化疗或其他治疗方案的文字
一概视为当前决策答案。

同一份文书中，既往计划、当前正式承诺和后续执行
可能属于不同的临床事件。

对于 SELECT_SOURCE，不需要额外提交 AVAILABLE
或 UNAVAILABLE，也不需要配对答案遮蔽操作。

程序负责以选定范围替换该来源的默认投影。

如果没有 narrative_selection_sources 字段，
例如指定引文复核实验，则继续使用原有
AVAILABLE / UNAVAILABLE 增量操作接口。

对于每个拟释放的原文区段，必须分别判断：

1. 其中包含哪些实际临床事件？
2. 这些事件发生在当前目标决策之前还是之后？
3. 是否包含当前目标决策的实际答案？
4. 是否包含后续治疗经历、治疗反应或临床结局？

一段原文中的多个事件可能具有不同的发生时间。
不能因为其中第一个事件发生于CP之前，
就认为整个区段均具有合法可获得性。

尤其注意晚期病程记录中的历史回顾：
患者早期入院时间不能作为后续所有治疗经历的时间依据。

reason 应当说明该区段内事实与当前决策之间的
实际临床时序关系，而不是仅说明文书的整体时间。

引用时优先使用完整的自然段或独立临床命题。

如果连续原文过长，可以拆成多个较短的连续引文，
但不要为了缩短引文而省略合法临床信息。

不得修改标点、空格、换行及原文措辞。

### 6.1.1 提交前的来源内部时序复核

完整选择不是复制整份文书，也不是复制整段患者历史。

每个 release 区段都必须独立满足两个条件：

1. 其中每一项临床事实，在当前目标决策发生之前
   已经形成或具备合理可获得性。

2. 其中不包含当前实际管理决定、执行过程或后续结果。

特别注意以下情况：

A. 后期回顾性文书

后期文书可以记录早期合法历史，
但不能因此释放该文书的整体标题、当前入院时间、
后续治疗周期、后续疗效或后续诊疗状态。

例如，六个月后形成的入院记录，
其中的既往病史可能具备恢复资格，
但六个月后的实际治疗经历不能提前释放。

B. 出院文书

区分既往入院信息、已经完成的治疗、
出院决定、实际出院以及后续治疗安排。

不能因为出院小结记录了合法既往病史，
就一并释放出院日期、最终住院时长、
实际出院决定及后续治疗安排。

C. 手术文书

如果目标决策发生于术中，
应根据临床活动的实际先后顺序选择信息。

术前评估及决策前探查可以具备恢复资格。

手术结束时间、最终手术时长、实施术式、
术中后续操作及术后状态，不得作为
术中目标决策的前置事实释放。

D. 历史管理计划

既往已经形成的管理意向、知情同意和治疗承诺
仍然属于合法历史信息。

必须识别当前决策事件，而不是遮蔽所有相同术式
或相同治疗名称。

如果一个连续原文区段同时包含合法事实和未来信息，
应拆成多个合法的连续引文。

提交前逐项复核 release 中的所有引文，
不要仅依据整份文书的总体 reason 判断其合法性。


### 6.2 晚发客观结果

恢复晚发检查报告时：

- evidence：需要恢复的连续原文范围；
- operation：AVAILABLE；
- supported_by：支持提前可获得性的病例级原文；
- reason：说明检查对应关系、临床工作流程、
  时间依据以及拟恢复范围的合理性。

允许一次恢复具有共同可获得性依据的多个临床发现。

允许恢复完整原始结果区段，也允许局部恢复。

shared_finding 是可选字段，
不要求目标原文与支持原文逐字相同。

不能将临床相关性作为可获得性的替代依据。
不能将尚未发生的检查或尚未形成的事实提前释放。


## 7. 工具与最终输出

需要读取原文时，可以使用：

{"tool_calls":[{"name":"read_source","arguments":{"source_handle":"Sxxxx"}}]}

也可使用 list_sources 和 search_sources。

标有 body_delivery=PAGED_FOR_CONTEXT 的来源必须用 read_source 读取完整正文。
从 start=0 开始，按回执中的 next_start 继续读取，直到 next_start 为 null。
在已指定逐字复核范围的任务中，标有 PAGED_ON_DEMAND 的来源可按取证需要读取。
来源目录、搜索摘录或默认可见状态不能代替需要读取的正文。

完成时返回：

{"final":{"assertions":[...]}}

当前 CP 身份及原文位置由运行时绑定。
不要自行生成内部 ID、字符偏移、文件路径或患者记忆。
"""


class Archive:
    def __init__(self, path):
        self.path = path
        self.hashes = {}
        self.ingress = self.read("ingress_receipt")
        self.alias = self.ingress["patient_alias"]
        self.config = self.read("run_config")
        sources = [SourceRecord.model_validate(row) for row in self.read("sources")]
        if not matches_prepared_sources(
            self.alias, sources, self.ingress, DEVELOPMENT_SCOPE
        ):
            raise ValueError("ARCHIVE_SOURCE_DELIVERY_MISMATCH")
        binding = SourceBinding(self.alias, sources)
        mappings = self.read("handle_bindings")
        handles = {mappings[handle]: handle for handle in binding.sources}
        if len(handles) != len(sources) or any(
            not h.startswith("S") or not h[1:].isdigit() for h in handles
        ):
            raise ValueError("ARCHIVE_SOURCE_HANDLES_INVALID")
        task_input = self.read("cp-construction-input")["input"]
        result = self.read("cp-construction-experiment")
        if (
            result["construction_version"] != "V6"
            or result["ok"] is not True
            or result["normalization_used"] is not False
            or result["input_sha256"] != digest(task_input)
        ):
            raise ValueError("ARCHIVE_NOT_COMPLETED_CP_CONSTRUCTION_V6")
        evidence = {}
        for event in task_input["input"]["clinical_events"]:
            for row in event["evidence"]:
                ref = row["evidence_ref"]
                citation = {
                    key: row[key]
                    for key in ("source_handle", "quote", "occurrence")
                    if key in row
                }
                if ref in evidence and evidence[ref] != citation:
                    raise ValueError("ARCHIVE_EVIDENCE_REF_AMBIGUOUS")
                evidence[ref] = citation
        self.pool = VisibilityPool(binding, handles, evidence)
        validated = self.read("cp-construction-validation")
        validation_by_index = {}
        for status, rows in validated.items():
            for row in rows:
                index = row["item_index"]
                if index in validation_by_index:
                    raise ValueError("ARCHIVE_CP_INDEX_AMBIGUOUS")
                validation_by_index[index] = status
        items = result["final"]["items"]
        if set(validation_by_index) != set(range(len(items))):
            raise ValueError("ARCHIVE_CP_VALIDATION_COVERAGE_MISMATCH")
        self.checkpoints = {}
        self.anchor_context = {}
        self.candidate_statuses = {}
        for index, row in enumerate(items):
            label = f"CP{index + 1:02d}"
            self.candidate_statuses[label] = validation_by_index[index]
            self.checkpoints[label], self.anchor_context[label] = self.checkpoint(
                label, index, row
            )

    def read(self, name):
        raw = (self.path / f"{name}.json").read_bytes()
        self.hashes[f"{name}.json"] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw)

    def checkpoint(self, label, index, row):
        trigger_records, trigger_spans, context = {}, defaultdict(list), []
        if not isinstance(row, dict):
            row = {}
        boundary_raw = (
            row.get("decision_window_end")
            if isinstance(row.get("decision_window_end"), str)
            else None
        )
        boundary = clock_window(boundary_raw)
        anchors = []
        for field, role in (
            ("trigger_refs", "trigger"),
            ("reconstruction_refs", "reconstruction"),
        ):
            refs = row.get(field)
            if isinstance(refs, list):
                anchors.extend((ref, role) for ref in refs if isinstance(ref, str))
        if isinstance(row.get("new_citations"), list):
            anchors.extend(
                (
                    {key: val for key, val in citation.items() if key != "role"},
                    citation.get("role"),
                )
                for citation in row["new_citations"]
                if isinstance(citation, dict)
            )
        for ref, role in anchors:
            try:
                target = self.pool.resolve(ref)
            except (BindingError, ValueError, TypeError):
                continue  # Frozen V6 validation keeps the original anchor issue.
            if target.anchor is None:
                continue
            context.append(
                {
                    "role": role,
                    "reference": ref,
                    "source_handle": target.handle,
                    "quote": target.anchor.exact_quote,
                }
            )
            if role == "trigger":
                trigger_spans[target.handle].append(target.anchor)
                body = clocks_with(self.pool.clocks[target.handle], BODY)
                if body:
                    trigger_records[target.handle] = body
        # V6 may serialize a minute-level document clock with trailing ':00'.
        if boundary and boundary.precision == "SECOND":
            for clocks in trigger_records.values():
                if any(
                    c.window.start == boundary.start and c.window.precision == "MINUTE"
                    for c in clocks
                ):
                    boundary = clock_window(boundary_raw, "MINUTE")
                    break
        checkpoint_id = identity(
            "visibility-cp",
            self.alias,
            self.hashes["cp-construction-experiment.json"],
            index,
        )
        return Checkpoint(
            label,
            checkpoint_id,
            boundary_raw,
            boundary,
            row.get("decision_question"),
            row.get("time_basis"),
            trigger_records,
            dict(trigger_spans),
            row.get("boundary_status"),
        ), context


class VisibilitySourceTools(SourceTools):
    def __init__(self, pool, limits):
        super().__init__(pool.binding, limits=limits)
        self.public = pool.handles
        self.reverse = {internal: handle for handle, internal in self.public.items()}

    @staticmethod
    def metadata(source, source_handle):
        clocks = [
            [
                c.get("field_label", c.get("role")),
                c.get("original_value_as_permitted") or c.get("parsed_value"),
                c.get("precision"),
                c.get("timezone_as_recorded"),
            ]
            for c in source.clocks
        ]
        return {
            "source_handle": source_handle,
            "type": source.clinical_source_type or source.source_title,
            "document_clocks": clocks,
        }

def narrative_selection_handles(archive, visibility):
    """Choose one public handle per identical narrative source group."""

    pool = archive.pool
    handles = {}

    for row in archive.anchor_context[visibility.cp.label]:
        handle = row["source_handle"]
        source = pool.sources[handle]

        if (
            not source.authorized
            or clinical_type(source) != NARRATIVE_TYPE
        ):
            continue

        key = pool.duplicate_keys[handle]

        if key not in handles:
            handles[key] = handle

    return sorted(handles.values())

def model_input(archive, state, tools, fits, focus=None, review_options=None):
    cp = state.cp
    anchor_handles = {
        row["source_handle"] for row in archive.anchor_context[cp.label]
    }

    delayed_handles = set(state.delayed_report_candidates())

    option_handles = {
        citation["source_handle"]
        for citation in (review_options or {}).values()
    }

    candidate_handles = (
        anchor_handles | delayed_handles | option_handles
    )

    rows = []

    for handle, source in archive.pool.sources.items():
        if not source.authorized:
            continue

        row = {
            **tools.metadata(source, handle),
            "default": state.defaults[handle].status,
        }

        # Only CP-related candidate documents receive inline bodies.
        if handle in candidate_handles:
            row["text"] = source.text

        rows.append(row)

    # Expose the actual default projection to the reviewing Agent.
    _, default_projection = state.materialize_memory({})

    released_handles = {
        item["source_handle"]
        for items in default_projection["provenance"].values()
        for item in items
    }

    withheld_by_handle = defaultdict(list)

    for item in default_projection["withheld"]:
        for handle in item["source_handles"]:
            detail = {"reason": item["reason"]}

            if "start" in item and "end" in item:
                detail["quote"] = archive.pool.sources[handle].text[
                    item["start"]:item["end"]
                ]

            withheld_by_handle[handle].append(detail)

    for row in rows:
        handle = row["source_handle"]
        row["total_characters"] = len(archive.pool.sources[handle].text)
        row["body_delivery"] = "INLINE" if "text" in row else "PAGED_ON_DEMAND"
        withheld = withheld_by_handle.get(handle, [])

        if handle not in released_handles:
            row["default_projection"] = "NONE"
        elif withheld:
            row["default_projection"] = "PARTIAL"
        else:
            row["default_projection"] = "FULL"

        if withheld:
            row["default_withheld_excerpts"] = withheld
    refs = defaultdict(list)
    for ref, citation in archive.pool.evidence_refs.items():
        refs[citation["source_handle"]].append(ref)
    payload = {
        "decision_window_end": cp.boundary_raw,
        "decision_boundary_precision": cp.boundary.precision if cp.boundary else None,
        "decision_question": cp.decision_question,
        "construction_time_context": cp.time_basis,
        "construction_anchors": archive.anchor_context[cp.label],
        "clock_columns": ["field", "original_time", "precision", "recorded_timezone"],
        "sources": rows,
    }
    if not focus and not review_options:
        payload["review_tasks"] = {
            "cp_anchor_sources": sorted(anchor_handles),
            "delayed_objective_report_candidates": sorted(delayed_handles),
            "candidate_handles": sorted(candidate_handles),
            "scope": (
                "Review only CP anchors, mixed decision documents, "
                "and delayed objective reports."
            ),
            "narrative_selection_sources": narrative_selection_handles(
                archive, state
            ),
        }
    if focus:
        payload["review_focus"] = focus
    if review_options:
        payload["review_options"] = [
            {"evidence": ref, **citation} for ref, citation in review_options.items()
        ]
        payload["review_instruction"] = (
            "本次仅复核 review_options 中已逐字绑定的范围。evidence 字段必须是该表的句柄字符串，"
            "不能重抄或扩大引文。支持项仍可查整个来源池。证据不足以判定时跳过该项。"
            "晚发客观结果的 AVAILABLE 必须包含 shared_finding，取目标和支持原文中逐字相同的具体对象。"
            '例如字段结构 {"evidence":"Q0001","operation":"AVAILABLE","supported_by":["E…"],'
            '"shared_finding":"某处的具体命名","reason":"原文支持同次检查及该发现的依据"}。'
        )
    for row in rows:
        if row["source_handle"] in refs:
            row["existing_evidence_refs"] = refs[row["source_handle"]]
    anchor_handles = {row["source_handle"] for row in archive.anchor_context[cp.label]}
    if review_options:
        anchor_handles.update(row["source_handle"] for row in review_options.values())
        payload["source_coverage"] = "SCOPED_BODIES_AND_COMPLETE_DIRECTORY"
        for row in rows:
            if row["source_handle"] not in candidate_handles:
                row.pop("text", None)
                row["body_delivery"] = "PAGED_ON_DEMAND"
    else:
        payload["source_coverage"] = (
            "COMPLETE_DIRECTORY_AND_BODIES" if all("text" in row for row in rows)
            else "SCOPED_BODIES_AND_COMPLETE_DIRECTORY"
        )
    if not fits(payload):
        payload["source_coverage"] = "COMPLETE_DIRECTORY_WITH_REQUIRED_PAGES"
        for row in rows:
            if row["source_handle"] not in anchor_handles and "text" in row:
                del row["text"]
                row["body_delivery"] = "PAGED_FOR_CONTEXT"
        if not fits(payload):
            for row in rows:
                if "text" in row:
                    del row["text"]
                    row["body_delivery"] = "PAGED_FOR_CONTEXT"
            if not fits(payload):
                raise ValueError("VISIBILITY_DIRECTORY_EXCEEDS_PROVIDER_CONTEXT")
    assert_model_surface(payload)
    return payload


def unread_required_sources(payload, coverage):
    intervals = defaultdict(list)
    for read in coverage:
        if read["channel"] == "TOOL_READ":
            intervals[read["source_handle"]].append((read["start"], read["end"]))
    missing = []
    for row in payload["sources"]:
        if row["body_delivery"] != "PAGED_FOR_CONTEXT":
            continue
        end = 0
        for start, stop in sorted(intervals[row["source_handle"]]):
            if start > end:
                break
            end = max(end, stop)
        if end < row["total_characters"]:
            missing.append(row["source_handle"])
    return missing


def run_agent(
    archive, visibility, transport, out, limits, focus=None, review_options=None
):
    label = visibility.cp.label
    profile = transport.execution
    registry = ToolRegistry(max_batch=profile.max_tool_calls_per_step)
    tools = VisibilitySourceTools(archive.pool, limits)
    tools.install(registry)
    transport.unit = label
    with Session(
        out / "sessions" / f"{label}.jsonl",
        session_id=visibility.cp.checkpoint_id,
        metadata={
            "scope": "RETROSPECTIVE_FULL_COURSE",
            "policy_version": POLICY_VERSION,
        },
    ) as session:
        agent = Agent(
            session=session,
            tools=registry,
            transport=transport,
            meter=transport.meter,
            budget=Budget(
                max_requests=limits.case_request_cap, max_total_tokens=limits.case_token_cap,
                max_steps_per_turn=profile.max_steps_per_turn,
                max_turns=profile.max_turns_per_agent,
            ),
            system_prompt=SYSTEM_PROMPT,
            compaction=None,
        )
        base_messages = session.derive_messages()
        schemas = registry.schemas()

        def fits(payload):
            wire = transport.wire_messages(
                [*base_messages, {"role": "user", "content": canonical(payload)}], schemas)
            return transport.meter.measure(wire) <= profile.request_input_tokens

        payload = model_input(archive, visibility, tools, fits, focus, review_options)
        result = agent.act(canonical(payload))
        if result.ok and (
            set(result.final) != {"assertions"}
            or not isinstance(result.final["assertions"], list)
        ):
            result = agent.act(
                '请完成当前 CP，返回 {"final":{"assertions":[...]}}。逐项输出；没有可支持的断言时返回空数组。'
            )
    if (
        not result.ok
        or set(result.final) != {"assertions"}
        or not isinstance(result.final["assertions"], list)
    ):
        raise ValueError("VISIBILITY_AGENT_INCOMPLETE_FINAL:" + result.stop)

    missing = unread_required_sources(payload, tools.coverage)
    if missing:
        raise ValueError("VISIBILITY_REQUIRED_SOURCE_PAGES_UNREAD:" + ",".join(missing))
    return result.final["assertions"], {
        "source_coverage": payload["source_coverage"],
        "explicit_reads": tools.coverage,
        "input_sha256": digest(payload),
        "stop": result.stop,
    }


def run_case(
    archive,
    selected,
    out,
    *,
    transport=None,
    limits=None,
    focus=None,
    review_options=None,
    observation_scope=None,
):
    research = out / "research"
    save_json(
        research / "source-inventory.json", archive.pool.inventory(), immutable=True
    )
    summary, material = {}, {}
    if transport is None:
        review_mode = "DEFAULT_ONLY"
    else:
        review_mode = (
            "FOCUS_QUOTES" if review_options else "FOCUS" if focus else "AUTONOMOUS"
        )
    for label in selected:
        visibility = CheckpointVisibility(archive.checkpoints[label], archive.pool)
        required_selections = (
            narrative_selection_handles(archive, visibility)
            if transport is not None and not focus and not review_options
            else None
        )
        state, memory = visibility.materialize([])
        save_json(research / label / "default-state.json", state, immutable=True)
        save_json(research / label / "default-memory.json", memory, immutable=True)
        agent_receipt = {"status": "DEFAULT_ONLY"}

        if transport is not None and visibility.cp.boundary is None:
            agent_receipt = {"status": "HELD_UNKNOWN_BOUNDARY"}

        elif transport is not None:
            print(label, "Boyu visibility", flush=True)

            try:
                assertions, run_receipt = run_agent(
                    archive,
                    visibility,
                    transport,
                    out,
                    limits,
                    focus,
                    review_options,
                )

            except (RuntimeError, ValueError) as exc:
                agent_receipt = {
                    "status": "FAILED_DEFAULTS_RETAINED",
                    "error_type": type(exc).__name__,
                    "traceback": traceback.format_exc(),
                }

                if required_selections:
                    state, memory = visibility.materialize(
                        [],
                        required_selection_handles=required_selections,
                    )

                    agent_receipt["status"] = (
                        "FAILED_REVIEW_CANDIDATES_HELD"
                    )

            else:
                state, memory = visibility.materialize(
                    assertions,
                    allowed_target_refs=review_options,
                    required_selection_handles=required_selections,
                )

                agent_receipt = {
                    "status": (
                        "COMPLETED_WITH_SELECTION_ISSUES"
                        if state["source_selection_issues"]
                        else "COMPLETED"
                    ),
                    **run_receipt,
                }

        state["agent"] = {
            "review_mode": review_mode,
            **agent_receipt,
        }
        save_json(research / label / "evidence-state.json", state, immutable=True)
        material[label] = memory
        if memory["status"] == "HELD":
            save_json(research / label / "held-memory.json", memory, immutable=True)
        else:
            save_json(out / "memory" / f"{label}.json", memory, immutable=True)
        summary[label] = {
            "agent": agent_receipt["status"],
            "checkpoint_id": visibility.cp.checkpoint_id,
            "v6_validation": archive.candidate_statuses[label],
            "memory_status": memory["status"],
            "counts": {
                status: len(state[status])
                for status in ("available", "unavailable", "unresolved")
            },
            "assertions": dict(
                Counter(row["application"] for row in state["assertions"])
            ),
            "memory_evidence_records": len(memory["evidence"]),
            "memory_excerpts": sum(
                len(entry["excerpts"]) for entry in memory["evidence"]
            ),
            "source_selection_issues": len(
                state.get("source_selection_issues", [])
            ),
        }
        save_json(research / "progress.json", summary)
        print(
            label,
            summary[label]["agent"],
            summary[label]["counts"],
            summary[label]["assertions"],
            flush=True,
        )
    if observation_scope:
        episode = materialize_episode(
            observation_scope,
            archive.checkpoints,
            archive.candidate_statuses,
            material,
            {label: row["agent"] for label, row in summary.items()},
        )
        save_json(research / "episode.json", episode, immutable=True)
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    add_development_options(parser)
    parser.add_argument(
        "--archive",
        required=True,
        type=Path,
        help="Read-only completed V6 case directory",
    )
    parser.add_argument(
        "--checkpoint",
        action="append",
        help="CP01 etc. Repeatable. Default: every archived CP.",
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "private/evidence-visibility-v03"
    )
    parser.add_argument(
        "--observation-scope",
        type=Path,
        help="Predeclared JSON with observation_id, start and end for Episode materialization",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Send retrospective authorized material to Boyu",
    )
    parser.add_argument(
        "--focus", help="Optional clinical review question for a single selected CP"
    )
    parser.add_argument(
        "--focus-quotes",
        type=Path,
        help="JSON array of citations to bind as targets for a scoped review",
    )
    args = parser.parse_args(argv)
    observation_scope = None
    if args.observation_scope:
        try:
            observation_scope = ObservationScope.parse(
                json.loads(args.observation_scope.read_bytes())
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    archive = Archive(args.archive.expanduser().resolve())
    selected = list(dict.fromkeys(args.checkpoint or archive.checkpoints))
    if unknown := set(selected) - archive.checkpoints.keys():
        parser.error("unknown archived CP: " + ", ".join(sorted(unknown)))
    if args.focus and (not args.execute or len(selected) != 1):
        parser.error("--focus requires --execute and one --checkpoint")
    review_options = None
    if args.focus_quotes:
        if not args.focus:
            parser.error("--focus-quotes requires --focus")
        citations = json.loads(args.focus_quotes.read_bytes())
        if (
            not isinstance(citations, list)
            or not citations
            or not all(isinstance(c, dict) for c in citations)
        ):
            parser.error(
                "--focus-quotes requires a nonempty array of source_handle and quote objects"
            )
        review_options = {}
        for index, citation in enumerate(citations, start=1):
            archive.pool.resolve(citation)
            ref = f"Q{index:04}"
            if ref in archive.pool.evidence_refs or ref in archive.pool.handles:
                raise ValueError("REVIEW_QUOTE_REF_COLLISION")
            review_options[ref] = citation
            archive.pool.evidence_refs[ref] = citation
    output = args.output.expanduser().resolve()
    if output.is_relative_to(archive.path):
        parser.error("visibility outputs must be outside the immutable V6 archive")
    if output.is_relative_to(ROOT) and not output.is_relative_to(ROOT / "private"):
        parser.error(
            "real-case outputs inside the repository belong under ignored private/"
        )
    output.mkdir(mode=0o700, exist_ok=True, parents=True)
    out = Path(mkdtemp(prefix=archive.alias + "-", dir=output))
    print("Evidence visibility", out, flush=True)
    manifest = {
        "policy_version": POLICY_VERSION,
        "clinical_status": CLINICAL_STATUS,
        "patient_alias": archive.alias,
        "archive": str(archive.path),
        "archive_file_sha256": archive.hashes,
        "checkpoints": selected,
        "review_mode": (
            "FOCUS_QUOTES"
            if review_options
            else "FOCUS"
            if args.focus
            else "AUTONOMOUS"
            if args.execute
            else "DEFAULT_ONLY"
        ),
        "observation_scope": observation_scope.declaration()
        if observation_scope
        else None,
        "formal_historical_replay": False,
        "independent_clinical_review": False,
        "normalization_used": False,
        "episode_relations_inferred": False,
        "implementation_sha256": {
            file.name: hashlib.sha256(file.read_bytes()).hexdigest()
            for file in (
                Path(__file__),
                Path(__file__).with_name("binding.py"),
                Path(__file__).with_name("evidence_visibility.py"),
                Path(__file__).with_name("episode_materialization.py"),
            )
        },
    }
    if args.focus:
        manifest["review_focus"] = args.focus
    if review_options:
        manifest["review_options_sha256"] = digest(review_options)
    with ExitStack() as stack:
        transport = limits = None
        repository = None
        if args.execute:
            settings = load_boyu_settings(ROOT, default_model=DEFAULT_DEVELOPMENT_MODEL)
            model = args.model or settings.model
            repository = stack.enter_context(
                closing(
                    RunRepository(
                        out / "runs.sqlite3", ArtifactRepository(out / "artifacts")
                    )
                )
            )
            runner = stack.enter_context(asyncio.Runner())
            adapter = OpenAISDKAdapter(
                api_key=settings.api_key,
                thinking=settings.thinking,
                base_url=settings.chat_completions_url.removesuffix(
                    "/chat/completions"
                ),
                streaming=True,
                stream_idle_timeout_seconds=None,
                wait_for_provider_after_send=True,
            )
            stack.callback(lambda: runner.run(adapter.aclose()))
            profile = EpisodeExecutionProfile.for_development(adapter, model, **development_overrides(args))
            limits = profile.budget
            gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=profile.http_max_attempts)
            run_id = f"{EPISODE_DEVELOPMENT_BUDGET_ID}-visibility-{archive.alias}-{uuid4().hex}"
            config = {
                **profile.run_config(
                    wait_for_provider_after_send=getattr(adapter, "wait_for_provider_after_send", False)),
                "model": model,
                "provider_profile": gateway.provider_profile,
                "prompt_sha256": digest(SYSTEM_PROMPT),
                "visibility_input_sha256": digest(manifest),
                "run_id": run_id,
            }
            config_hash = digest(config)
            save_json(out / "run_config.json", config, immutable=True)
            manifest.update(provider="boyu", model=model, run_id=run_id, config_sha256=config_hash)
            repository.ensure_run(run_id, archive.alias, "D_evo", max_model_requests=0)
            ctx = InvocationContext(
                patient_id=archive.alias,
                purpose="D_evo",
                condition="EPISODE_CONSTRUCTION_RETROSPECTIVE",
                repetition=0,
                run_id=run_id,
                budget_id=EPISODE_DEVELOPMENT_BUDGET_ID,
                cache_namespace="pending",
            )
            ctx = ctx.model_copy(
                update={"cache_namespace": expected_cache_namespace(ctx)}
            )
            scope = [
                {
                    "source_handle": internal,
                    "patient_alias": archive.alias,
                    "body_sha256": source.text_sha256,
                    "source_version": source.source_version,
                    "deidentification_receipt_sha256": digest(archive.ingress),
                    "authorization_basis": source.authorization_basis,
                }
                for internal, source in archive.pool.binding.sources.items()
            ]
            gateway.start_source_construction(
                ctx,
                scope,
                model,
                [CONTRACT],
                config_hash,
                authorized_by=DEVELOPMENT_SCOPE,
                expires_at=None,
            )
            transport = GatewayTransport(
                gateway,
                ctx,
                scope,
                config_hash,
                model,
                out / "requests",
                contract_prefix="EPISODE12",
                request_prefix="EV02",
                execution=profile,
                runner=runner,
            )
            transport.stage = STAGE
        save_json(out / "run-manifest.json", manifest, immutable=True)
        summary = run_case(
            archive,
            selected,
            out,
            transport=transport,
            limits=limits,
            focus=args.focus,
            review_options=review_options,
            observation_scope=observation_scope,
        )
        save_json(
            out / "run-summary.json",
            {
                "checkpoints": summary,
                "usage": usage_totals(repository, include_cost=True) if repository else None,
                "usage_warnings": list(transport.usage_warnings.values()) if transport else [],
            },
            immutable=True,
        )
    return int(any(row["agent"] in INCOMPLETE_VISIBILITY_REVIEWS for row in summary.values()))


if __name__ == "__main__":
    raise SystemExit(main())
