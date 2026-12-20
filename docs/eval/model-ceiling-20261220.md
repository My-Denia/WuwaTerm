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
- **知识层块**：以不可信参考（untrusted reference）系统块追加在系统提示末尾，默认上限 1,000 字符；`--max-knowledge-chars` 可调。
- **语义复核臂**：第二次请求把原文、初稿与知识块交给同一模型的编辑提示，返回终稿；不替换 `wuwaterm.semantic_review` 的生产实现，仅作探针臂。

## 预算预估、fail-closed 与本地实测

`scheduler` 模式在任何请求前计算所有文档与臂的最坏情况界：

```
每臂每文档请求数 = (2 若 semantic_review 否则 1) × (1 + --max-retries)
总请求下界 = 文档数 × Σ 每臂每文档请求数
估算 token = 提示估算（CJK 1 token/字，拉丁 4 字符/token）× 请求倍数
             + --estimated-completion-tokens × 请求数
```

- `--dry-run`：只组装提示、估算预算，绝不构造 HTTP 客户端；输出 `budget_precheck.json`（或 `--json-out`），含每臂与每文档的请求数、提示/完成/总 token 估算、提示组装标签。
- 超过 `--max-requests` 或（非零的）`--max-estimated-tokens` 时，退出码 2，且在第一个请求前停止；不会因为前面的文档正好装得下就发出部分请求。
- 真实执行必须同时给 `--execute` 与 `--out-dir`；未给 `--execute` 时即使未带 `--dry-run` 也不会发出请求。所有臂使用的模型角色都必须解析到显式 base URL 与模型 ID（`--flash-*` / `--strong-*` 或现有 Pi provider registry）；非回环端点缺少 API key 时 fail-closed。API key 只从环境变量或 `auth.json` 读入内存，不写入结果或日志。
- 执行期间实际请求数与累计 token 也被硬上限保护，超限即停止。

本地 dry-run 实测（2 文档合成夹具，7 个默认臂；加载本地 `terms.db`/`knowledge.db` 与 W1-2 卡片索引）：

| 项目 | 实测 |
| --- | ---: |
| 文档 / 臂 | 2 / 7 |
| 最坏情况请求数 | 16（语义复核臂多 1 次/文档） |
| 估算总 token | 9,658 |
| 提示组装标签 | `direct+translation_plan_skeleton_fallback` |
| `flash_direct` 提示估算 | 276 token |
| `flash_g4` 提示估算 | 158 token |
| `flash_g4_l1` 提示估算 | 393 token |
| `flash_g4_l1_l3` 提示估算 | 679 token |
| `strong_l1_l3` 提示估算 | 797 token |
| 实际发出请求 | 0 |

降低 `--max-requests` 到 1 时预算门禁返回退出码 2 并写入 `within_budget=false`，未发送任何请求。

## 输出与盲审兼容

- `results.jsonl`：每文档每臂一条记录，含 `doc_id`、`arm`、`model_role`、`requested_model`、`prompt_mode`、`knowledge_layers`、`knowledge_block_chars`、`first_pass_output`、`final_output`、`llm_calls`、`calls`（明细）、`prompt_tokens`、`completion_tokens`、`total_tokens`、`tokens`、`latency_ms`、`e2e_latency_ms`、`failed`、`error_code`、`prompt_assembly`、`deterministic` 等字段。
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
  --dry-run --max-requests 400 --json-out "$OUT_DIR/budget_precheck.json"

# 在已配置通道与授权预算内执行（显式 --execute 才发请求）
$PY scripts/probe_model_ceiling.py \
  --corpus "$CORPUS_JSONL" --terms-db "$TERMS_DB" --knowledge-db "$KNOWLEDGE_DB" \
  --cards "$W1_2_DIR/entity_cards.jsonl" \
  --mined-knowledge "$W1_2_DIR/mined_knowledge.sqlite" \
  --hant-aliases "$W1_2_DIR/zh_hant_aliases.jsonl" \
  --flash-model "$FLASH_MODEL" --strong-model "$STRONG_MODEL" \
  --execute --max-requests 400 --out-dir "$OUT_DIR"

# 对盲审后逐文档必改数运行决策规则
$PY scripts/probe_model_ceiling.py \
  --decision-metrics "$METRICS_JSONL" --decision-out "$OUT_DIR/decision.json"
```

## 文档级决策规则

输入为逐文档 `must_fix_count`（越低越好），至少包含 `strong_direct`、`flash_g4_l1_l3`、`strong_l1_l3` 三个臂。只对三个臂都齐全的文档做配对，缺臂文档列入 `missing_documents`；无可用文档时判 `insufficient_data`。

1. **强模型直译不差于 Flash 全知识层**：`mean(strong_direct) <= mean(flash_g4_l1_l3)`；输出配对 `flash - strong` 的均值差与胜/平/负文档计数。
2. **强模型加知识的降幅**：`reduction_ratio = (mean(strong_direct) - mean(strong_l1_l3)) / mean(strong_direct)`。
3. 若 (1) 成立且 `reduction_ratio < 0.25`，输出结构化结论：
   - `decision = "narrow_to_l1_and_prefer_strong"`
   - `conclusion_zh = "知识层收窄至 L1 + 推荐强模型"`
4. 否则：
   - 若 (1) 不成立：`keep_flash_l1_l3`（强模型直译劣于 Flash+L1–L3，保留 Flash 全知识层并复核成本）；
   - 若 (1) 成立但降幅 ≥25%：`keep_strong_l1_l3`（保留强模型 + L1–L3 知识层）。

该规则由 `tests/test_probe_retrieval_and_ceiling.py` 用窄化、保留 Flash、保留强模型三组文档级夹具验证。

## 未完成与边界

- **跨模型实跑矩阵：没做（待 W1-4 Dev 金标语料与现有订阅通道配置就绪后补跑）**；本 PR 未发出任何付费模型调用。
- **盲审与最终质量结论：没做（依赖 live 输出与独立盲审/仲裁）**；脚本只负责产出可喂给 `eval_quality_v2.py export-blind` 的记录与决策计算。
- **语义复核臂的真实质量贡献：没做（依赖 live 输出与盲审）**；当前只实现了两阶段请求调度与预算计入。
- **G4 提示复现的环境差异**：本地缺原生文本内核轮子时，`CoreG4PromptBuilder` 回退为 `translation_plan_skeleton_fallback`，不带词典锁词与生产 KB 候选；在装有原生内核的主机上会走 `core_g4` 完整路径。用本探针比较 `flash_g4` 与附加知识层时，应固定记录 `prompt_assembly` 字段，不要把两种组装结果混在同一批比较里。
