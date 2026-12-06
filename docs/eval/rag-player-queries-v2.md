# 独立编写的模拟玩家表达检索评估集（v2）

本评估集是 `rag-player-queries-v1` 的继任数据集，用于离线评估伴生知识库（`knowledge.db`）的检索、消歧与提示词筛选。v2 针对 v1 暴露的两个短板**新增分层**：社区简称与正式名之间的歧义消解（`ambiguous_shorthand_disambiguation`），以及富含游戏高频词但库内无答案的对抗性负例（`hard_negative_unanswerable`）。冻结口径与 v1 相同：先提交数据、分层定义、文件 SHA-256 与预注册门槛，再首次在真实游戏库上运行评估。

## 命名与数据边界

- 数据集性质：独立编写的模拟玩家表达（非线上采集的玩家真实消息；只有后续获得真实查询后才另建数据集）。
- 冻结文件：`tests/fixtures/rag-player-queries-v2.json`
- 数据集标识：`rag-player-queries-v2`（`schema_version: "1.0"`）
- 文件 SHA-256：`67a9e44646505a83e699d5f27875d1f54bb39eb5337123569870c76af1b65e6c`（未写入 JSON 文件自身，避免循环引用）
- 上游基准提交：`WutheringData` `9218d612ad815e398e064e577e42aaf878899968`
- 样本总量：200 条（`zh->en` 100 条、`en->zh` 100 条；可回答 125 条、不可回答 75 条）
- 每条样本字段与 v1 完全一致，固定 10 个键：`id`、`category`、`query`、`direction`、`expected_entity_ids`、`relevance`、`forbidden_entity_ids`、`answerable`、`rationale`、`annotator`。`relevance` 键集合与 `expected_entity_ids` 精确一致，取值为 `1`/`2`/`3`。
- 与 v1 的关系：**v1 不作任何改动**（`tests/fixtures/rag-player-queries-v1.json` 与 `docs/eval/rag-player-queries-v1.md` 保持原样，v1 的冻结 SHA-256 校验仍然有效）。v2 是独立文件、独立数据集标识、独立 SHA-256；两个数据集的 `query` 文本互不重复。

## 八大类别定义

每类固定 25 条，共 200 条。方向在有可回答/不可回答区分的四类中按 `13:12` 分配，在另外四类中按 `12:13` 分配，合计 `zh->en 100` / `en->zh 100`。

| 类别代码 | 中文类别 | 条数 | `answerable` | 含 `forbidden_entity_ids` 条数 | 方向（zh->en / en->zh） | 说明 |
| --- | --- | ---: | --- | ---: | --- | --- |
| `nickname_slang` | 简称和俗称 | 25 | `true` | 0 | 13 / 12 | 角色、武器、声骸与套装的中英简称及社区俗称 |
| `ambiguous_shorthand_disambiguation` | 歧义简称消歧 | 25 | `true` | 25 | 13 / 12 | 同一简称或短名对应多个游戏实体（同一建筑上下层的同名区域、不同城市的同名广场、角色 vs 同名 Boss、漂泊者不同属性形态、同名套装的二件套 vs 五件套、同名词条被动的不同译名 Long Journey / Crusade、易混二字武器名 金穹/金掌、飞景/飞逝），依赖句内语境、属性、武器类型、层数或技能共现实现 Top-1 消歧 |
| `code_switched` | 中英混写 | 25 | `true` | 0 | 13 / 12 | 中文与英文游戏术语、角色名、套装名混排表达 |
| `indirect_description` | 间接描述 | 25 | `true` | 0 | 13 / 12 | 不出现实体全称，通过背景设定、称号、职责或武器/套装被动效果间接指代实体 |
| `entity_relation` | 角色、技能、武器或区域关系 | 25 | `true` | 3 | 12 / 13 | 技能归属、共鸣链归属、武器被动归属、子区域→大区域→国家；其中 `er-12`、`er-23`、`er-25` 带错误区域候选 |
| `homograph_common_word` | 同形普通词 | 25 | `false` | 25 | 12 / 13 | 日常语境中的同形普通词，覆盖 2 字中文普通词、单字中文（`心`、`气`、`角`）与大写英文品牌/科技词 |
| `hard_negative_unanswerable` | 高频词对抗负例 | 25 | `false` | 0 | 12 / 13 | 富含抽卡、保底、体力、掉落率、养成素材、平衡性、活动排期等高频词，但问的是库内无实体答案的运营、概率与数值问题；该层与 `out_of_domain_unanswerable` 逐条保证与 `kb_entities`/`kb_aliases` 的表面碰撞为 0 |
| `out_of_domain_unanswerable` | 完全域外 | 25 | `false` | 0 | 12 / 13 | 跨游戏、硬件驱动、账号迁移、客户端排障等完全库外表达 |

