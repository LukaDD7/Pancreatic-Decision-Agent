# Episode Harness 接手复核与工程修复回执

日期：2026-11-29。工作线：`pdac/sequential-decision-agent`，接手基线为 `d98294ce2b9fa06b65c7cad1f652617df9c60cb7`。GitHub 远端分支已独立读取，接手时与本地一致。

继续执行 `docs/episode-harness-implementation-strategy-20261129.md` 所冻结的交付驱动、保留 comparator 的策略。其 SHA256 与冻结记录一致。旧 `docs/pdac-v2.1-development-handoff-20261129/开发方案.md` 和任务清单继续为 `NOT_ADOPTED`。本回执记录接手核验与局部修复，不另建开发策略，不改写 T1～T7 历史回执。

已读取研究方案原件 `/Users/lucachangretta/Downloads/PDAC_研究方案_v2.1_完整讨论版_含研究时间表.docx`，SHA256 为 `f73dbf9ffae483287c9fb01a4fb1beffe67aeaf4834c3be5538f1bb220e7e743`。按原件第9章及第17.6节推进下游实验能力；技术开发与独立审核并行，正式研究资格仍单独控制。

## 接手时实际核验

- 当前主目录是 IPMN 工作树。PDAC 实现、测试及私有回放位于现有 `_wt_pdac_sequential_agent` 工作树。
- 接手基线完整回归为 826 passed、93 subtests passed，与交接中的 315＋511 一致。
- r61 r2 清单中 5,335 个产物的字节数与 SHA256 均匹配；十例聚合复算为 10 Episode、117 CP、71 候选 Transition（66 PASS、5 REVIEW_REQUIRED）、4,665 个候选临床 ΔE。117 CP 均有开发快照，实际 available_at 核验仍为0。
- r19 的65个存储产物文件字节 hash、6个核心 Memory／Decision／转换对象内容 hash，以及4次请求与只读 SQLite 台账均匹配。Usage 复算为 prompt 92,285、completion 8,392、total 100,677；F1 无对齐、F2 仅3组 BEFORE→AFTER，无自配对。
- 使用修复后的入口对 SCALE-05 原 Transition 进行离线预检，重建对象与冻结 r2 一致；前后资料包 hash、2／30 条引文、28 个候选 ΔE 均与 r19 预检一致。未读取凭据或发起新模型调用。

## 已修复的两个工程问题

| 稳定编号 | 实际根因与影响 | 最小修复与验证 |
| --- | --- | --- |
| EH-T6-001 | 后一个 CP 的引文错误使程序先将 KEPT 校正为 MODIFIED。引文修复恢复了与既往完全相同的对象后，程序继续沿用旧标签，误报 `MEMORY_UPDATE_TYPE_DOES_NOT_MATCH_OBJECTS`。 | 引文修复作用于原始模型候选，再根据最终对象重新核对 KEPT／MODIFIED。端到端反例现完成5次合成调用；若还存在临床对象字段变化，仍为 MODIFIED。原始模型输出、严格引文校验和单次修复上限保留。 |
| EH-T6-002 | 入口把迁移报告的 `code_commit` 传给新回放产物的 producer。r19 的6个核心对象均写有 `40bf41f9+episode-harness-worktree`；该字段无法单独证明实际执行代码版本。 | 冻结 CP 重建继续保留迁移版本；新 Memory／Decision 等产物记录实际执行 Git HEAD。另把执行源码逐文件 hash、聚合 hash、代码修改状态和迁移报告字节 hash 绑定到运行配置及预检、完成或失败回执。Git 不可确定时保留 null。通过入口到真实运行器的合成端到端测试。 |

两项问题均已登记到 Harness 回归清单，关联失败反例、阳性／阴性对照和必需测试。r19 没有引文修复，因此未触发 EH-T6-001；r19 的执行代码追溯局限按 EH-T6-002 保留，未回填新 hash、重写旧产物或冒称完成新真实回放。

本轮不修改来源原文、临床事实、纳入门槛、Episode／CP／Transition 组织规则、临床字典或研究冻结状态；未涉及 P1。新增完成／失败回执中的 execution_provenance 是后续运行审计所消费的工程来源记录。

## 验证与实现范围

- 新增6个测试实例，定向测试18 passed；完整测试832 passed、93 subtests passed。
- 改动 Python 文件 Ruff 通过；两个实现文件定向 mypy 通过。未声称全仓 mypy 通过。
- 离线 precheck 通过，未调用模型。
- 历史 r1～r19、r61 r1／r2、现行策略及其冻结 hash 保留。

## 下游继续承接的实际边界

六个 Harness 消费接口及一对 CP 的真实 Memory／Decision 开发回放已有实现。Z0～Z3 目前具有配置、权限及隔离校验辅助代码，尚不能据此宣称完整四条件真实实验已执行；接下来应直接把同一许可资料和任务接到四条件运行及预算回执上。

Critic 当前只有输入准备产物。独立临时判断、隔离会话中的 F0／F1／F2 真正调用，以及来源绑定的对象级 ΔE／ΔM／ΔA 对齐表仍需实际接通。r19 的3组快照对齐不能代表完整对象级反馈实验已经完成。临床评价器校准、真实医生 Reference、实际可用时间审核和临床／统计冻结继续并行推进；这些事项不应重新成为所有候选生成与技术开发的普遍前置条件。

## 后续真实执行交付

初次接管审计后的 Z0～Z3、F0/F1/F2 与独立字面核验，见 [真实闭环回执](episode-harness-live-z-critic-closeout-20261129.md)。初次审计记录不代替后续执行回执，也不表示全部 v2.1 工程完成。
