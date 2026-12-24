// Session character profiles (`long-doc-ledger-v1`, Core ADR 0026): validation in the card editor, the form a manuscript
// file keeps and the form a translation request sends. Core renders them into its prompts.
import {
  DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS,
  LONG_DOC_LEDGER_LIMITS,
  USER_MEMORY_CONTEXT_LIMITS,
} from './knowledge-query.js';
import { entityProfileNameKey } from './manuscript.js';
import { LONE_SURROGATE, cleanControlText, clipScalars, scalarCount } from './text-surface-helpers.ts';

export type EntityProfilePronoun = '' | 'he' | 'she' | 'it' | 'they';

export type EntityProfile = {
  name: string;
  rendering: string;
  pronoun: EntityProfilePronoun;
  address: string;
};

export type EntityProfilePayload = {
  name: string;
  rendering?: string;
  pronoun?: EntityProfilePronoun;
  address?: string;
};

export type EntityProfileValidationErrorCode =
  | 'name_required'
  | 'name_too_long'
  | 'rendering_too_long'
  | 'address_too_long'
  | 'invalid_pronoun'
  | 'invalid_chars'
  | 'duplicate_name'
  | 'limit_reached'
  | 'budget_exceeded';

export type EntityProfileValidationResult =
  | { ok: true; profile: EntityProfile; totalScalars: number }
  | { ok: false; code: EntityProfileValidationErrorCode; max?: number };

// Matches Python `str.strip()` edge whitespace (JS `\s` plus U+001C..U+001F and U+0085 NEL)
// so trimmed fields always satisfy Core and BFF `UNICODE_EDGE_BLANK` checks.
const UNICODE_EDGE_TRIM_RE = /^[\s\u001c-\u001f\u0085]+|[\s\u001c-\u001f\u0085]+$/gu;

function trimUnicode(text: string): string {
  return text.replace(UNICODE_EDGE_TRIM_RE, '');
}

function isEntityProfilePronoun(value: unknown): value is EntityProfilePronoun {
  return typeof value === 'string' && (DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS as readonly string[]).includes(value);
}

export function entityProfileScalarCount(
  profile: Pick<EntityProfilePayload, 'name' | 'rendering' | 'pronoun' | 'address'>,
): number {
  return scalarCount(profile.name)
    + scalarCount(profile.rendering ?? '')
    + scalarCount(profile.pronoun ?? '')
    + scalarCount(profile.address ?? '');
}

export function totalEntityProfileScalars(profiles: readonly EntityProfile[]): number {
  let total = 0;
  for (const profile of profiles) {
    total += entityProfileScalarCount(profile);
  }
  return total;
}

export type EntityProfileEditTarget = {
  /** Frozen SPEC name key (`entityProfileNameKey(profile.name)`) of the card when editing began. */
  nameKey: string;
  /** Exact snapshot of the card when editing began; prevents overwriting a card altered by undo/redo. */
  snapshot: EntityProfile;
};

export function sameEntityProfile(a: EntityProfile, b: EntityProfile): boolean {
  return a.name === b.name
    && a.rendering === b.rendering
    && a.pronoun === b.pronoun
    && a.address === b.address;
}

/**
 * Relocates an active edit target in `profiles` by its frozen SPEC name key and original snapshot.
 * Returns the live array index only when exactly one entry matches both identity and snapshot;
 * returns `null` if the card was deleted, altered underneath the form, or cannot be uniquely matched.
 */
export function resolveEntityProfileEditIndex(
  profiles: readonly EntityProfile[],
  target: EntityProfileEditTarget | null,
): number | null {
  if (!target) return null;
  let matchIndex: number | null = null;
  for (let i = 0; i < profiles.length; i += 1) {
    const entry = profiles[i]!;
    if (entityProfileNameKey(entry.name) !== target.nameKey) continue;
    if (!sameEntityProfile(entry, target.snapshot)) return null;
    if (matchIndex !== null) return null;
    matchIndex = i;
  }
  return matchIndex;
}

/**
 * Normalizes entity profiles for `.wuwaterm` v7 serialization: trims SPEC edge blanks on text
 * fields and rebuilds the exact four keys without dropping or deduplicating entries (so the
 * container validator still fails closed on invalid or colliding input).
 */
export function normalizeEntityProfilesForSave(profiles: readonly EntityProfile[]): EntityProfile[] {
  return profiles.map(profile => ({
    name: typeof profile.name === 'string' ? trimUnicode(profile.name) : profile.name,
    rendering: typeof profile.rendering === 'string' ? trimUnicode(profile.rendering) : profile.rendering,
    pronoun: profile.pronoun,
    address: typeof profile.address === 'string' ? trimUnicode(profile.address) : profile.address,
  }));
}

