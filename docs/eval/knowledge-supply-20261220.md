# W1-2 官方档案直采与离线语料挖掘实测报告（2026-12-20）

本报告记录 W1-2 独立纯新模块（`src/wuwaterm/knowledge_archive.py`、`src/wuwaterm/knowledge_mining.py` 与 `scripts/probe_knowledge_supply.py`）在只读 WutheringData 3.8.0 上的实测结果与 Entity Card JSONL 契约规范。两新模块均注册于 `scripts/check_architecture_boundaries.py` 与 `docs/architecture.md` 的 `BUILDER` 层，不被现有翻译运行时导入。

## 1. 数据基线与实测性能

| 指标 | 实测值 | 目标门槛 | 结论 |
| --- | --- | --- | --- |
| 数据源版本 | Global Release `3.8.0` / Resource `3.8.9` / CL `9436312` | — | 20 张目标配置表缺失 0 张 |
| MultiText 总键数 | `342,381`（`zh-Hans` / `zh-Hant` / `en` 同序 1:1，含 `RedirectDbIndex == 1` 懒加载还原） | — | 有效双语对齐非空行 `289,596` |
| 峰值 RSS（`/usr/bin/time -v`） | `439,032 KiB`（`428.7 MiB` / `0.42 GiB`） | `≤ 1.0 GiB` | 达标（留余 > 57%） |
| 总耗时（wall clock） | `14.81 s`（探针内档案 `1.807 s` + 挖掘 `11.968 s`） | 单遍流式 | 达标 |
| 产物总磁盘体积 | `13,628,834 B`（`13.00 MiB`） | `≤ 40 MB` | 达标 |

产物明细（本地输出于 `<USER_LOCAL_EVAL_DIR>/w1-2-artifacts/`，不入 git）：

| 文件 | 字节数 | 说明 |
| --- | --- | --- |
| `entity_cards.jsonl` | `8,444,954` | `4,007` 张三层官方实体知识卡 |
| `zh_hant_aliases.jsonl` | `431,128` | `2,555` 条原生 `zh-Hant != zh-Hans` 映射 |
| `mined_knowledge.sqlite` | `4,698,112` | `surface_prior` + `senses` + `phrases` + `metadata` |
| `audit_samples.json` | `54,640` | 随机抽检样本（`seed=20261220`，各 50 条） |

## 2. 原生 `zh-Hant` 1:1 对齐与繁简差异统计

全程按 TextMap key 精确 1:1 流式对齐 `Textmaps/zh-Hant/multi_text/MultiText.json`，不使用简繁转换库；对 `RedirectDbIndex == 1` 的行按同语种懒加载 `multi_text_1sthalf/MultiText.json` 还原真实文本，未解析或纯 `*` 掩码行直接跳过。

- 全量对齐双语非空键：`292,879`（其中 `zh-Hant` 非空 `292,330`，缺失 `549`）
- 全量键繁简不同：`266,868 / 292,330`（`91.29%`；修复 `RedirectDbIndex == 1` 前因 `"*****"` 掩码误算为相同）
- 核心实体名繁简不同：`1,444 / 1,993`（`72.45%`）
- `mined_knowledge.sqlite` 残留纯 `*` 掩码行：`senses=0`、`surface_prior=0`

按实体类型细分（`entity_cards.jsonl` 含双语 `zh-Hans`/`zh-Hant` 名称的记录）：

| `entity_type` | 总数 | 繁简不同 | 差异比例 |
| --- | --- | --- | --- |
| `resonator` | 137 | 53 | 38.69% |
| `resonance_ability` | 65 | 46 | 70.77% |
| `combat_skill` | 606 | 501 | 82.67% |
| `outfit` | 82 | 53 | 64.63% |
| `term` | 668 | 502 | 75.15% |
| `country` | 5 | 3 | 60.00% |
| `geography` | 48 | 34 | 70.83% |
| `monster` | 69 | 55 | 79.71% |
| `echo` | 47 | 35 | 74.47% |
| `animal` | 20 | 8 | 40.00% |
| `item` | 139 | 67 | 48.20% |
| `player_title` | 84 | 72 | 85.71% |
| `lore_term` | 23 | 15 | 65.22% |
| `cv` | 228 | 65 | 28.51% |
| `lore_doc` | 751 | 685 | 91.21% |
| `lore_item` | 171 | 145 | 84.80% |
| `lore_story` | 285 | 234 | 82.11% |
| `lore_tip` | 446 | 325 | 72.87% |
| `plot_quest` | 97 | 85 | 87.63% |

## 3. 离线挖掘产物统计

单遍流式扫描 `289,596` 条非空清洗后对齐行产出：

