# 独立编写的模拟玩家表达检索评估集（v1）

> 评估工具已退役（2026-12-07）：`scripts/eval_rag_offline.py`、`scripts/build_knowledge_vectors.py`、`src/wuwaterm/retrieval_vector.py` 与 `.github/workflows/rag-offline-bench.yml` 随 `hybrid-rag-v1` 的 No-Go 裁定一并删除。本页保留数据集定义、指标口径与冻结值，作为当时的评估记录与数据出处；下面的命令与入口只描述当时的状态。

本评估集用于离线评估伴生知识库（`knowledge.db`）的检索与提示词筛选基线，替代合成模板正例，在真实游戏库上获得可复现的离线指标。

## 命名与数据边界

- 数据集性质：独立编写的模拟玩家表达（非线上采集的玩家真实消息；只有后续获得真实查询后才另建数据集）。
- 冻结文件：`tests/fixtures/rag-player-queries-v1.json`
- 数据集标识：`rag-player-queries-v1`（`schema_version: "1.0"`）
- 文件 SHA-256：`797ba57bafa57fb636c6ee55220263fe0671b4c090a5dca5e2ddd68007433fa0`（未写入 JSON 文件自身，避免循环引用）
- 上游基准提交：`WutheringData` `9218d612ad815e398e064e577e42aaf878899968`
- 样本总量：120 条（`zh->en` 60 条、`en->zh` 60 条；可回答 80 条、不可回答 40 条）
- 编写约束：不使用上游整句、私人稿件或真实用户消息；不修改 `knowledge_builder.py`、检索代码、排序逻辑或官方词库。
- 冻结策略：先提交数据、指标定义与文件 SHA-256，再首次运行真实游戏库检索评估。冻结后若发现标注错误，新建 `v2` 并保留 `v1` 及其评估结果。

## 六大类别定义

每类固定 20 条，共 120 条：

| 类别代码 | 中文类别 | 条数 | `answerable` | 说明 |
| --- | --- | ---: | --- | --- |
| `nickname_slang` | 简称和俗称 | 20 | `true` | 社区俗称、角色简称、专武或套装简称等玩家口语表达 |
| `code_switched` | 中英混写 | 20 | `true` | 中文与英文游戏术语、技能、套装、区域混排表达 |
| `indirect_description` | 间接描述 | 20 | `true` | 不直接点出完整正式名，通过机制、定位、称号或关系间接指代实体 |
| `homograph_common_word` | 同形普通词 | 20 | `false` | 日常饮食、自然、音乐、办公、通信等语境中的同形普通词，均含非空 `forbidden_entity_ids` |
| `entity_relation` | 角色、技能、武器或区域关系 | 20 | `true` | 涉及角色、技能、武器、区域等图谱关系表达（其中 `er-06`、`er-18` 同时带有错误区域候选 `forbidden_entity_ids`） |
| `unanswerable` | 无答案 | 20 | `false` | 涉及抽卡保底、账号平台、画质设置、其他游戏或当前库未覆盖系统机制的表达，`expected_entity_ids` 与 `forbidden_entity_ids` 均为空 |

每条样本字段固定为：
`id`、`category`、`query`、`direction`、`expected_entity_ids`、`relevance`、`forbidden_entity_ids`、`answerable`、`rationale`、`annotator`。
其中 `relevance` 为分级相关度（`1`/`2`/`3`），键集合与 `expected_entity_ids` 精确一致；`annotator` 仅记录角色与模型，不含个人信息。

## 盲标与独立复核记录

评估集构建采用三角色隔离分工：

1. 盲标标注角色：`blind-annotator (antigravity/gemini-4-neon)`，仅可读取只读知识库四张允许表（`kb_entities`、`kb_aliases`、`kb_contexts`、`kb_relations`），不可查看检索代码、排序实现或运行检索结果。
2. 独立复核角色：独立跨家族复核子代理，查看范围与标注角色相同，逐条核验 120 条表达、目标实体 ID、分级相关度、禁止实体集合与 SQL 关系闭合性。复核结论：`Decision: pass`。
3. 评估实现角色：在冻结数据提交完成后，才开始实现评估脚本并首次在真实游戏库上运行评估，不参与标注与复核。

### 复核统计与只读 SQL 核验