`answerable: true` 五类合计 125 条，`answerable: false` 三类合计 75 条（`homograph_common_word` 25 + `hard_negative_unanswerable` 25 + `out_of_domain_unanswerable` 25）。

## 盲标构建协议

1. **只读四表盲标**：标注角色只能查询基准只读知识库的 `kb_entities`、`kb_aliases`、`kb_contexts`、`kb_relations` 四张表，不读取也不运行任何现有检索、排序、提示词筛选代码，不以试跑结果反推标注。本文档记录的所有实体 ID、关系边、套装二件套/五件套区分、武器被动与背景设定，均来自对这四张表的只读 SQL 查询。
2. **基准库可复现**：用当前 `main` 的建库器在临时目录重建只读库，构建完成后删除临时目录，不写入仓库 `data/`：

   ```bash
   python -m wuwaterm.cli build-db --data-dir <wutheringdata> --db /tmp/wuwa-eval-v2/terms.db --profile arikatsu --atomic
   python -m wuwaterm.cli build-kb --data-dir <wutheringdata> --db /tmp/wuwa-eval-v2/knowledge.db --terms-db /tmp/wuwa-eval-v2/terms.db --profile arikatsu --atomic
   ```

   重建产物与 v1 基线文档登记的指纹逐字节一致，可佐证两次评估处于同一知识库版本：

   | 项目 | 值 |
   | --- | --- |
   | `terms.db` SHA-256 | `833409472d203bd31cecb1af5910972b8a7a1cf4a0e34427fbd508f1ad5c9720`（11,832 条记录，4,104,192 字节 / 3.91 MiB） |
   | `knowledge.db` SHA-256 | `924061fa46261cd8c489014683579d8f023d8058dfdcb538bdba17646d5e2d0c`（15,720,448 字节 / 14.99 MiB） |
   | 只读库表规模 | `kb_entities=3076`、`kb_aliases=1498`、`kb_contexts=5930`、`kb_relations=3645` |
   | 关系类型 | `mentions_term` 904、`skill_of` 595、`has_element` 416、`in_country` 397、`child_of_area` 385、`chain_of` 354、`has_role_tag` 249、`uses_weapon` 133、`passive_of` 124、`belongs_to_influence` 84、`contains_influence` 4 |

3. **标注角色与模型**：`annotator` 字段统一记录为 `blind-annotator (deepseek-v4.1-flash)`，只记录角色与模型，不含个人信息。
4. **不修改实现**：本次冻结不改动 `knowledge_builder.py`、检索与排序实现、提示词筛选函数、官方词库，也不改动 `scripts/eval_rag_offline.py` 与 v1 的冻结文件。

## 机器核验结果

全部 200 条在冻结前经只读 Python/SQL 脚本逐条核验，核验脚本同时对照 v1 冻结文件：