- **`surface_prior`**：`3,223` 行（非声优语境先验 `2,930` 行 + 声优负样本护盾 `293` 行，`cv_name` 全部强制 `prior = 0.0`）。`zh-Hans` 与 `zh-Hant != zh-Hans` 目标拆分两套索引分别匹配各自语种文本（避免繁简同形双计），恢复 `1,243` 条此前因仅扫 `zh-Hans` 而丢失的繁体先验（如 `聲骸 -> Echo` `3,021/4,930 = 0.613`、`共鳴者 -> Resonator` `1,096/1,978 = 0.554`、`鳴式 -> Threnodian` `833/940 = 0.886`、`悲鳴 -> Lament` `568/614 = 0.925`）。
- **`senses`**：`25,795` 行，覆盖 `3,344` 个多译名表面形式与 `8,446` 个多 `field_role` 表面形式（保留竞争义项，不强选首义）。已补齐 `Country_` -> `("Country", "country")` 并仅按 `senses` 实际分桶角色判 `is_multi_role`，消除两套 `field_role` 命名不一致导致的误标（多角色表面形式 `8,561 -> 8,446`）。
- **`phrases`**：从档案/百科文本提取 `3,619` 个中文候选 n-gram、`2,944` 个英文候选 n-gram、`35,000` 个共现对，经全量语料 Dice（`≥ 0.30`）、PMI（`≥ 4.0`）、共现（`≥ 2`）及中英双向最大跨度剪枝后保留 `2,088` 条高质量复合表达。

## 4. 抽检核验（`seed=20261220`）

### 4.1 50 个随机多译名表面形式的义项标签核验

- 池规模：`3,344` 个多译名表面形式，随机抽检 `50` 个（共 `173` 条示例 key 标签校验）。
- 往返一致性自检 `key_family_roundtrip_consistent`：`173 / 173`（`1.0`，仅验证示例 key 经 `classify_key_family` 重算与落盘字段一致，非外部标注准确率）。
- 人工逐条语义复核：`46 / 50`（`92.0%`）细粒度角色完全贴合（`other` 作为诚实兜底不计误标）；其余 `4` 条（`好嘞！`、`呼……终于……`、`没见过。`、`需要帮助吗？`）来自 `Entity_*` / `NPC_*` key，来源表族准确，但上游将该类 NPC 交互对白放在实体表内，当前统一标为 `world_entity` 偏宽。

### 4.2 50 个随机低先验表面形式误挂核查

- 池规模：`261` 条（非 `cv_name`、`total_count >= 5`、`prior <= 0.25`），随机抽检 `50` 条。
- 主要类别分为三类，均符合 `surface_prior` 降噪预期：
  1. **日常高频词撞名故事/物品/词条标题**：如 `礼物 -> A Gift`、`家人 -> Her Family`、`阴影 -> Her Shadow`、`一个问题 -> A Question`、`低语 -> The Whisper`、`移除 -> Remove`、`专注 -> Divergent`。
  2. **任务目标或技能短词在正文中多义/改写**：如 `前往黑海岸 -> Go to the Black Shores`、`继续前进 -> Continue onward`、`抓拍 -> Snapshot`、`铭记 -> Remembrance`。
  3. **英文复数/括号后缀或引号差异导致严格词界计数偏保守**：如 `贝币 -> Shell Credit`（正文多作 `Shell Credits`）、`刺玫菇 -> Roseshroom (Mature)`（正文省略括号后缀）、`悲鳴 -> "The Lament"`（`loading_tip` 标题带引号，而 `glossary_term` `悲鳴 -> Lament` 为 `0.925`）。W1-3 消费时可将此类低先验项作为“需上下文确认而非强锁”信号。

## 5. 通用机制覆盖核验（无硬编码特例）

本实现不含任何针对特定角色名、术语或样本的白名单、黑名单或特例正则，全部依赖官方表 schema 与语料统计自然覆盖：

