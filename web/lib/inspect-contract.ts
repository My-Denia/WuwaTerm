import type { KNOWLEDGE_INSPECT_PROVENANCES, KNOWLEDGE_INSPECT_STATUSES } from './knowledge-inspect.js';

// Shared display subset of validated inspect responses and legacy terms/query results.
export type InspectDisplay = {
  provenance: (typeof KNOWLEDGE_INSPECT_PROVENANCES)[number] | null;
  knowledge_status: (typeof KNOWLEDGE_INSPECT_STATUSES)[number];
  official: {
    zh: string;
    en: string;
    category: string;
    ja?: string | null;
    ko?: string | null;
    dictionary?: { source_game_version: string | null };
  } | null;
  dossiers: Array<{
    card_id: string;
    entity_type: string;
    zh: string;
    en: string;
    summary: string;
    pronoun?: string;
    relations?: Array<{ relation_type: string; label_zh: string; label_en: string }>;
  }>;
  senses: Array<{
    surface: string;
    en_norm: string;
    field_role: string;
    occurrence_count: number;
    is_multi_translation: boolean;
    is_multi_role: boolean;
  }>;
  phrases: Array<{ phrase_zh: string; phrase_en: string; support: number }>;
  relations: Array<{
    relation_type: string;
    related_entity_id: string;
    source_file: string;
    related_zh: string;
    related_en: string;
  }>;
  examples: Array<{
    text_key: string;
    zh: string;
    en: string;
    dialogue?: {
      speaker_zh: string | null;
      speaker_en: string | null;
      previous_zh: string | null;
      previous_en: string | null;
      following_zh: string | null;
      following_en: string | null;
    } | null;
  }>;
  examples_available: boolean;
  truncated?: boolean;
};
