'use client';

import { FormEvent, useDeferredValue, useEffect, useMemo, useRef, useState, type Dispatch, type SetStateAction } from 'react';
import {
  findOfficialTermCollision,
  officialTargetForDirection,
  type KnownOfficialTerm,
  type OfficialTermIndex,
} from '../../lib/consistency-lqa';
import { checkKey, checkOfficialTerm, recordCheck, type OfficialChecks } from '../../lib/check-official-term';
import { useRuntimeStore } from '../../lib/runtime-provider';
import { downloadFile } from '../../lib/download-file';
import { fill, msg } from '../../lib/messages';
import {
  MAX_TERMBASE_BYTES, MAX_TERMBASE_ENTRIES, MATCH_TEXT_LIMIT, TERMBASE_DIRECTION_VALUES, TERMBASE_FORMAT, TERMBASE_KIND_VALUES,
  TermbaseError, matchTermbase, nextEntryId, parseTermbaseBytes, serializeTermbase, shouldConfirmTermbaseDraftSeed, termbaseNow, validateTermbase,
} from '../../lib/termbase';
import type { Termbase, TermbaseDirection, TermbaseEntry, TermbaseKind } from '../../lib/termbase';
import {
  mergeTermbaseEntries,
  parseTermbaseCsvBytes,
  serializeTermbaseCsv,
  summarizeTermbaseImport,
  type ParseTermbaseCsvResult,
  type TermbaseCsvRowError,
} from '../../lib/termbase-csv';
import { TERMBASE_LIMITS } from '../../lib/generated/termbase-contract';
import { useUiLanguage } from './ui-language-context';

export type MyTermsDraft = { source: string; target: string; direction: TermbaseDirection | null; kind: TermbaseKind; note: string };
type Draft = MyTermsDraft;
type Feedback = { kind: 'notice' | 'error'; text: string; details?: string[] } | null;

export type MyTermsPersisted = {
  draft: MyTermsDraft;
  checks: OfficialChecks;
  editing: string | null;
  feedback: Feedback;
  pending: Termbase | null;
  pendingSeed: TermbaseDraftSeed | null;
  appliedSeed: { key: number; source: string; target: string } | null;
  seenSeed: number | null;
  seenFeedback: number | null;
};

export const INITIAL_MY_TERMS_PERSISTED: MyTermsPersisted = {
  checks: { revision: null, results: new Map() },
  draft: { source: '', target: '', direction: null, kind: 'community_term', note: '' },
  editing: null,
  feedback: null,
  pending: null,
  pendingSeed: null,
  appliedSeed: null,
  seenSeed: null,
  seenFeedback: null,
};

export type TermbaseDraftSeed = {
  key: number;
  source: string;
  target: string;
  direction: TermbaseDirection;
  kind: TermbaseKind;
  note?: string;
  feedback?: { kind: 'notice' | 'error'; text: string };
};

export type TermbaseExternalFeedback = {
  key: number;
  kind: 'notice' | 'error';
  text: string;
};

type Props = {
  active?: boolean;
  source: string;
  direction: TermbaseDirection;
  entries: TermbaseEntry[];
  setEntries: Dispatch<SetStateAction<TermbaseEntry[]>>;
  open?: boolean;
  onOpenChange?: (open: boolean) => void;
  onPreview?: (entry: TermbaseEntry) => void;
  draftSeed?: TermbaseDraftSeed | null;
  externalFeedback?: TermbaseExternalFeedback | null;
  /** Optional parent-owned state so unsaved form drafts survive quick <-> manuscript layout switches. */
  persisted?: MyTermsPersisted;
  onPersistedChange?: Dispatch<SetStateAction<MyTermsPersisted>>;
  /** Called with the exact entries snapshot after a clean file import or export (in-memory leave guard). */
  onSavedBaseline?: (entries: readonly TermbaseEntry[]) => void;
  dictionaryRevision: string | null;
  getDisplayBasis: () => { currentTermsDbRevision: string | null };
  /** Known official dictionary terms already observed in the current session (zero extra network requests). */
  knownOfficialTerms?: OfficialTermIndex | readonly KnownOfficialTerm[];
};

