'use client';

import { FormEvent, useState } from 'react';
import {
  resolveEntityProfileEditIndex,
  totalEntityProfileScalars,
  type EntityProfile,
  type EntityProfileEditTarget,
  type EntityProfilePronoun,
  type EntityProfileValidationErrorCode,
} from '../../../lib/document-anchor';
import {
  DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS,
  LONG_DOC_LEDGER_LIMITS,
} from '../../../lib/knowledge-query.js';
import { entityProfileNameKey } from '../../../lib/manuscript.js';
import { fill, msg } from '../../../lib/messages';
import type { UiLanguage } from '../../../lib/ui-language';

type ProfileDraft = {
  name: string;
  rendering: string;
  pronoun: EntityProfilePronoun;
  address: string;
};

type Feedback = { kind: 'notice' | 'error'; text: string } | null;

const BLANK_DRAFT: ProfileDraft = {
  name: '',
  rendering: '',
  pronoun: '',
  address: '',
};

type Props = {
  lang: UiLanguage;
  profiles: readonly EntityProfile[];
  longDocLedgerOn: boolean;
  capabilitiesLoaded: boolean;
  resetSignal: number;
  onUpsert: (
    input: { name: string; rendering?: string; pronoun?: string; address?: string },
    editingIndex: number | null,
  ) => { ok: true; profiles: readonly EntityProfile[]; totalScalars: number } | { ok: false; code: EntityProfileValidationErrorCode; max?: number };
  onRemove: (index: number) => boolean;
  onClear: () => void;
};

/**
 * Compact card for manuscript character profiles (`long-doc-ledger-v1`, Core ADR 0026).
 * Up to 6 entries / 180 Unicode scalars; saved with `.wuwaterm` (v7) workfiles, cleared when the manuscript is cleared or replaced, and never written to browser storage.
 */
