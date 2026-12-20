# 跨模型能力上限与知识层边际收益探针（2026-12-20）

本页记录 `scripts/probe_model_ceiling.py` 的臂定义、提示组装、预算门禁、盲审兼容输出与文档级决策规则。它服务于 owner 第六节的问题：在现有订阅与已配置通道内，强模型直译是否能够解决 Flash 难以处理的句法和语义问题，以及知识层（L1 名称、L2 语义、L3 关系）对不同模型分别还有多少边际收益。

**本 PR 没有发出任何真实模型请求。** 实跑矩阵等待 W1-4 的 Dev 金标语料与现有订阅通道配置就绪后，在 owner 授权与预算上限下执行；本页只记录脚本能力、dry-run 预算实测和决策计算口径。

## 臂定义

| 臂 | 模型角色 | 提示骨架 | 知识层 | 说明 |
| --- | --- | --- | --- | --- |
| `flash_direct` | Flash | Direct | 无 | 裸专业译者提示，无词典/KB/锚点/记忆/修复 |
| `flash_g4` | Flash | G4 | 无（生产 G4 自带请求结构） | 当前 G4 生产提示的只读重建 |
| `flash_g4_l1` | Flash | G4 | L1 | G4 + 官方名/身份层 |
| `flash_g4_l1_l3` | Flash | G4 | L1+L2+L3 | G4 + 名称、语义字段、关系层 |
| `flash_g4_l1_l3_semantic_review` | Flash | G4 | L1+L2+L3 | 翻译后再发一次语义复核请求，共 2 次调用/文档 |
| `strong_direct` | 强模型 | Direct | 无 | 与 `flash_direct` 同一裸提示 |
| `strong_l1_l3` | 强模型 | Direct | L1+L2+L3 | 与 `strong_direct` 只差知识块，用于隔离强模型上的知识边际收益 |
| `flash_g4_curated13`（可选） | Flash | G4 | 人工策展（`curated13`） | 需 `--curated-knowledge` 提供逐文档条目 |

知识层内容由检索探针的 P4 供给结果按层渲染：

- **L1**：实体 ID、实体类型、官方中英文/繁简名与检索命中的表面。
- **L2**：`semantic_summary` / `senses` / 实体字段（`field_role` 标注）。
- **L3**：关系路径（`来源实体 -[关系]-> 目标实体`）。

提示组装：

- **Direct**：与 `eval_quality_v2.py` 同一套裸译者系统提示与目标语言声明。
- **G4**：只读导入 `wuwaterm.sentence` / `wuwaterm.translation_plan`，通过 `SentenceTranslator.plan_translation` + `build_request_spec` 组装正式 G4 请求（`en_zh_protocol=True`、`en_zh_soft_all=True`、`post_verify_repair=True`、双向 `thinking=disabled`）。当运行主机缺少原生文本内核轮子时，自动降级为 `wuwaterm.translation_plan.build_translation_prompt` 的无锁骨架，并在每条记录和预算报告里如实标记 `translation_plan_skeleton_fallback`；原生内核可用时标记 `core_g4`。
- **术语占位符还原**：G4 组装保留 `plan.locks` 快照，翻译响应返回后立即复用 Core 的 `LockedSentence.restore()`（`to_en` 按方向确定）还原全部术语占位符；还原后的初稿先写入 `first_pass_output`，再进入语义复核；复核输出若仍含锁占位符会再次尝试 Core 还原；还原失败或还原后仍残留 `__WUWA_TERM_` 时标记失败，确保最终输出与盲审导出前不携带未还原占位符。
- **知识层块**：以不可信参考（untrusted reference）系统块追加在系统提示末尾，默认上限 1,000 字符；`--max-knowledge-chars` 可调。
- **语义复核臂**：第二次请求把原文、已还原初稿与知识块交给同一模型的编辑提示，返回终稿；不替换 `wuwaterm.semantic_review` 的生产实现，仅作探针臂。

## 预算预估、fail-closed 与本地实测