/**
 * Trims and validates one character profile draft against Core ADR 0026, BFF bounds,
 * and the frozen `.wuwaterm` v7 file identity key (`contracts/manuscript-v7/SPEC.md`).
 */
export function validateEntityProfileDraft(
  draft: { name: string; rendering?: string; pronoun?: string; address?: string },
  existing: readonly EntityProfile[],
  editingIndex: number | null = null,
): EntityProfileValidationResult {
  const rawName = draft.name ?? '';
  const rawRendering = draft.rendering ?? '';
  const rawPronoun = draft.pronoun ?? '';
  const rawAddress = draft.address ?? '';
  for (const raw of [rawName, rawRendering, rawAddress]) {
    if (raw.includes('\u0000') || LONE_SURROGATE.test(raw)) {
      return { ok: false, code: 'invalid_chars' };
    }
  }
  if (!isEntityProfilePronoun(rawPronoun)) {
    return { ok: false, code: 'invalid_pronoun' };
  }
  const name = trimUnicode(rawName);
  const rendering = trimUnicode(rawRendering);
  const address = trimUnicode(rawAddress);
  if (!name) {
    return { ok: false, code: 'name_required' };
  }
  if (scalarCount(name) > USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity) {
    return { ok: false, code: 'name_too_long', max: USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity };
  }
  if (scalarCount(rendering) > USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide) {
    return { ok: false, code: 'rendering_too_long', max: USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide };
  }
  if (scalarCount(address) > LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress) {
    return { ok: false, code: 'address_too_long', max: LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress };
  }
  const normalizedName = entityProfileNameKey(name);
  const isEditing = editingIndex !== null && Number.isInteger(editingIndex) && editingIndex >= 0 && editingIndex < existing.length;
  for (let i = 0; i < existing.length; i += 1) {
    if (isEditing && i === editingIndex) continue;
    if (entityProfileNameKey(existing[i]!.name) === normalizedName) {
      return { ok: false, code: 'duplicate_name' };
    }
  }
  if (!isEditing && existing.length >= LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles) {
    return { ok: false, code: 'limit_reached', max: LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles };
  }
  const profile: EntityProfile = { name, rendering, pronoun: rawPronoun, address };
  const nextList = isEditing
    ? existing.map((item, idx) => (idx === editingIndex ? profile : item))
    : [...existing, profile];
  const totalScalars = totalEntityProfileScalars(nextList);
  if (totalScalars > LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars) {
    return { ok: false, code: 'budget_exceeded', max: LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars };
  }
  return { ok: true, profile, totalScalars };
}

/**
 * Clamps and projects character profiles to the wire shape accepted by Core & BFF
 * (at most 6 entries and 180 profile scalars).
 * Omits empty optional fields, matching Core `EntityProfile.as_prompt_dict()`.
 */
export function sanitizeEntityProfiles(
  rawProfiles: readonly EntityProfilePayload[] | null | undefined,
): EntityProfilePayload[] {
  if (!Array.isArray(rawProfiles) || rawProfiles.length === 0) return [];
  const out: EntityProfilePayload[] = [];
  const seen = new Set<string>();
  let profileScalars = 0;
  for (const item of rawProfiles) {
    if (out.length >= LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles) break;
    if (!item || typeof item.name !== 'string') continue;
    const name = trimUnicode(clipScalars(cleanControlText(item.name), USER_MEMORY_CONTEXT_LIMITS.documentAnchorEntity));
    if (!name) continue;
    const key = name.toLowerCase();
    if (seen.has(key)) continue;
    const rendering = typeof item.rendering === 'string'
      ? trimUnicode(clipScalars(cleanControlText(item.rendering), USER_MEMORY_CONTEXT_LIMITS.documentAnchorRenderingSide))
      : '';
    const pronoun: EntityProfilePronoun = isEntityProfilePronoun(item.pronoun) ? item.pronoun : '';
    const address = typeof item.address === 'string'
      ? trimUnicode(clipScalars(cleanControlText(item.address), LONG_DOC_LEDGER_LIMITS.documentAnchorProfileAddress))
      : '';
    const cost = scalarCount(name) + scalarCount(rendering) + scalarCount(pronoun) + scalarCount(address);
    if (profileScalars + cost > LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars) break;
    seen.add(key);
    out.push({
      name,
      ...(rendering ? { rendering } : {}),
      ...(pronoun ? { pronoun } : {}),
      ...(address ? { address } : {}),
    });
    profileScalars += cost;
  }
  return out;
}