构建基准只读库允许表规模：`kb_entities=3076`、`kb_aliases=1498`、`kb_contexts=5930`、`kb_relations=3645`。

| 核验项 | 结果 |
| --- | ---: |
| 总条目 | 120 |
| 每类条目 | 20 |
| 方向分布 | `zh->en` 60 / `en->zh` 60 |
| 原标注直接通过 | 119 |
| 复核修正条目 | 1（`cs-16`） |
| ID 或标签修正 | 0 |
| 冻结元数据修正 | 1（顶层 `dataset` 定稿为 `rag-player-queries-v1`） |
| 唯一引用实体 ID 覆盖 | `163/163` |
| 实体关系正向边校验 | `31/31` |
| 错误区域父关系校验 | `2/2`（违规 0） |
| 同形普通词禁止表面命中 | `32/32` |
| 无答案项直接实体/别名命中 | 0 |
| 条目 schema 与 `relevance` 键精确匹配 | `120/120` |

### 复核分歧与边界裁定

| 条目 | 原标注 | 分歧原因 | 最终裁定 |
| --- | --- | --- | --- |
| `cs-16` | `Exploring 黑海岸群岛 and 泰缇斯之底 easily has my favorite atmosphere in the story.` | 英中混写句式搭配不自然，不符合常见玩家表达 | `Exploring 黑海岸群岛 and 泰缇斯之底 is easily my favorite part of the story.` |

以下边界项核对后保留原标注：

- `ns-05`、`cs-03`、`ns-12`、`ns-16`、`ns-17`、`cs-05`、`cs-06`、`cs-18`、`cs-19`、`id-15`：同一声骸套装的二件套与五件套实体均真实存在，查询同时表达套装或套装效果，成对保留。
- `cs-07`：`area:17` 与 `area:1701` 同名 `Averardo Vault` 且存在 `area:1701 child_of_area area:17` 关系，两者均保留。
- `id-02`、`id-08`：`country:900` 与 `term:850109` 均对应 `The Black Shores`，分别用于区域归属与组织术语，两者均保留。
- `hw-03`：`resonator:1603`、`resonator:5038`、`resonator:5041` 均对应 `椿` / `Camellya`，日常句「香椿」对三条同名实体均构成碰撞，全部保留在 `forbidden_entity_ids`。
- `hw-18`：`area:44051` 与 `area:44061` 均对应 `门厅` / `Foyer`，日常句 `foyer` 对两条同名实体均构成碰撞，全部保留在 `forbidden_entity_ids`。

## 评估接口与指标定义

评估入口为 `scripts/eval_rag_offline.py --cases tests/fixtures/rag-player-queries-v1.json`（沿用 `--terms-db`、`--knowledge-db` 与 `--mode lexical`）。传入 `--cases` 时不再生成模板正例。

### 对照模式

在 `--mode lexical` 下，脚本在两个全新独立子进程中分别评估两种模式（建库在另起的独立进程中完成）：

1. 纯词法（`lexical_only`）：调用 `KnowledgeBaseReader.query_with_diagnostics(..., use_graph=False)`，不加载 `entity_graph`。
2. 词法 + 图谱（`lexical_graph`）：调用 `KnowledgeBaseReader.query_with_diagnostics(..., use_graph=True)`，启用 1-hop 关系图谱加权。

### 两阶段口径分离

1. 查询结果阶段（`query_result`）：对应知识查询路径，使用 `max_candidates=10`、`max_scalars=2400`、`locked_surfaces=()`、`reference_surfaces=()`，得到按分数降序排列的去重实体 ID 列表 $R_q = [e_1, \dots, e_m]$（$m \le 10$）。用于计算召回、排序指标与查询结果误命中。
2. 提示词筛选阶段（`prompt_injection`）：对应翻译提示词注入路径（不依赖 K2）。先按样本 `direction` 执行官方词库锁词与上下文参考识别（`SentenceTranslator._lock_terms_with_references`），再以默认预算（`max_candidates=8`、`max_scalars=400`）检索知识候选，并调用现有提示词筛选函数 `prepare_prompt_domain_knowledge_candidates` 得到实际可注入提示词的候选集合。用于计算错误注入率。

### 检索质量指标（基于 `answerable == true` 的 80 条样本，总体与按类别分别报告）