`scheduler` 模式在运行前按保守字节预算估算做整批预检，并把每条请求的输出上限显式传给供应商：

```
翻译尝试数 / 文档 / 臂 = 1 + --max-retries
复核调用数 / 文档 / 臂 = 1（仅 semantic_review 臂）
请求数 = 文档数 × Σ (翻译尝试数 + 复核调用数)

保守输入 token 预算 = Σ(len(role UTF-8 字节) + len(content UTF-8 字节) + 16) + 32
                      （按字节级 BPE 每 token 至少 1 字节的保守假设估算，并加固定帧余量；
                        这是保守工程预算，不是跨供应商精确 tokenizer 的硬数学上界）
预计提示 token = 翻译输入预算 × 翻译尝试数 + 复核输入预算 × 复核调用数
           复核输入预算包含复核系统提示、原文、知识块与初稿；
           预检阶段初稿按每输出 token 8 UTF-8 字节占位，并额外计入已锁术语还原后的字节差；
           运行中按实际已还原初稿重新计算保守字节预算
预计完成 token = 请求数 × --max-output-tokens
每次实连请求保守预留 = 输入字节预算 + --max-output-tokens
每次实连请求 payload 带 max_tokens = --max-output-tokens
```

- `--max-output-tokens`（默认 2,048）必须为正数，并写入每次 `/chat/completions` 请求的 `max_tokens`；否则拒执行。每次请求发送前按「输入 UTF-8 字节预算 + 帧余量 + `max_tokens`」做保守预留，而不是使用字符数启发式估算。
- `--dry-run`：只组装提示、按上述保守预算估算，绝不构造 HTTP 客户端；输出 `budget_precheck.json`（或 `--json-out`），含每臂与每文档的请求数、复核提示预算、提示/完成/总 token 预估、`max_output_tokens`、`token_cap_enforced` 与提示组装标签。
- 当保守预算预检本身超过 `--max-requests` 或（为正的）`--max-estimated-tokens` 时，退出码 2，且在第一个请求前停止；不会因为前面的文档正好装得下就发出部分请求。这不等于对供应商实际 token 消耗的跨供应商精确保证。
- 真实执行必须同时给 `--execute` 与 `--out-dir`；未给 `--execute` 时即使未带 `--dry-run` 也不会发出请求。真实执行还要求 `--max-estimated-tokens > 0`（否则无法在客户端维护保守预算上限，直接 fail-closed 拒执行）；`--dry-run` 未给 token 上限时如实标记 `token_cap_enforced=false`。
- **发送前预留与运行中检查**：每次请求发送前按「输入 UTF-8 字节预算 + 帧余量 + `--max-output-tokens`」从剩余预算中预留，并将请求数在发送前计入 `LiveBudget.requests`；运行中按累计实测/预留额度检查剩余预算，超限即停止后续请求，HTTP 失败也保留本次请求计数。若供应商响应缺失或缺少完整 `usage`，或请求已发出后遇到超时、响应解析失败等异常，均按该请求预留额度记入调用明细与结果汇总，并记录 `usage_unverified=true`，不记 0，也不再使用偏低启发式估算回填。
- **精度边界**：客户端无法单方提供跨供应商精确 tokenizer 硬上限；保守字节预算与运行中累计检查用于控制客户端侧预算，绝对硬消费上限仍须配合供应商账号侧限额/预算策略。
- 所有臂使用的模型角色都必须解析到显式 base URL 与模型 ID（`--flash-*` / `--strong-*` 或现有 Pi provider registry）；非回环端点缺少 API key 时 fail-closed。API key 只从环境变量或 `auth.json` 读入内存，不写入结果或日志。
- 失败记录的 `error_detail` 会脱敏：HTTP 状态错误只保留状态码，超时只记 `timeout`，其他异常消息中的 URL、凭据字段与 IPv4 地址会替换为占位符，不会把完整私密端点 URL 落盘。

本地 dry-run 实测（2 文档合成夹具，7 个默认臂；加载本地 `terms.db`/`knowledge.db` 与 W1-2 卡片索引；`--max-requests 50 --max-estimated-tokens 2000000 --max-output-tokens 2048`）：