| 核验项 | 结果 |
| --- | ---: |
| 总条目 | 200 |
| 每类条目 | 25 / 25 / 25 / 25 / 25 / 25 / 25 / 25 |
| 方向分布 | `zh->en` 100 / `en->zh` 100 |
| `answerable` 分布 | `true` 125 / `false` 75 |
| 每条样本字段集合与 10 键 schema 精确匹配 | 200/200 |
| `relevance` 键集合与 `expected_entity_ids` 精确匹配 | 200/200 |
| `expected_entity_ids` + `forbidden_entity_ids` 全部存在于真实 `kb_entities`（幽灵 ID） | 0 |
| `expected_entity_ids` 与 `forbidden_entity_ids` 相交 | 0 |
| `answerable: true` 且 `expected_entity_ids` 为空 | 0 |
| `answerable: false` 且 `expected_entity_ids` 非空 | 0 |
| `ambiguous_shorthand_disambiguation` 缺 `forbidden_entity_ids` | 0/25 |
| `homograph_common_word` 缺 `forbidden_entity_ids` | 0/25 |
| 同形普通词的 `forbidden_entity_ids` 未在句内真实出现同形面 | 0/26（该层禁止实体总数） |
| 50 条负例（`hard_negative_unanswerable` 25 + `out_of_domain_unanswerable` 25）与 `kb_entities.zh`/`.en`、`kb_aliases.alias_surface` 的表面碰撞 | 0 |
| `nickname_slang` 主目标实体（`expected_entity_ids[0]`）的完整官方名出现在句内 | 0/25 |
| `ambiguous_shorthand_disambiguation` 使用数据库表结构或元数据式问法（条目/词条/同名记录/嵌套等） | 0/25 |
| `id` 重复 | 0 |
| 与 v1 `query` 文本完全相同的条目 | 0 |
| `entity_relation` 关系闭合（锚点实体经真实关系边到达全部 `expected_entity_ids`） | 25/25 |
| 引用实体类型分布（`expected_entity_ids`） | `resonator` 48、`weapon` 24、`sonata_fetter` 24、`area` 14、`country` 3 |
| 唯一引用实体统计 | `expected_entity_ids` 113 个唯一 ID（186 次引用）；`forbidden_entity_ids` 53 个唯一 ID（66 次引用） |
| 冻结文件字节数 | 117,788 |

关系闭合检验的口径：`er-*` 每条用只读 SQL 复核其锚点（技能名、共鸣链名、武器被动词条名、子区域名）与目标实体之间的真实边——`skill_of` 指 `skill → resonator`、`chain_of` 指 `resonant_chain → resonator`、`passive_of` 指 `weapon_passive → weapon`、`child_of_area` 指 `子区域 → 父区域`、`in_country` 指 `区域 → 国家`；两跳区域案例要求 `子区域 child_of_area 父区域` 与 `父区域 in_country 国家` 两级边同时成立。

## 冻结文件 SHA-256

```text
67a9e44646505a83e699d5f27875d1f54bb39eb5337123569870c76af1b65e6c  tests/fixtures/rag-player-queries-v2.json
```

该值由 `sha256sum tests/fixtures/rag-player-queries-v2.json` 计算，并由 `tests/test_eval_rag_offline.py` 中的 v2 完整性测试固化为常量断言。任何字段改动（含只改空格或规范化换行）都会改变该值并使测试失败；如需修正标注，新建 `v3` 并保留 v2 及其评估结果。

## 预注册验收门槛

以下门槛在首次运行之前预注册，**不得在看到结果之后调整**。首次运行前不做任何模型调优、不启用 embedding 或 reranker、不改检索与排序代码。

### 硬门禁（必须为 0）

| 指标 | 门槛 |
| --- | --- |
| `lock_eligible == False` 违规数（查询结果阶段 + 提示词筛选阶段） | 0 |
| 锁词区间冲突数 | 0 |
| `homograph_common_word` 提示词误注入率（25 条） | 0%（0/25） |
| `ambiguous_shorthand_disambiguation` 禁止实体提示词注入率 | 0% |

### 质量门槛

