'use client';

import { useEffect } from 'react';
import { POOL_LIMITS as limits } from '../../lib/shared-pool.js';
import { fill, msg } from '../../lib/messages';
import { limitsMsg } from '../limits/messages';
import { numberLocale } from '../../lib/ui-language';
import { useRuntime } from '../../lib/runtime-provider';
import { isSelfHosted } from '../../lib/ui-runtime';
import { useTermQuery, withQuery } from '../query-state';
import { useUiLanguage } from './ui-language-context';
import { LanguageToggle } from './language-toggle';

export function LimitsBody() {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const l = limitsMsg(lang);
  const locale = numberLocale(lang);
  const termQuery = useTermQuery();
  const selfhost = isSelfHosted();
  const { pool } = useRuntime();
  // Keep the tab title in step with an in-place language switch.
  useEffect(() => { document.title = l.title; }, [lang, l.title]);
  // The instance's own pool, not a shared one: anything else is not this instance's snapshot.
  const instance = pool.kind === 'success' && pool.data.shared === false ? pool : pool.kind === 'success' ? { kind: 'error' as const } : pool;
  const local = instance.kind === 'success' ? instance.data : null;
  const localUpstream = local?.upstream?.limit;
  const terms = selfhost ? local?.terms.limit : limits.termsPerDay;
  const translations = selfhost ? local?.translations.limit : limits.translationsPerDay;
  const characters = selfhost ? local?.characters.limit : limits.charactersPerDay;
  const reviews = selfhost ? local?.reviews.limit : limits.reviewsPerDay;
  const upstream = selfhost ? (Number.isSafeInteger(localUpstream) && (localUpstream ?? 0) > 0 ? localUpstream : undefined) : limits.upstreamPerMinute;
  return <main className="document"><div className="document-top"><a className="back-link" href={withQuery('/', termQuery)}>{m.nav.back}</a><LanguageToggle /></div><p className="eyebrow">{l.eyebrow}</p><h1>{l.h1}</h1><p className="document-lead">{l.lead}</p>
    <section><h2>{l.s1h}</h2><table className="limits-table"><thead><tr><th>{l.tableFeature}</th><th>{l.tableCeiling}</th></tr></thead><tbody>
      <tr><td>{l.rowTerms}</td><td>{terms === undefined ? '—' : fill(l.rowTermsCeiling, { n: terms })}</td></tr>
      <tr><td>{l.rowTranslation}</td><td>{translations === undefined || characters === undefined ? '—' : fill(l.rowTranslationCeiling, { n: translations, chars: characters.toLocaleString(locale) })}</td></tr>
      <tr><td>{l.rowReview}</td><td>{reviews === undefined ? '—' : fill(l.rowReviewCeiling, { n: reviews })}</td></tr>
      <tr><td>{l.rowAll}</td><td>{upstream === undefined ? '—' : fill(l.rowAllCeiling, { n: upstream })}</td></tr>
      <tr><td>{l.rowWindow}</td><td>{selfhost ? l.rowWindowCeiling : fill(l.rowWindowCeiling, { n: limits.translationsPerMinute })}</td></tr>
    </tbody></table>{selfhost && instance.kind !== 'success' && <p role="status">{instance.kind === 'loading' ? m.pool.loading : m.pool.unavailable}</p>}<p>{l.s1p}</p></section>
    <section><h2>{l.s2h}</h2><p>{l.s2p}</p></section>
    <section><h2>{l.s3h}</h2><p>{l.s3p1}</p><p>{l.s3p2}</p></section>
    <section><h2>{l.s4h}</h2><p>{l.s4p1}</p><p>{l.s4p2}</p></section>
    <section><h2>{l.s5h}</h2><p>{l.s5p1}</p><p>{l.s5p2}</p></section>
    <footer><a href={withQuery('/privacy', termQuery)}>{l.footerPrivacy}</a> · {l.footerUpdated}</footer>
  </main>;
}