| 项目 | 实测 |
| --- | ---: |
| 文档 / 臂 | 2 / 7 |
| 请求数预算 | 16（语义复核臂多 1 次/文档） |
| 输入 token 保守预算 | 51,796 |
| 完成 token 预算（按 max_tokens） | 32,768（16 × 2,048） |
| 总保守预留预算 | 84,564 |
| `max_output_tokens` | 2,048 |
| `token_cap_enforced` | `true` |
| 提示组装标签 | `direct+translation_plan_skeleton_fallback` |
| `flash_direct` 输入预算 | 1,298 token |
| `flash_g4` 输入预算 | 825 token |
| `flash_g4_l1` 输入预算 | 1,781 token |
| `flash_g4_l1_l3` 输入预算 | 3,225 token |
| `flash_g4_l1_l3_semantic_review` 输入预算 | 39,669 token（含复核请求的原文、知识块与初稿预算） |
| `strong_direct` 输入预算 | 1,298 token |
| `strong_l1_l3` 输入预算 | 3,700 token |
| 实际发出请求 | 0 |

降低 `--max-requests` 到 1 或 `--max-estimated-tokens` 到 1 时预算门禁返回退出码 2 并写入 `within_budget=false`；带 `--execute` 但不带 `--max-estimated-tokens` 时直接退出码 2，未发送任何请求。

## 输出与盲审兼容

- `results.jsonl`：每文档每臂一条记录，含 `doc_id`、`arm`、`model_role`、`requested_model`、`prompt_mode`、`knowledge_layers`、`knowledge_block_chars`、`max_output_tokens`、`first_pass_output`、`final_output`、`llm_calls`、`calls`（明细）、`prompt_tokens`、`completion_tokens`、`total_tokens`、`tokens`、`latency_ms`、`e2e_latency_ms`、`failed`、`error_code`、`error_detail`、`prompt_assembly`、`deterministic`、`usage_unverified` 等字段。`first_pass_output` 是语义复核前已还原占位符的初稿，`final_output` 是最终交付稿（复核成功时为复核稿）。
- 脚本同时写出 `blind_runs_*.jsonl` 与 `blind_mappings.json`，把以下三臂组合映射为 `eval_quality_v2.py export-blind` 接受的 `direct` / `prod` / `candidate`：
  - `flash_knowledge_layers`：`flash_direct` / `flash_g4` / `flash_g4_l1_l3`
  - `strong_vs_flash_full`：`strong_direct` / `flash_g4_l1_l3` / `strong_l1_l3`
  - `curated13_vs_layers`（存在 `flash_g4_curated13` 时）：`flash_g4` / `flash_g4_l1_l3` / `flash_g4_curated13`
- 直接喂给现有盲审打包：

```bash
$PY scripts/eval_quality_v2.py export-blind \
  --runs "$OUT_DIR/blind_runs_strong_vs_flash_full.jsonl" \
  --corpus "$CORPUS_JSONL" \
  --out "$OUT_DIR/blind_packets.jsonl" \
  --key-out "$OUT_DIR/blind_key.json" --seed 20261220
```

- 本地结果导入接口：`--import-results FILE` 接受已有 JSON/JSONL 记录（支持 `final_output`/`output`、`llm_calls`/`calls_count`、`latency_ms`/`e2e_latency_ms` 等别名），规范化写入 `results.jsonl`、自动生成盲审兼容文件，并在记录带 `must_fix_count` 时计算决策结论。

常用命令（占位符均为 caller 提供的本地或云端路径，文档不记录本机绝对路径）：

