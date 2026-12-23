import type { UiLanguage } from './ui-language';

// Display labels for dictionary keys the service already sends.
// Chinese category and reason words match the desktop client
// (client/src/wuwaterm_client/strings.py). Lookup is exact: spaces,
// case, and unknown keys stay untouched so callers can keep escaping them.

const CATEGORY_LABELS: Record<string, Record<UiLanguage, string>> = {
  core_term: { zh: '核心术语', en: 'Core term' },
  resonator: { zh: '共鸣者', en: 'Resonator' },
  weapon: { zh: '武器', en: 'Weapon' },
  echo: { zh: '声骸', en: 'Echo' },
  skill: { zh: '技能', en: 'Skill' },
  sonata_effect: { zh: '合鸣效果', en: 'Sonata effect' },
  location: { zh: '地区', en: 'Location' },
  item: { zh: '物品', en: 'Item' },
  speaker: { zh: '角色', en: 'Speaker' },
};

const ENTITY_LABELS: Record<string, Record<UiLanguage, string>> = {
  ...CATEGORY_LABELS,
  term: { zh: '术语', en: 'Term' },
  country: { zh: '国家', en: 'Country' },
  area: { zh: '区域', en: 'Area' },
  element: { zh: '属性', en: 'Attribute' },
  influence: { zh: '势力', en: 'Faction' },
  role_tag: { zh: '角色标签', en: 'Character tag' },
  resonant_chain: { zh: '共鸣链', en: 'Resonance Chain' },
  resonance_ability: { zh: '共鸣能力', en: 'Resonance ability' },
  cv: { zh: '配音', en: 'Voice actor' },
  combat_skill: { zh: '战斗技能', en: 'Combat skill' },
  lore_story: { zh: '背景故事', en: 'Background story' },
  lore_item: { zh: '背景物品', en: 'Lore item' },
  lore_term: { zh: '世界观术语', en: 'Lore term' },
  lore_doc: { zh: '文献', en: 'Lore document' },
  lore_tip: { zh: '提示', en: 'Lore tip' },
  outfit: { zh: '服饰', en: 'Outfit' },
  geography: { zh: '地理', en: 'Geography' },
  echo_skill: { zh: '声骸技能', en: 'Echo skill' },
  sonata_fetter: { zh: '合鸣效果', en: 'Sonata effect' },
  monster: { zh: '怪物', en: 'Monster' },
  animal: { zh: '动物', en: 'Animal' },
  player_title: { zh: '玩家称号', en: 'Player title' },
  plot_quest: { zh: '剧情任务', en: 'Story quest' },
  weapon_passive: { zh: '武器被动技能', en: 'Weapon passive' },
  exploration_tool: { zh: '探索工具', en: 'Exploration tool' },
  concept: { zh: '概念', en: 'Concept' },
  faction: { zh: '势力', en: 'Faction' },
  character: { zh: '角色', en: 'Character' },
  place: { zh: '地点', en: 'Place' },
  organization: { zh: '组织', en: 'Organization' },
  lore: { zh: '世界观', en: 'Lore' },
  event: { zh: '事件', en: 'Event' },
  npc: { zh: '非玩家角色', en: 'NPC' },
  quest: { zh: '任务', en: 'Quest' },
  enemy: { zh: '敌人', en: 'Enemy' },
  boss: { zh: '首领', en: 'Boss' },
  material: { zh: '材料', en: 'Material' },
};

const REASON_LABELS: Record<string, Record<UiLanguage, string>> = {
  exact: { zh: '精确', en: 'Exact' },
  pinyin: { zh: '拼音全拼', en: 'Full pinyin' },
  'pinyin-abbrev': { zh: '拼音缩写', en: 'Pinyin abbreviation' },
  'pinyin-prefix': { zh: '拼音前缀', en: 'Pinyin prefix' },
  'pinyin-substring': { zh: '拼音包含', en: 'Pinyin substring' },
  fuzzy: { zh: '模糊', en: 'Fuzzy' },
  // Kept for the desktop client's vocabulary (src/wuwaterm_client/strings.py and ui/terms_view.py still map it to "低相关"); no current service path emits it.
  'low-score': { zh: '低相关', en: 'Low relevance' },
};

export const CATEGORY_LABEL_KEYS = Object.keys(CATEGORY_LABELS);
export const REASON_LABEL_KEYS = Object.keys(REASON_LABELS);

function labeled(table: Record<string, Record<UiLanguage, string>>, lang: UiLanguage, value: string): string {
  return Object.prototype.hasOwnProperty.call(table, value) ? table[value][lang] : value;
}

export function categoryLabel(lang: UiLanguage, value: string): string {
  return labeled(CATEGORY_LABELS, lang, value);
}

/** Several categories of one term, in the list punctuation of the interface language. */
export function categoryList(lang: UiLanguage, values: readonly string[]): string {
  return values.map(value => categoryLabel(lang, value)).join(lang === 'zh' ? '、' : ', ');
}

export function entityTypeLabel(lang: UiLanguage, value: string): string {
  return labeled(ENTITY_LABELS, lang, value);
}

export function reasonLabel(lang: UiLanguage, value: string): string {
  return labeled(REASON_LABELS, lang, value);
}

/** Same separators as the Markdown report's label/value colon. */
export function labelJoiner(lang: UiLanguage): string {
  return lang === 'zh' ? '：' : ': ';
}
