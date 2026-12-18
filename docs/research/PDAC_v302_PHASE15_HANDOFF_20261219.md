# PDAC v3.0.2 Phase 1.5 (N=160) 交接提示词（2026-12-19 00:50）

## 给接手 Agent 的提示词（可整段粘贴）

你接手 `/Users/lucachangretta/Agent_Workspace/PDAC_Track_B_v08_Measurement`（分支 `pdac/track-b-v08-measurement-20261215`）的 PDAC v3.0.2 Phase 1.5 工作。先只读 `AGENTS.md`、`docs/research/PDAC_STUDY_PROTOCOL_v3.0.md`、`docs/research/PDAC_CODING_AGENT_IMPLEMENTATION_SPEC_v3.0.md` 与本文件。

### 铁律
- 零修改历史 `v08*.py`、`contracts.py`、`v08_contract.py`、`private/v30_runs/phase1_pilot*`、`judge_bakeoff_m4_vs_k31/`；新代码只放 `scripts/cohort_construction/track_b_observable/v30/`。
- 严禁 DashScope / `DASHSCOPE_API_KEY`。Episode Harness 与 Judge 统一单一模型 `MiniMax-M4`（`reasoning_effort="low"`，T=0.6，`max_tokens=32768`）。不得换 flash 类模型。
- 实验矩阵：方案 B（Track B 7 臂：DeepSeek B0/B2/B3/B4_NAIVE/B4_MM + Qwen B0/B3），Judge=MiniMax-M4。
- 正式输入必须是完整 LLM Episode Harness 包（`packet_source=LLM_EPISODE_HARNESS_MINIMAX_M4`）；路径 2 确定性打包（`tier2_packets`、`tier1_vs_tier2_audit.md`）仅作 Methods 敏感性对照，只读保留。
- 固定约束：`build_cumulative_purified_turn`；`EWR_Cell_A/FPDR_Cell_D` 参考臂 `trackB_deepseek_B0`；DEV_EVOLUTION 只跑 B0；VAL_GATE 只在 Cell D 跑 B0+B4_MM+B4_NAIVE；仅 TEST_HELD_OUT/TEST_TEMPORAL 跑全矩阵；Representative 与 Enriched 分口径汇总；时间截断 2025（<2025 vs >=2025）。
- 密钥只在 gitignore 的 `.env.local`（`V30_MINIMAX_API_KEY`、`V30_MINIMAX_API_KEY_BACKUP`），不得写入代码/日志/提交。

### 当前状态
1. Batch 1（60 例，`P15-001..060`）结局已人工核验并封存：`private/v30_runs/phase15_n160_outcome_vault_batch1/`（只读，`vault_sha256=1c790b9f…eb2e`）。
2. Batch 2（+100 例，`P15-061..160`，总计 N=160：Representative 100 + Enriched 60）已 0-LLM 抽样：`private/v30_runs/phase15_n160_prep/phase15_n160_selection.json`、`batch2_100_verification_sheet.md/.csv`。**尚待用户人工核验结局后再 `seal-outcomes`**；`needs_human_review_auto_flagged=0`。
3. Batch 1 Harness 构建（`harness_batch_runner.py`）：**0/60 完成**。23:27–00:13 期间 `P15-001/002/003` 已在 `private/v30_runs/phase15_n160_harness_packets/runs/*/attempt-*/construction/` 留下约 35 次成功调用（SQLite 台账，可零成本重放）。之后 `106.14.38.45:10006`、`kizzy.dpdns.org:10006` 的 MiniMax-M4 持续 HTTP 503（`Retry-After:300`），`keystar.dpdns.org`（仅主 Key 有效，备 Key 401）TLS 超时/429。判断为上游问题，非代码缺陷。
4. 工具：`harness_batch_runner.py` 含 MiniMax 偶发 `message.tool_calls` → JSON-in-content 适配、双 Key 轮询+429 切换、`3→6→8→10` 滑动窗口并发、503 熔断、按患者 `--resume`、跨 attempt 的 `RequestRecovery` 重放、`--probe-only` 三端点探测。v30 全量 pytest：34 passed。
5. 待办/风险：`RequestRecovery` 重放路径尚未在 503 恢复后端到端验证；`P15-001` 首轮曾因 `UNEXPECTED_PROVIDER_TOOL_CALLS` 失败（已加适配层，未复验）；网关 `/v1/models` 有时只列 claude-*（上游波动）。

### 下一步
1. `env -u DASHSCOPE_API_KEY .venv/bin/python scripts/cohort_construction/track_b_observable/v30/harness_batch_runner.py --probe-only`；`ready==true` 才继续（可每 10 分钟轮询）。
2. 启动 Batch 1：
```
env -u DASHSCOPE_API_KEY .venv/bin/python scripts/cohort_construction/track_b_observable/v30/harness_batch_runner.py \
  --selection private/v30_runs/phase15_n60_prep/phase15_n60_selection.json \
  --out-dir private/v30_runs/phase15_n160_harness_packets \
  --base-url http://106.14.38.45:10006/v1 --model MiniMax-M4 \
  --api-key-env V30_MINIMAX_API_KEY --backup-key-env V30_MINIMAX_API_KEY_BACKUP \
  --schedule 3,6,8,10 --timeout-seconds 360 --http-max-attempts 3 --resume
```
   （若仅 keystar 可用：`--base-url https://keystar.dpdns.org/v1 --backup-key-env "" --schedule 2,4,6`。）
3. 60/60 后：核验 0 结局泄漏（`assert_no_outcome_leakage`）、抽查 packet 的 CP 数与 `incomplete_visibility_cps`，汇报实测吞吐/Token/最优稳态并发。
4. 向用户汇报：(a) Batch 1 完成状态与吞吐；(b) Batch 2 核验摘要；(c) Batch 2 Harness + N=160 方案 B（含 MiniMax-M4 Judge）更新预算。等用户核验 Batch 2 结局后再 seal 并续跑。
5. 修改代码须补回归测试并跑 `.venv/bin/pytest scripts/cohort_construction/track_b_observable/v30/tests/ -q`。

### 注意
- 原会话的每 10 分钟巡检 cron 已在交接时取消；接手方请勿重复拉起多个 `harness_batch_runner` 进程（先 `pgrep -af harness_batch_runner`）。