设某条可回答样本 $q$ 的目标实体集合为 $E_q$（`expected_entity_ids`），分级相关度为 $r_q: E_q \to \{1, 2, 3\}$（`relevance`），查询阶段返回的前 $K$ 个去重实体 ID 为 $R_q[:K]$：

- $\text{Recall@}K(q) = \frac{|R_q[:K] \cap E_q|}{|E_q|}$，$K \in \{1, 3, 5, 10\}$，对组内样本取宏平均。
- $\text{MRR}(q) = \frac{1}{\text{rank}_1(q)}$（若 $R_q[:10] \cap E_q \neq \emptyset$，取首个命中的 1-based 排名；否则为 $0$），对组内样本取宏平均。
- $\text{nDCG@10}(q) = \frac{\text{DCG@10}(q)}{\text{IDCG@10}(q)}$，其中：
  - $\text{DCG@10}(q) = \sum_{i=1}^{\min(10, |R_q|)} \frac{2^{\text{rel}(e_i)} - 1}{\log_2(i + 1)}$（$e_i \in E_q$ 时 $\text{rel}(e_i) = r_q(e_i)$，否则为 $0$）。
  - $\text{IDCG@10}(q) = \sum_{i=1}^{\min(10, |E_q|)} \frac{2^{\text{rel}^*_i} - 1}{\log_2(i + 1)}$（$\text{rel}^*$ 为 $r_q$ 降序排列）。
- 置信区间：对单条样本的 `Recall@K`、`MRR`、`nDCG@10` 使用固定随机种子（`20261201`）的非参数自助法（2000 次重采样）计算 95% 百分位置信区间。

### 误命中、错误注入与隔离门禁

- 无答案误命中（`unanswerable`，20 条）：分开统计查询结果返回任意候选的比例（`query_false_hit_rate`）与经过 `prepare_prompt_domain_knowledge_candidates` 筛选后仍有候选注入的比例（`prompt_false_injection_rate`）。
- 禁止实体误命中（`forbidden_entity`，22 条，含 `homograph_common_word` 20 条与 `entity_relation` 2 条，同时按类别细分）：分开统计查询结果命中任一 `forbidden_entity_ids` 的比例（`query_forbidden_hit_rate`）与提示词筛选后仍注入任一 `forbidden_entity_ids` 的比例（`prompt_forbidden_injection_rate`）。
- 比例指标的 95% 置信区间采用 Wilson 区间。
- 锁词隔离硬门禁：查询结果阶段与提示词筛选阶段返回的全部候选均必须满足 `lock_eligible is False`（违规数必须为 0）。首次评估的召回率仅作基线记录，不设事后阈值，也不启用 embedding 或 reranker。

### 延迟与完整进程内存口径

- 延迟：固定使用数据集内全部样本的确定性文件顺序，单线程顺序执行（`single_thread_sequential`）。先完成 1 轮全量预热（120 次查询），再执行多轮计时采样，保证总计时样本数 $\ge 200$（`--iterations 5` 在 120 条数据集上为 600 次计时查询），报告 `P50` 与 `P95`（ms）。
- 内存：每种模式在全新独立子进程中运行，建库在独立进程完成。报告完整进程峰值 RSS（优先 `/proc/self/status` 的 `VmHWM`，同时记录 `ru_maxrss`）与工作负载完成并 `gc.collect()` 后的稳态 RSS（`VmRSS`）。

## 首次真实游戏库基线评估

首次真实游戏库评估严格在冻结提交之后执行，未修改检索代码、排序逻辑、`knowledge_builder.py` 或词库。

### 运行元信息与证据指纹