```bash
# 预算预估，不发起任何模型请求
$PY scripts/probe_model_ceiling.py \
  --corpus "$CORPUS_JSONL" \
  --terms-db "$TERMS_DB" --knowledge-db "$KNOWLEDGE_DB" \
  --cards "$W1_2_DIR/entity_cards.jsonl" \
  --mined-knowledge "$W1_2_DIR/mined_knowledge.sqlite" \
  --hant-aliases "$W1_2_DIR/zh_hant_aliases.jsonl" \
  --flash-model "$FLASH_MODEL" --strong-model "$STRONG_MODEL" \
  --dry-run --max-requests 400 \
  --max-estimated-tokens 2000000 --max-output-tokens 2048 \
  --json-out "$OUT_DIR/budget_precheck.json"

# 在已配置通道与授权预算内执行（显式 --execute 才发请求）
$PY scripts/probe_model_ceiling.py \
  --corpus "$CORPUS_JSONL" --terms-db "$TERMS_DB" --knowledge-db "$KNOWLEDGE_DB" \
  --cards "$W1_2_DIR/entity_cards.jsonl" \
  --mined-knowledge "$W1_2_DIR/mined_knowledge.sqlite" \
  --hant-aliases "$W1_2_DIR/zh_hant_aliases.jsonl" \
  --flash-model "$FLASH_MODEL" --strong-model "$STRONG_MODEL" \
  --execute --max-requests 400 \
  --max-estimated-tokens 2000000 --max-output-tokens 2048 \
  --out-dir "$OUT_DIR"

# 对盲审后逐文档必改数运行决策规则
$PY scripts/probe_model_ceiling.py \
  --decision-metrics "$METRICS_JSONL" --decision-out "$OUT_DIR/decision.json"
```

## 文档级决策规则

输入为逐文档整数 `must_fix_count`（越低越好），至少包含 `strong_direct`、`flash_g4_l1_l3`、`strong_l1_l3` 三个臂。只对三个臂都齐全的文档做配对，缺臂文档列入 `missing_documents`；无可用文档时判 `insufficient_data`。

1. **强模型直译不差于 Flash 全知识层**：配对文档整数总数比较 `sum(strong_direct) <= sum(flash_g4_l1_l3)`；同时输出配对 `flash - strong` 的均值差与胜/平/负文档计数。
2. **强模型加知识降幅 < 25%**：用配对文档整数总数 `SD = sum(strong_direct)`、`SK = sum(strong_l1_l3)` 做精确交叉相乘 `4 × (SD - SK) < SD`，避免 `0.24999999999999994 < 0.25` 这类浮点误判；恰好 25%（如 `4 -> 3`）不算小于 25%。
3. 若 (1) 成立且 (2) 成立，输出结构化结论：
   - `decision = "narrow_to_l1_and_prefer_strong"`
   - `conclusion_zh = "知识层收窄至 L1 + 推荐强模型"`
4. 否则：
   - 若 (1) 不成立：`keep_flash_l1_l3`（强模型直译劣于 Flash+L1–L3，保留 Flash 全知识层并复核成本）；
   - 若 (1) 成立但降幅 ≥25%：`keep_strong_l1_l3`（保留强模型 + L1–L3 知识层）。

该规则由 `tests/test_probe_retrieval_and_ceiling.py` 用窄化、恰好 25%（4→3）、略低于 25%、保留 Flash、保留强模型五组夹具验证。

## 未完成与边界

- **跨模型实跑矩阵：没做（待 W1-4 Dev 金标语料与现有订阅通道配置就绪后补跑）**；本 PR 未发出任何付费模型调用。
- **盲审与最终质量结论：没做（依赖 live 输出与独立盲审/仲裁）**；脚本只负责产出可喂给 `eval_quality_v2.py export-blind` 的记录与决策计算。
- **语义复核臂的真实质量贡献：没做（依赖 live 输出与盲审）**；当前只实现了两阶段请求调度、占位符还原、请求/预算计入与脱敏失败记录。
- **G4 提示复现的环境差异**：本地缺原生文本内核轮子时，`CoreG4PromptBuilder` 回退为 `translation_plan_skeleton_fallback`，不带词典锁词与生产 KB 候选；在装有原生内核的主机上会走 `core_g4` 完整路径。用本探针比较 `flash_g4` 与附加知识层时，应固定记录 `prompt_assembly` 字段，不要把两种组装结果混在同一批比较里。