1. **同名多 `field_role` 分立**：`entity_cards.jsonl` 共出现 `104` 个跨字段同名冲突；其中 `FavorRoleInfo.TalentName`（`resonance_ability`）与 `Skill.SkillName`（`combat_skill`）自动分立为独立卡片（如 `暴风雨`、`记忆宫殿`），互不覆盖。
2. **复合身份与设定短语**：从 `role_bio` 等档案文本自然挖出并经全量语料 Dice/PMI 核验出 `祀声之人 -> votary of the voice`、`星炬学院 -> startorch academy`、`玄方城 -> xuanfang hold`、`深空联合 -> spacetrek collective`、`黑海岸 -> black shores`、`黎那汐塔 -> rinascita` 等表达。
3. **角色关联强类型边与短词**：`65` 名可玩角色（`RoleType == 1`）完整关联 `has_resonance_ability`（`65`）、`has_combat_skill`（`650`，已排除 `RoleType != 1` 占位条目复用 `SkillId` 造成的误连）、`has_lore_item`（`456`）、`has_outfit`（`82`）、`belongs_to_country`（`65`）、`belongs_to_faction`（`65`）、`pronoun_from_sex`（`65`）、`voiced_by`（`260`）以及 `<te href=...>` 提取的 `references_term`（`1,478`）。
4. **声优负样本护盾**：从 `FavorRoleInfo` 的 `CVNameCn/Jp/Ko/En` 自动提取 `228` 名声优卡片，写入 `surface_prior` 共 `293` 条简繁/英行，`field_family='cv_name'` 且全部 `prior = 0.0`。
5. **精简三层卡片渲染预算**：抽样渲染 `resonator`、`resonance_ability`、`combat_skill`、`outfit`、`geography`、`echo` 六类卡片，全部满足 `≤ 12` 行且 `≤ 600` 字符（实测 `4–10` 行、`163–599` 字符）。

## 6. Entity Card JSONL Schema（`wuwaterm.entity_card.v1`）

每行一个 UTF-8 JSON 对象：

```json
{
  "schema_version": "wuwaterm.entity_card.v1",
  "card_id": "role:1402",
  "entity_type": "resonator",
  "field_role": "resonator",
  "source_table": "BinData/role/roleinfo.json+BinData/favor/favorroleinfo.json",
  "source_id": 1402,
  "names": {
    "zh-Hans": "秧秧",
    "zh-Hant": "秧秧",
    "en": "Yangyang"
  },
  "aliases": [
    {"lang": "zh-Hans", "text": "风声羽息", "field_role": "role_nickname"}
  ],
  "semantics": [
    {
      "field_role": "role_bio",
      "source_key": "FavorRoleInfo_1402_Info",
      "zh-Hans": "……",
      "zh-Hant": "……",
      "en": "……"
    }
  ],
  "relations": [
    {"type": "has_resonance_ability", "target": "talent:1402", "label_zh": "风声流息", "label_en": "Breath of Winds"},
    {"type": "pronoun_from_sex", "target": "pronoun:she/her", "label_zh": "女", "label_en": "Female"}
  ],
  "textmap_keys": {
    "name": "RoleInfo_1402_Name",
    "nickname": "RoleInfo_1402_NickName"
  },
  "metadata": {
    "role_type": 1,
    "quality_id": 4,
    "element_id": 4,
    "weapon_type": 2
  }
}
```

字段约束：

- `schema_version`：固定为 `"wuwaterm.entity_card.v1"`，读取时严格校验。
- `card_id`：全局唯一 `<prefix>:<id>`（如 `role:`、`talent:`、`skill:`、`skin:`、`lore_story:`、`lore_item:`、`loading_tip:`、`geography:`、`echo:`、`monster:`、`animal:`、`handbook_item:`、`infodisplay:`、`title:`、`plot_quest:`、`country:`、`term:`、`cv:`），允许同名实体跨 `field_role` 共存。
- `entity_type` / `field_role`：Layer 2 语义角色标签（如 `resonator`、`resonance_ability`、`combat_skill`、`cv_name`、`outfit`、`handbook_noun`、`glossary_term`）。
- `names`：Layer 1 官方名称映射（键取 `zh-Hans`、`zh-Hant`、`en` 中非空且通过脏值过滤者）。
- `aliases`：附加别名数组，元素含 `lang`、`text`、`field_role`（如 `role_nickname`、`outfit_subtitle`、`item_name`）。
- `semantics`：Layer 2 结构化释义数组，元素含 `field_role`、`source_key` 与清洗后的多语言文本（单段截断上限 `1200` 字符，保留段落换行，剥离 `<te>` 标签保留文本）。`plot_steps` 按步骤索引严格三语对齐，某语种缺失步骤保留空位不前移顶替。
- `relations`：Layer 3 强类型关系数组，元素含 `type`、`target`，可选 `label_zh`、`label_en`。关系类型含 `has_resonance_ability` / `ability_of`、`has_combat_skill` / `skill_of`、`has_lore_item` / `lore_of`、`has_outfit` / `outfit_of`、`has_echo`、`belongs_to_country`、`belongs_to_faction`、`pronoun_from_sex`、`voiced_by`、`variant_of`、`references_term`。
- `textmap_keys` / `metadata`：原始 TextMap 键追溯与源表结构属性（如 `cv` 卡含 `prior: 0.0`）。

## 7. 复现命令

```bash
/usr/bin/time -v .venv/bin/python scripts/probe_knowledge_supply.py \
  --data-root data/wutheringdata \
  --output-dir ~/.local/share/wuwaterm-eval/w1-2-artifacts \
  --seed 20261220 --sample-size 50
```