| 项目 | 值 |
| --- | --- |
| 冻结数据提交 SHA | `a955d75a2244723155b0ed819fbcefbc6ebad765` |
| 冻结数据提交时间（UTC） | `2026-12-01T10:51:55Z` |
| 评估实现提交 SHA（首次运行基线） | `4ceaa53c68dd64e8ba29fdb8b1c73f61bc0e5a14` |
| 首次真实库评估时间（UTC） | `2026-12-01T11:02:17Z`（结束于 `2026-12-01T11:03:14Z`） |
| 数据集 SHA-256 | `797ba57bafa57fb636c6ee55220263fe0671b4c090a5dca5e2ddd68007433fa0` |
| `WutheringData` 提交 | `9218d612ad815e398e064e577e42aaf878899968`（profile: `arikatsu`，游戏版本 `3.7.0` / 资源 `3.7.8` / CL `8975829`） |
| `terms.db` SHA-256 | `833409472d203bd31cecb1af5910972b8a7a1cf4a0e34427fbd508f1ad5c9720`（11,832 条记录，3.91 MiB） |
| `terms_db_revision` | `735111904769eeb88aad01fb22f1928d5cf344caef2471f065885ccb8d96e990` |
| `knowledge.db` SHA-256 | `924061fa46261cd8c489014683579d8f023d8058dfdcb538bdba17646d5e2d0c`（3,076 实体 / 1,498 别名 / 5,930 上下文 / 3,645 关系，14.99 MiB） |
| 运行环境 | Python `3.11.15` / `Linux-6.18.33.2-microsoft-standard-WSL2-x86_64-with-glibc2.39` / 32 CPU |
| `lock_eligible` 违规数 | 纯词法 `0`（查验 918 查询候选 + 354 提示词候选）；词法 + 图谱 `0`（查验 923 查询候选 + 332 提示词候选）；锁词区间冲突 `0` |

### 总体检索质量对比（80 条可回答样本，95% 自助法置信区间）

| 指标 | 纯词法（`lexical_only`） | 词法 + 图谱（`lexical_graph`） | 差值（图谱 - 纯词法） |
| --- | --- | --- | --- |
| `Recall@1` | 24.35% [19.83%, 28.58%] | 24.77% [20.54%, 28.96%] | +0.42pp |
| `Recall@3` | 48.02% [41.54%, 54.56%] | 51.52% [44.79%, 58.36%] | +3.50pp |
| `Recall@5` | 52.65% [46.06%, 59.40%] | 55.79% [48.67%, 63.06%] | +3.15pp |
| `Recall@10` | 54.71% [48.08%, 61.33%] | 57.60% [50.17%, 65.10%] | +2.90pp |
| `MRR` | 73.23% [64.58%, 81.04%] | 73.68% [65.07%, 81.88%] | +0.45pp |
| `nDCG@10` | 37.44% [30.33%, 44.75%] | 42.97% [35.80%, 50.49%] | +5.53pp |

### 六大类别细分基线

| 类别 | 模式 | 样本数 | `Recall@1` | `Recall@3` | `Recall@5` | `Recall@10`（95% CI） | `MRR`（95% CI） | `nDCG@10`（95% CI） | 图谱触发条数 |
| --- | --- | ---: | --- | --- | --- | --- | --- | --- | ---: |
| `nickname_slang` | 纯词法 | 20 | 15.33% | 27.08% | 28.08% | 30.08% [17.17%, 44.25%] | 50.00% [30.00%, 70.00%] | 20.00% [9.92%, 32.60%] | 0 |
| `nickname_slang` | 词法 + 图谱 | 20 | 15.33% | 26.08% | 26.08% | 27.08% [14.91%, 40.50%] | 50.00% [30.00%, 70.00%] | 18.38% [8.81%, 30.34%] | 4 |
| `code_switched` | 纯词法 | 20 | 32.92% | 77.50% | 83.75% | 83.75% [75.83%, 90.83%] | 97.50% [92.50%, 100.00%] | 78.93% [70.29%, 87.11%] | 0 |
| `code_switched` | 词法 + 图谱 | 20 | 30.42% | 78.75% | 83.75% | 83.75% [75.83%, 90.83%] | 95.00% [87.50%, 100.00%] | 77.54% [69.43%, 85.25%] | 19 |
| `indirect_description` | 纯词法 | 20 | 21.67% | 38.75% | 46.67% | 48.33% [35.83%, 60.83%] | 65.42% [47.07%, 82.92%] | 15.56% [10.24%, 21.96%] | 0 |
| `indirect_description` | 词法 + 图谱 | 20 | 25.83% | 48.75% | 59.17% | 62.50% [45.83%, 79.17%] | 71.67% [53.31%, 89.17%] | 38.53% [23.78%, 53.57%] | 12 |
| `homograph_common_word` | 纯词法 | 20 | N/A | N/A | N/A | N/A | N/A | N/A | 0 |
| `homograph_common_word` | 词法 + 图谱 | 20 | N/A | N/A | N/A | N/A | N/A | N/A | 3 |
| `entity_relation` | 纯词法 | 20 | 27.50% | 48.75% | 52.08% | 56.67% [46.67%, 65.83%] | 80.00% [65.00%, 92.50%] | 35.28% [26.01%, 46.59%] | 0 |
| `entity_relation` | 词法 + 图谱 | 20 | 27.50% | 52.50% | 54.17% | 57.08% [46.24%, 67.50%] | 78.06% [63.06%, 92.50%] | 37.45% [26.85%, 49.52%] | 8 |
| `unanswerable` | 纯词法 | 20 | N/A | N/A | N/A | N/A | N/A | N/A | 0 |
| `unanswerable` | 词法 + 图谱 | 20 | N/A | N/A | N/A | N/A | N/A | N/A | 0 |