export function EntityProfilesCard({
  lang,
  profiles,
  longDocLedgerOn,
  capabilitiesLoaded,
  resetSignal,
  onUpsert,
  onRemove,
  onClear,
}: Props) {
  const m = msg(lang);
  const ep = m.entityProfiles;
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<ProfileDraft>(BLANK_DRAFT);
  const [editingTarget, setEditingTarget] = useState<EntityProfileEditTarget | null>(null);
  const [feedback, setFeedback] = useState<Feedback>(null);
  const [resetSeen, setResetSeen] = useState(resetSignal);
  const [profilesSeen, setProfilesSeen] = useState(profiles);

  let activeTarget = editingTarget;
  if (resetSeen !== resetSignal) {
    setResetSeen(resetSignal);
    setProfilesSeen(profiles);
    setDraft(BLANK_DRAFT);
    setEditingTarget(null);
    setFeedback(null);
    activeTarget = null;
  } else if (profilesSeen !== profiles) {
    setProfilesSeen(profiles);
    if (activeTarget !== null && resolveEntityProfileEditIndex(profiles, activeTarget) === null) {
      setEditingTarget(null);
      setDraft(BLANK_DRAFT);
      setFeedback(null);
      activeTarget = null;
    }
  }

  const resolvedEditingIndex = activeTarget !== null ? resolveEntityProfileEditIndex(profiles, activeTarget) : null;
  const usedScalars = totalEntityProfileScalars(profiles);
  const atLimit = resolvedEditingIndex === null && profiles.length >= LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles;
  const editingProfile = resolvedEditingIndex !== null ? profiles[resolvedEditingIndex] ?? null : null;

  function submit(event: FormEvent) {
    event.preventDefault();
    const liveIndex = activeTarget !== null ? resolveEntityProfileEditIndex(profiles, activeTarget) : null;
    if (activeTarget !== null && liveIndex === null) {
      setEditingTarget(null);
      setDraft(BLANK_DRAFT);
      setFeedback(null);
      return;
    }
    const result = onUpsert(draft, liveIndex);
    if (!result.ok) {
      const template = ep.errors[result.code] ?? ep.errors.invalid_chars;
      setFeedback({ kind: 'error', text: fill(template, { max: result.max ?? 0 }) });
      return;
    }
    setFeedback({ kind: 'notice', text: liveIndex === null ? ep.notices.added : ep.notices.updated });
    setEditingTarget(null);
    setDraft(BLANK_DRAFT);
  }

  function startEdit(index: number) {
    const target = profiles[index];
    if (!target) return;
    setEditingTarget({
      nameKey: entityProfileNameKey(target.name),
      snapshot: { ...target },
    });
    setDraft({
      name: target.name,
      rendering: target.rendering,
      pronoun: target.pronoun,
      address: target.address,
    });
    setFeedback(null);
  }

  function cancelEdit() {
    setEditingTarget(null);
    setDraft(BLANK_DRAFT);
    setFeedback(null);
  }

  function handleRemove(index: number) {
    const removingCurrent = resolvedEditingIndex === index;
    if (!onRemove(index)) return;
    if (removingCurrent) {
      setEditingTarget(null);
      setDraft(BLANK_DRAFT);
    }
    setFeedback({ kind: 'notice', text: ep.notices.removed });
  }

  function handleClear() {
    onClear();
    setEditingTarget(null);
    setDraft(BLANK_DRAFT);
    setFeedback({ kind: 'notice', text: ep.notices.cleared });
  }

  return <section
    className="my-terms entity-profiles"
    data-open={open ? 'true' : 'false'}
    data-testid="entity-profiles-card"
    aria-labelledby="entity-profiles-title"
  >
    <div className="lookup-heading">
      <h2 id="entity-profiles-title">{ep.title}</h2>
      <button
        type="button"
        className="text-button"
        aria-expanded={open}
        aria-controls="entity-profiles-body"
        onClick={() => setOpen(value => !value)}
      >
        {open ? m.workspace.lookupHide : m.workspace.lookupShow}
      </button>
    </div>
    <p className="my-terms-counts" data-testid="entity-profiles-summary">
      {fill(ep.summary, {
        count: profiles.length,
        maxCount: LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfiles,
        scalars: usedScalars,
        maxScalars: LONG_DOC_LEDGER_LIMITS.documentAnchorEntityProfileScalars,
      })}
    </p>
    {capabilitiesLoaded && !longDocLedgerOn && (
      <p className="entity-profiles-unsupported" data-testid="entity-profiles-unsupported" role="note">
        {ep.unsupportedNotice}
      </p>
    )}
    <div id="entity-profiles-body" hidden={!open}>
      <p className="field-hint my-terms-note">{ep.sessionNote}</p>
      {feedback && (
        <div
          className={feedback.kind === 'error' ? 'my-terms-feedback my-terms-error' : 'my-terms-feedback'}
          role={feedback.kind === 'error' ? 'alert' : 'status'}
        >
          <span>{feedback.text}</span>
        </div>
      )}

      {profiles.length === 0 ? (
        <p className="lookup-empty">{ep.listEmpty}</p>
      ) : (
        <>
          <ul className="my-terms-list" data-testid="entity-profiles-list">
            {profiles.map((profile, index) => {
              const metaParts: string[] = [];
              if (profile.pronoun) {
                metaParts.push(fill(ep.metaPronoun, { pronoun: ep.pronouns[profile.pronoun] ?? profile.pronoun }));
              }
              if (profile.address) {
                metaParts.push(fill(ep.metaAddress, { address: profile.address }));
              }
              return <li key={entityProfileNameKey(profile.name)}>
                <div className="term-pair">
                  <strong>{profile.name}</strong>
                  {profile.rendering && <span>{profile.rendering}</span>}
                </div>
                {metaParts.length > 0 && <p className="my-terms-meta">{metaParts.join(' · ')}</p>}
                <div className="finding-actions">
                  <button type="button" className="text-button" onClick={() => startEdit(index)}>
                    {ep.edit}<span className="visually-hidden"> {profile.name}</span>
                  </button>
                  <button type="button" className="text-button" onClick={() => handleRemove(index)}>
                    {ep.remove}<span className="visually-hidden"> {profile.name}</span>
                  </button>
                </div>
              </li>;
            })}
          </ul>
          <div className="my-terms-actions">
            <button type="button" className="secondary-button" onClick={handleClear}>{ep.clearAll}</button>
          </div>
        </>
      )}

      <form className="my-terms-form" onSubmit={submit} aria-labelledby="entity-profiles-form-title">
        <h3 id="entity-profiles-form-title">
          {editingProfile ? fill(ep.editTitle, { name: editingProfile.name }) : ep.addTitle}
        </h3>
        <div className="entity-profiles-grid">
          <div>
            <label htmlFor="entity-profile-name">{ep.fieldName}</label>
            <input
              id="entity-profile-name"
              value={draft.name}
              placeholder={ep.fieldNamePlaceholder}
              autoComplete="off"
              onChange={e => setDraft({ ...draft, name: e.target.value })}
            />
          </div>
          <div>
            <label htmlFor="entity-profile-rendering">{ep.fieldRendering}</label>
            <input
              id="entity-profile-rendering"
              value={draft.rendering}
              placeholder={ep.fieldRenderingPlaceholder}
              autoComplete="off"
              onChange={e => setDraft({ ...draft, rendering: e.target.value })}
            />
          </div>
          <div>
            <label htmlFor="entity-profile-pronoun">{ep.fieldPronoun}</label>
            <select
              id="entity-profile-pronoun"
              value={draft.pronoun}
              onChange={e => setDraft({ ...draft, pronoun: e.target.value as EntityProfilePronoun })}
            >
              {DOCUMENT_ANCHOR_ENTITY_PROFILE_PRONOUNS.map(value => (
                <option key={value || 'none'} value={value}>{ep.pronouns[value] ?? value}</option>
              ))}
            </select>
          </div>
          <div>
            <label htmlFor="entity-profile-address">{ep.fieldAddress}</label>
            <input
              id="entity-profile-address"
              value={draft.address}
              placeholder={ep.fieldAddressPlaceholder}
              autoComplete="off"
              onChange={e => setDraft({ ...draft, address: e.target.value })}
            />
          </div>
        </div>
        <div className="my-terms-actions">
          <button type="submit" disabled={atLimit}>{resolvedEditingIndex === null ? ep.add : ep.update}</button>
          {resolvedEditingIndex !== null && (
            <button type="button" className="secondary-button" onClick={cancelEdit}>{ep.cancelEdit}</button>
          )}
        </div>
      </form>
    </div>
  </section>;
}