const BLANK: Draft = INITIAL_MY_TERMS_PERSISTED.draft;
const scalars = (text: string) => Array.from(text).length;
const LONE_SURROGATE = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?<![\uD800-\uDBFF])[\uDC00-\uDFFF]/;

/**
 * The personal term list stays in page memory, outside the manuscript, and clears on reload.
 * Editing and importing send no requests. Translation sends matching entries and notes only after
 * explicit opt-in and only to a backend that supports personal references.
 * Matches follow the current source text and direction. Import and export are explicit file actions.
 */
export function MyTerms({ active = true, onPreview, source, direction, entries, setEntries, open: controlledOpen, onOpenChange, draftSeed, externalFeedback, persisted, onPersistedChange, onSavedBaseline, knownOfficialTerms, dictionaryRevision, getDisplayBasis }: Props) {
  const { lang } = useUiLanguage();
  const runtime = useRuntimeStore();
  const t = msg(lang).termbase;
  const [localOpen, setLocalOpen] = useState(false);
  const open = controlledOpen ?? localOpen;
  const setOpen = (next: boolean | ((prev: boolean) => boolean)) => {
    const resolved = typeof next === 'function' ? next(open) : next;
    if (onOpenChange) onOpenChange(resolved);
    else setLocalOpen(resolved);
  };
  const [localState, setLocalState] = useState<MyTermsPersisted>(INITIAL_MY_TERMS_PERSISTED);
  const state = persisted ?? localState;
  const setState = onPersistedChange ?? setLocalState;
  const { draft, editing, feedback, pending, pendingSeed, appliedSeed, seenSeed, seenFeedback } = state;
  const setDraft = (next: Draft | ((prev: Draft) => Draft)) =>
    setState(prev => ({ ...prev, draft: typeof next === 'function' ? next(prev.draft) : next }));
  const setFeedback = (next: Feedback) => setState(prev => ({ ...prev, feedback: next }));
  const setPending = (next: Termbase | null) => setState(prev => ({ ...prev, pending: next }));
  const fileBox = useRef<HTMLInputElement>(null);
  const sourceInput = useRef<HTMLInputElement>(null);
  const targetInput = useRef<HTMLInputElement>(null);
  const keepSeedButton = useRef<HTMLButtonElement>(null);
  const lastFocusedAppliedSeedRef = useRef<number | null>(null);
  const lastFocusedPendingSeedRef = useRef<number | null>(null);
  const importAttemptRef = useRef(0);
  const entriesRef = useRef<TermbaseEntry[]>(entries);
  const mountedRef = useRef(true);

  useEffect(() => {
    entriesRef.current = entries;
  }, [entries]);

  useEffect(() => {
    mountedRef.current = true;
    return () => { mountedRef.current = false; };
  }, []);

  useEffect(() => {
    if (!draftSeed || draftSeed.key === seenSeed) return;
    setState(prev => {
      if (prev.seenSeed === draftSeed.key) return prev;
      if (shouldConfirmTermbaseDraftSeed(prev.draft, prev.editing, draftSeed, direction)) {
        return {
          ...prev,
          seenSeed: draftSeed.key,
          pendingSeed: draftSeed,
          feedback: null,
        };
      }
      return {
        ...prev,
        seenSeed: draftSeed.key,
        editing: null,
        pendingSeed: null,
        appliedSeed: { key: draftSeed.key, source: draftSeed.source, target: draftSeed.target },
        draft: {
          source: draftSeed.source,
          target: draftSeed.target,
          direction: draftSeed.direction,
          kind: draftSeed.kind,
          note: draftSeed.note ?? '',
        },
        ...(draftSeed.feedback ? { feedback: draftSeed.feedback } : {}),
      };
    });
  }, [draftSeed, seenSeed, direction, setState]);

  useEffect(() => {
    if (!externalFeedback || externalFeedback.key === seenFeedback) return;
    setState(prev => (prev.seenFeedback === externalFeedback.key ? prev : {
      ...prev,
      seenFeedback: externalFeedback.key,
      feedback: { kind: externalFeedback.kind, text: externalFeedback.text },
    }));
  }, [externalFeedback, seenFeedback, setState]);

  useEffect(() => {
    if (!active || !appliedSeed || !open || lastFocusedAppliedSeedRef.current === appliedSeed.key) return;
    lastFocusedAppliedSeedRef.current = appliedSeed.key;
    const sourceFitsLimit = scalars(appliedSeed.source) <= TERMBASE_LIMITS.source.max;
    const focusTarget = appliedSeed.source && !appliedSeed.target && sourceFitsLimit ? targetInput.current : sourceInput.current;
    focusTarget?.focus();
    focusTarget?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [active, appliedSeed, open]);

  useEffect(() => {
    if (!active || !pendingSeed || !open || lastFocusedPendingSeedRef.current === pendingSeed.key) return;
    lastFocusedPendingSeedRef.current = pendingSeed.key;
    keepSeedButton.current?.focus();
    keepSeedButton.current?.scrollIntoView({ block: 'nearest', inline: 'nearest' });
  }, [active, pendingSeed, open]);

  function confirmReplaceSeed() {
    setState(prev => {
      if (!prev.pendingSeed) return prev;
      const accepted = prev.pendingSeed;
      return {
        ...prev,
        editing: null,
        pendingSeed: null,
        appliedSeed: { key: accepted.key, source: accepted.source, target: accepted.target },
        draft: {
          source: accepted.source,
          target: accepted.target,
          direction: accepted.direction,
          kind: accepted.kind,
          note: accepted.note ?? '',
        },
        ...(accepted.feedback ? { feedback: accepted.feedback } : {}),
      };
    });
  }

  function keepCurrentDraft() {
    setState(prev => (prev.pendingSeed ? { ...prev, pendingSeed: null } : prev));
  }

  const laggingSource = useDeferredValue(active ? source : null);
  const deferredSource = laggingSource ?? source;
  const found = useMemo(() => active
    ? matchTermbase(entries, deferredSource, direction)
    : { matches: [], truncated: false }, [active, entries, deferredSource, direction]);
  const directionLabel = direction === 'en' ? t.directionEn : t.directionZh;
  const formDirection = draft.direction ?? direction;
  const results = state.checks.revision === dictionaryRevision ? state.checks.results : undefined;
  const draftKey = checkKey(draft.source, formDirection);
  const check = results?.get(draftKey);
  const [loadingBasisFor, setLoadingBasisFor] = useState<string | null>(null);
  const checking = loadingBasisFor === draftKey || typeof check === 'symbol';
  function collisionFor(entry: { source: string; direction: TermbaseDirection }) {
    const result = results?.get(checkKey(entry.source, entry.direction));
    return typeof result === 'object' ? result : findOfficialTermCollision(entry, knownOfficialTerms);
  }
  const draftOfficialCollision = draft.source.trim() ? collisionFor({ source: draft.source, direction: formDirection }) : null;
  const canCheck = !dictionaryRevision || check === 'failed' || (!draftOfficialCollision && check !== 'clear');

  async function checkDraft() {
    let revision = getDisplayBasis().currentTermsDbRevision;
    if (!revision) {
      setLoadingBasisFor(draftKey);
      await runtime.loadDictionaryBasis();
      revision = getDisplayBasis().currentTermsDbRevision;
      setLoadingBasisFor(null);
    }
    const request = Symbol();
    setState(prev => ({ ...prev, checks: recordCheck(prev.checks, revision, draftKey, request) }));
    const result = await checkOfficialTerm(draft.source, formDirection);
    setState(prev => ({ ...prev, checks: recordCheck(prev.checks, revision, draftKey, request, result) }));
    runtime.schedulePoolRefresh();
  }

  const renderOfficialCollision = (entry: { source: string; direction: TermbaseDirection }, collision: KnownOfficialTerm | null) => {
    if (!collision) return null;
    const officialTarget = officialTargetForDirection(collision, entry.direction);
    const note = officialTarget
      ? fill(t.officialCollisionNoteWithTarget, { official: officialTarget })
      : t.officialCollisionNote;
    return <p className="my-terms-official-collision" data-official-collision="true" role="note">
      <span className="rule-badge my-terms-official-badge">{t.officialCollisionBadge}</span>{' '}
      <span>{note}</span>
    </p>;
  };

  const pendingSummary = useMemo(
    () => (pending ? summarizeTermbaseImport(entries, pending.entries, knownOfficialTerms) : null),
    [pending, entries, knownOfficialTerms],
  );

  const notice = (text: string) => setFeedback({ kind: 'notice', text });
  const failure = (text: string, details?: string[]) => setFeedback({ kind: 'error', text, ...(details && details.length > 0 ? { details } : {}) });
  const errorText = (error: unknown) => {
    if (!(error instanceof TermbaseError)) return t.errors.importFailed;
    const base = (t.errors as Record<string, string>)[error.code] ?? t.errors.importFailed;
    return `${base}${error.detail ? ` (${error.detail})` : ''} ${t.errors.importFailed}`;
  };

  function formatCsvRowError(err: TermbaseCsvRowError): string {
    const fieldLabel = err.field === 'target'
      ? t.fieldTarget
      : err.field === 'direction'
        ? t.fieldDirection
        : err.field === 'kind'
          ? t.fieldKind
          : err.field === 'note'
            ? t.fieldNote
            : t.fieldSource;
    const template = t.csvRowReasons[err.reason] ?? err.reason;
    const detail = fill(template, { field: fieldLabel, max: err.max ?? 0 });
    return fill(t.errors.csv_row_line, { line: err.line, detail });
  }

  function reportCsvFailure(result: Extract<ParseTermbaseCsvResult, { ok: false }>) {
    if (result.errorCode === 'csv_row_errors') {
      const VISIBLE_ROW_ERRORS = 8;
      const lines = result.rowErrors.slice(0, VISIBLE_ROW_ERRORS).map(formatCsvRowError);
      const omitted = result.totalRowErrors - lines.length;
      if (omitted > 0) lines.push(fill(t.errors.csv_row_more, { n: omitted }));
      failure(`${fill(t.errors.csv_row_errors_header, { n: result.totalRowErrors })} ${t.errors.importFailed}`, lines);
      return;
    }
    let message: string;
    if (result.errorCode === 'csv_syntax_error') {
      message = fill(t.errors.csv_syntax_error, { line: result.syntaxLine ?? 1 });
    } else if (result.errorCode === 'csv_duplicate_header') {
      message = fill(t.errors.csv_duplicate_header, { line: result.syntaxLine ?? 1 });
    } else if (result.errorCode === 'csv_too_many_entries') {
      message = fill(t.errors.csv_too_many_entries, { n: result.entryCount ?? 0 });
    } else {
      message = (t.errors as Record<string, string>)[result.errorCode] ?? t.errors.importFailed;
    }
    failure(`${message} ${t.errors.importFailed}`);
  }

  function applyImport(termbase: Termbase) {
    entriesRef.current = termbase.entries;
    setEntries(termbase.entries);
    onSavedBaseline?.(termbase.entries);
    setState(prev => ({ ...prev, editing: null, draft: BLANK, pending: null, pendingSeed: null }));
    notice(fill(t.notices.imported, { n: termbase.entries.length }));
  }

  function applyMerge(termbase: Termbase) {
    try {
      const merged = mergeTermbaseEntries(entriesRef.current, termbase.entries);
      entriesRef.current = merged.entries;
      setEntries(merged.entries);
      setState(prev => ({ ...prev, editing: null, draft: BLANK, pending: null, pendingSeed: null }));
      notice(fill(t.notices.merged, {
        added: merged.added,
        updated: merged.updated,
        total: merged.entries.length,
      }));
    } catch (error) {
      failure(errorText(error));
    }
  }

  function shouldParseAsCsv(file: File, bytes: Uint8Array): boolean {
    const name = file.name.trim().toLowerCase();
    if (name.endsWith('.csv') || name.endsWith('.tsv')) return true;
    if (name.endsWith('.json') || file.type === 'application/json') return false;
    if (file.type === 'text/csv' || file.type === 'text/tab-separated-values') return true;
    // Fallback for extensionless uploads: peek first non-whitespace byte after optional UTF-8 BOM.
    let offset = bytes.length >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf ? 3 : 0;
    while (offset < bytes.length && (bytes[offset] === 0x20 || bytes[offset] === 0x09 || bytes[offset] === 0x0a || bytes[offset] === 0x0d)) {
      offset += 1;
    }
    return bytes[offset] !== 0x7b; // '{'
  }

  async function importFile(file?: File) {
    if (!file) return;
    const attempt = ++importAttemptRef.current;
    const startEntries = entriesRef.current;
    setPending(null);
    const finishImport = (incoming: Termbase) => {
      const liveEntries = entriesRef.current;
      // Never blindly overwrite entries added/modified while async file reading or WASM parsing was in flight.
      if (liveEntries.length > 0 || liveEntries !== startEntries) {
        setPending(incoming);
        setFeedback(null);
      } else {
        applyImport(incoming);
      }
    };
    try {
      if (file.size > MAX_TERMBASE_BYTES) throw new TermbaseError('termbase_too_large', `${file.size} bytes`);
      const bytes = new Uint8Array(await file.arrayBuffer());
      if (!mountedRef.current || importAttemptRef.current !== attempt) return;
      if (shouldParseAsCsv(file, bytes)) {
        const parsed = await parseTermbaseCsvBytes(bytes, { filename: file.name });
        if (!mountedRef.current || importAttemptRef.current !== attempt) return;
        if (!parsed.ok) {
          reportCsvFailure(parsed);
          return;
        }
        finishImport(parsed.termbase);
        return;
      }
      const termbase = parseTermbaseBytes(bytes);
      finishImport(termbase);
    } catch (error) {
      if (!mountedRef.current || importAttemptRef.current !== attempt) return;
      failure(errorText(error));
    }
  }

  function exportFile() {
    try {
      const text = serializeTermbase({ format: TERMBASE_FORMAT, schema_version: 1, updated_at: termbaseNow(), entries });
      downloadFile('wuwaterm-termbase.json', text);
      onSavedBaseline?.(entries);
      notice(fill(t.notices.exported, { n: entries.length }));
    } catch (error) {
      failure(errorText(error));
    }
  }

  async function exportCsvFile() {
    const snapshotEntries = entries;
    try {
      const text = await serializeTermbaseCsv(snapshotEntries);
      if (!mountedRef.current) return;
      downloadFile('wuwaterm-termbase.csv', text, 'text/csv;charset=utf-8');
      onSavedBaseline?.(snapshotEntries);
      notice(fill(t.notices.exportedCsv, { n: snapshotEntries.length }));
    } catch (error) {
      if (!mountedRef.current) return;
      failure(errorText(error));
    }
  }

  function fieldProblem(label: string, value: string, min: number, max: number): string | null {
    if (value.includes('\u0000') || LONE_SURROGATE.test(value)) return fill(t.errors.fieldInvalid, { field: label });
    const n = scalars(value);
    if (n < min) return fill(t.errors.fieldRequired, { field: label });
    if (n > max) return fill(t.errors.fieldTooLong, { field: label, max });
    return null;
  }

  function submit(event: FormEvent) {
    event.preventDefault();
    const source = draft.source.trim();
    const target = draft.target.trim();
    const note = draft.note.trim();
    const problem = fieldProblem(t.fieldSource, source, TERMBASE_LIMITS.source.min, TERMBASE_LIMITS.source.max)
      ?? fieldProblem(t.fieldTarget, target, TERMBASE_LIMITS.target.min, TERMBASE_LIMITS.target.max)
      ?? fieldProblem(t.fieldNote, note, TERMBASE_LIMITS.note.min, TERMBASE_LIMITS.note.max);
    if (problem) { failure(problem); return; }
    if (editing === null && entries.length >= MAX_TERMBASE_ENTRIES) { failure(t.errors.listFull); return; }
    const stamp = termbaseNow();
    const next = editing === null
      ? [...entries, { id: nextEntryId(entries), source, target, direction: formDirection, kind: draft.kind, note, updated_at: stamp }]
      : entries.map(e => (e.id === editing ? { ...e, source, target, direction: formDirection, kind: draft.kind, note, updated_at: stamp } : e));
    try {
      serializeTermbase({ format: TERMBASE_FORMAT, schema_version: 1, updated_at: stamp, entries: next });
    } catch (error) {
      failure(error instanceof TermbaseError && error.code === 'termbase_too_large' ? t.errors.listTooLarge : errorText(error));
      return;
    }
    const validated = validateTermbase({ format: TERMBASE_FORMAT, schema_version: 1, updated_at: stamp, entries: next }).entries;
    entriesRef.current = validated;
    setEntries(validated);
    if ((event.nativeEvent as SubmitEvent).submitter?.getAttribute('value') === 'preview') {
      const saved = editing === null ? validated.at(-1) : validated.find(entry => entry.id === editing);
      if (saved) onPreview?.(saved);
    }
    setState(prev => ({ ...prev, editing: null, draft: BLANK, pendingSeed: null, feedback: { kind: 'notice', text: editing === null ? t.notices.added : t.notices.updated } }));
  }

  function startEdit(entry: TermbaseEntry) {
    setState(prev => ({
      ...prev,
      editing: entry.id,
      draft: { source: entry.source, target: entry.target, direction: entry.direction, kind: entry.kind, note: entry.note },
      feedback: null,
      pendingSeed: null,
    }));
  }

  function cancelEdit() {
    setState(prev => ({ ...prev, editing: null, draft: BLANK, feedback: null, pendingSeed: null }));
  }

  function remove(id: string) {
    const next = entriesRef.current.filter(e => e.id !== id);
    entriesRef.current = next;
    setEntries(next);
    if (editing === id) cancelEdit();
    notice(t.notices.removed);
  }

  return <section className="my-terms" data-open={open ? 'true' : 'false'} aria-labelledby="my-terms-title">
    <div className="lookup-heading">
      <h2 id="my-terms-title">{t.title}</h2>
      <button type="button" className="text-button" aria-expanded={open} aria-controls="my-terms-body" onClick={() => setOpen(value => !value)}>
        {open ? msg(lang).workspace.lookupHide : msg(lang).workspace.lookupShow}
      </button>
    </div>
    <p className="my-terms-counts" data-testid="my-terms-counts">
      {fill(t.entryCount, { n: entries.length })}{entries.length > 0 ? ` · ${fill(t.hitCount, { n: found.matches.length })}` : ''}
    </p>
    <div id="my-terms-body" hidden={!open}>
      <p className="field-hint my-terms-note">{t.memoryNote}</p>
      <p className="field-hint my-terms-note">{t.referenceNote}</p>
      <div className="my-terms-actions">
        <button type="button" className="secondary-button" onClick={() => fileBox.current?.click()}>{t.importButton}</button>
        <button type="button" className="secondary-button" onClick={exportFile}>{t.exportButton}</button>
        <button type="button" className="secondary-button" onClick={() => void exportCsvFile()}>{t.exportCsvButton}</button>
      </div>
      <input ref={fileBox} className="visually-hidden" type="file" tabIndex={-1} accept=".json,.csv,.tsv,application/json,text/csv,text/tab-separated-values" aria-label={t.importAria}
        onChange={event => { const file = event.target.files?.[0]; event.target.value = ''; void importFile(file); }} />
      {pending && <div className="my-terms-confirm" role="group" aria-label={t.importButton}>
        <p>{fill(t.replacePrompt, { n: entries.length })}</p>
        {pendingSummary && (
          <p className="my-terms-preview" data-testid="my-terms-import-preview">
            {fill(t.importPreview, {
              incoming: pendingSummary.incomingCount,
              added: pendingSummary.added,
              updated: pendingSummary.updated,
              unchanged: pendingSummary.unchanged,
            })}
            {pendingSummary.officialCollisions > 0 && ` ${fill(t.importPreviewCollisions, { n: pendingSummary.officialCollisions })}`}
          </p>
        )}
        {pendingSummary?.capacityError && (
          <p className="my-terms-preview" data-testid="my-terms-merge-blocked" role="alert">
            {(t.errors as Record<string, string>)[pendingSummary.capacityError.code] ?? t.errors.importFailed}
            {pendingSummary.capacityError.detail ? ` (${pendingSummary.capacityError.detail})` : ''}
          </p>
        )}
        <div className="my-terms-actions">
          <button
            type="button"
            className="secondary-button"
            disabled={Boolean(pendingSummary?.capacityError)}
            onClick={() => applyMerge(pending)}
          >
            {t.mergeConfirm}
          </button>
          <button type="button" className="secondary-button" onClick={() => applyImport(pending)}>{t.replaceConfirm}</button>
          <button type="button" className="secondary-button" onClick={() => setPending(null)}>{t.replaceKeep}</button>
        </div>
      </div>}
      {feedback && (
        <div className={feedback.kind === 'error' ? 'my-terms-feedback my-terms-error' : 'my-terms-feedback'} role={feedback.kind === 'error' ? 'alert' : 'status'}>
          <span>{feedback.text}</span>
          {feedback.details && feedback.details.length > 0 && (
            <ul className="my-terms-error-list">
              {feedback.details.map((line, idx) => <li key={idx}>{line}</li>)}
            </ul>
          )}
        </div>
      )}

      <h3>{t.hitsTitle}</h3>
      <p className="field-hint">{fill(t.matchBasis, { direction: directionLabel })}</p>
      <div className="my-terms-hits" aria-live="polite">
        {found.matches.length === 0 ? <p className="lookup-empty">{t.hitsNone}</p> : found.matches.map(({ entry, count }) => {
          const collision = collisionFor(entry);
          return <article className="my-terms-hit" key={entry.id}>
            <div className="term-pair"><strong>{entry.source}</strong><span>{entry.target}</span></div>
            <p className="my-terms-meta"><span className="my-terms-badge">{t.hitBadge}</span> {t.kinds[entry.kind]} · {fill(t.hitOccurrences, { n: count })}</p>
            {renderOfficialCollision(entry, collision)}
            {entry.note && <p className="my-terms-meta">{entry.note}</p>}
          </article>;
        })}
      </div>
      {found.truncated && <p className="field-hint">{fill(t.hitsTruncated, { n: MATCH_TEXT_LIMIT.toLocaleString(lang === 'zh' ? 'zh-CN' : 'en-US') })}</p>}

      <h3>{t.listTitle}</h3>
      {entries.length === 0 ? <p className="lookup-empty">{t.listEmpty}</p> : <ul className="my-terms-list">
        {entries.map(entry => {
          const collision = collisionFor(entry);
          return <li key={entry.id}>
            <div className="term-pair"><strong>{entry.source}</strong><span>{entry.target}</span></div>
            <p className="my-terms-meta">{entry.direction === 'en' ? t.directionEn : t.directionZh} · {t.kinds[entry.kind]}</p>
            {renderOfficialCollision(entry, collision)}
            <div className="finding-actions">
              <button type="button" className="text-button" onClick={() => startEdit(entry)}>{t.edit}<span className="visually-hidden"> {entry.source}</span></button>
              <button type="button" className="text-button" onClick={() => remove(entry.id)}>{t.remove}<span className="visually-hidden"> {entry.source}</span></button>
            </div>
          </li>;
        })}
      </ul>}

      <form className="my-terms-form" onSubmit={submit} aria-labelledby="my-terms-form-title">
        <h3 id="my-terms-form-title">{editing === null ? t.addTitle : fill(t.editTitle, { id: editing })}</h3>
        {pendingSeed && (
          <div className="my-terms-confirm" role="group" aria-label={t.seedReplaceAria} data-testid="my-terms-seed-confirm">
            <p>
              {editing !== null
                ? fill(t.seedReplaceEditingPrompt, { id: editing, source: pendingSeed.source })
                : fill(t.seedReplaceDraftPrompt, { source: pendingSeed.source })}
            </p>
            <div className="my-terms-actions">
              <button type="button" className="secondary-button" data-testid="my-terms-seed-replace" onClick={confirmReplaceSeed}>
                {t.seedReplaceConfirm}
              </button>
              <button ref={keepSeedButton} type="button" className="secondary-button" data-testid="my-terms-seed-keep" onClick={keepCurrentDraft}>
                {t.seedReplaceKeep}
              </button>
            </div>
          </div>
        )}
        <label htmlFor="my-terms-source">{t.fieldSource}</label>
        <input ref={sourceInput} id="my-terms-source" value={draft.source} autoComplete="off" onChange={e => setDraft({ ...draft, source: e.target.value })} />
        {draft.source.trim() && <div aria-live="polite">
          {renderOfficialCollision({ source: draft.source, direction: formDirection }, draftOfficialCollision)}
          {(!draftOfficialCollision || checking || check === 'failed') && <p className="field-hint">
            {checking ? t.checkingOfficial : check === 'failed' ? t.checkFailed
              : check === 'clear' ? t.noCollision : t.unchecked}
          </p>}
          {canCheck && <div className="finding-actions">
            <button type="button" className="text-button" disabled={checking || loadingBasisFor !== null} onClick={() => void checkDraft()}>
              {t.checkOfficial}
            </button>
            <span className="field-hint">{t.checkPrivacy}</span>
          </div>}
        </div>}
        <label htmlFor="my-terms-target">{t.fieldTarget}</label>
        <input ref={targetInput} id="my-terms-target" value={draft.target} autoComplete="off" onChange={e => setDraft({ ...draft, target: e.target.value })} />
        <label htmlFor="my-terms-direction">{t.fieldDirection}</label>
        <select id="my-terms-direction" value={formDirection} onChange={e => setDraft({ ...draft, direction: e.target.value as TermbaseDirection })}>
          {TERMBASE_DIRECTION_VALUES.map(value => <option key={value} value={value}>{value === 'en' ? t.directionOptionEn : t.directionOptionZh}</option>)}
        </select>
        <label htmlFor="my-terms-kind">{t.fieldKind}</label>
        <select id="my-terms-kind" value={draft.kind} onChange={e => setDraft({ ...draft, kind: e.target.value as TermbaseKind })}>
          {TERMBASE_KIND_VALUES.map(value => <option key={value} value={value}>{t.kinds[value]}</option>)}
        </select>
        <label htmlFor="my-terms-note">{t.fieldNote}</label>
        <input id="my-terms-note" value={draft.note} autoComplete="off" onChange={e => setDraft({ ...draft, note: e.target.value })} />
        <div className="my-terms-actions">
          <button type="submit">{editing === null ? t.add : t.update}</button>
          {onPreview && <button type="submit" value="preview" disabled={formDirection !== direction}>{msg(lang).consistency.savePreview}</button>}
          {editing !== null && <button type="button" className="secondary-button" onClick={cancelEdit}>{t.cancelEdit}</button>}
        </div>
      </form>
    </div>
  </section>;
}