### 误命中与错误注入（无答案 vs 禁止实体；查询结果 vs 提示词筛选后）

| 口径 | 模式 | 查询结果误命中（Wilson 95% CI） | 提示词筛选后错误注入（Wilson 95% CI） |
| --- | --- | --- | --- |
| 无答案（`unanswerable`，20 条） | 纯词法 | 13/20（65.00%，[43.29%, 81.88%]） | 13/20（65.00%，[43.29%, 81.88%]） |
| 无答案（`unanswerable`，20 条） | 词法 + 图谱 | 13/20（65.00%，[43.29%, 81.88%]） | 13/20（65.00%，[43.29%, 81.88%]） |
| 禁止实体（全部，22 条） | 纯词法 | 15/22（68.18%，[47.32%, 83.64%]） | 3/22（13.64%，[4.75%, 33.34%]） |
| 禁止实体（全部，22 条） | 词法 + 图谱 | 15/22（68.18%，[47.32%, 83.64%]） | 3/22（13.64%，[4.75%, 33.34%]） |
| 禁止实体（`homograph_common_word`，20 条） | 纯词法 / 词法 + 图谱 | 13/20（65.00%，[43.29%, 81.88%]） | 3/20（15.00%，[5.24%, 36.04%]；`hw-10`、`hw-11`、`hw-13`） |
| 禁止实体（`entity_relation`，2 条） | 纯词法 / 词法 + 图谱 | 2/2（100.00%，[34.24%, 100.00%]；`er-06`、`er-18`） | 0/2（0.00%，[0.00%, 65.76%]） |

### 延迟与独立进程完整内存（RSS）

| 模式 | 预热 / 计时样本 | 并发方式 | 查询延迟 `P50` / `P95` (ms) | 提示词链路 `P50` / `P95` (ms) | 峰值 RSS（`VmHWM` / `ru_maxrss`） | 稳态 RSS（`VmRSS`） | 图谱节点 / 边 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 纯词法（`lexical_only`） | 120 / 600（5 passes） | `single_thread_sequential` | 11.072 / 48.294 | 13.053 / 48.382 | 113.89 MiB（`ru_maxrss` 113.63 MiB） | 113.89 MiB | 未加载（0 / 0） |
| 词法 + 图谱（`lexical_graph`） | 120 / 600（5 passes） | `single_thread_sequential` | 10.582 / 46.098 | 12.485 / 45.649 | 115.05 MiB（`ru_maxrss` 114.51 MiB） | 115.05 MiB | 2,299 / 3,587 |

### 基线观察摘要

- 图谱增量价值集中在间接描述与实体关系：`lexical_graph` 相比 `lexical_only` 总体 `nDCG@10` 提升 +5.53pp（`indirect_description` 从 15.56% 升至 38.53%），全进程 RSS 仅增加 +1.16 MiB。
- 提示词筛选层明显压低禁止实体注入：禁止实体在查询阶段误命中 15/22（68.18%），经 `prepare_prompt_domain_knowledge_candidates` 筛选后降至 3/22（13.64%）；`entity_relation` 错误区域候选注入为 0/2。
- 后续改进基线锚点清晰：社区俗称（`nickname_slang` `Recall@10` 27.08%–30.08%）与无答案查询误命中（13/20，65.00%）是当前纯词法与图谱基线的主要短板。