| 指标 | 门槛 | 目标 |
| --- | --- | --- |
| 无答案提示词误注入率（50 条无答案样本：`hard_negative_unanswerable` 25 + `out_of_domain_unanswerable` 25） | ≤ 10% | ≤ 5% |
| 其中 `hard_negative_unanswerable` 单项（25 条） | ≤ 12% | — |
| 无答案查询误命中率（同上 50 条，查询结果阶段） | ≤ 15% | ≤ 10% |
| 总体 `Recall@3` | ≥ 65.0% | — |
| 总体 `nDCG@10` | ≥ 55.0% | — |
| 总体 `Prompt Precision` | ≥ 75.0% | — |
| `nickname_slang` `Recall@3` | ≥ 55.0% | — |
| `ambiguous_shorthand_disambiguation` Top-1 消歧率 | ≥ 80.0% | — |
| 查询延迟 `P95` | ≤ 50.0 ms | — |
| 完整进程峰值 RSS | ≤ 125 MiB | — |
| 图谱 `tracemalloc` 增量 | < 3.0 MiB | — |

门槛取值说明：无答案两档门槛（提示词误注入与查询误命中）的分母是 50 条无答案样本，与 `scripts/eval_rag_offline.py` 的 `unanswerable` 桶完全一致——该桶按 `case.category == "unanswerable"` 或「`not answerable` 且 `forbidden_entity_ids` 为空」归类，本集里正好是 `hard_negative_unanswerable` 25 + `out_of_domain_unanswerable` 25；`homograph_common_word` 25 条自带禁止实体，走单独的 `0%` 硬门禁，不计入这两个分母。

总体 `Recall@3` ≥ 65.0%、`nDCG@10` ≥ 55.0%、`nickname_slang` `Recall@3` ≥ 55.0% 是**高于 v1 冻结基线**的改进验收线：v1 `lexical_graph` 为总体 `Recall@3` 51.52%、`nDCG@10` 42.97%、`nickname_slang Recall@3` 26.08%，本集要求在这三条上明确抬升，而不是回落到基线水平；同时要求口径一致（同一 `max_candidates` / `max_scalars` / 两阶段分离）。

延迟与内存沿用 v1 已实测的边界（v1 纯词法 `P95` 48.294 ms、峰值 RSS 113.89 MiB、图谱增量约 1.16 MiB），不因数据集扩大而放宽。两处内存口径要分开读：`1.16 MiB` 是 `lexical_graph` 相对 `lexical_only` 的**完整进程 RSS 增量**（`VmHWM` 口径），而 `图谱 tracemalloc < 3.0 MiB` 是图谱构建的**分配器跟踪峰值**，两者不是同一把尺子，也不互相替代。

## 与评估实现的衔接（PR-3 / PR-4）

本 PR 只冻结数据、分层定义与门槛，**尚未在真实游戏库上运行 v2**，也没有任何 v2 指标结果。首次运行与真实基线记录在后续 PR 中完成：

- 现有 `scripts/eval_rag_offline.py` 的无答案口径按 `case.category == "unanswerable"` 或「`not answerable` 且 `forbidden_entity_ids` 为空」归类，因此 `hard_negative_unanswerable` 与 `out_of_domain_unanswerable` 会自然落入无答案口径；`homograph_common_word` 与 `ambiguous_shorthand_disambiguation` 因带禁止实体，会落入禁止实体口径。分层报告按 `category` 分组输出，无需改动脚本即可读出八层细分。
- `ambiguous_shorthand_disambiguation` 的 Top-1 消歧率、`Prompt Precision` 与 v2 专用门槛的判定，由后续 PR 在评估脚本中补充；本 PR 不修改评估脚本，也不产生任何 v2 指标数字。
- 本文档中的门槛在该首次运行之前保持冻结。首次运行完成后，真实数值与证据指纹（数据提交 SHA、评估实现 SHA、KB 指纹、运行环境）在同一文档的追加章节记录，不回改本预注册章节。
