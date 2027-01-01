'use client';

import { useEffect } from 'react';
import { msg } from '../../lib/messages';
import { privacyMsg } from '../privacy/messages';
import { useTermQuery, withQuery } from '../query-state';
import { useUiLanguage } from './ui-language-context';
import { LanguageToggle } from './language-toggle';

export function PrivacyBody() {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const p = privacyMsg(lang);
  const termQuery = useTermQuery();
  // Keep the tab title in step with an in-place language switch.
  useEffect(() => { document.title = p.title; }, [lang, p.title]);
  return <main className="document"><div className="document-top"><a className="back-link" href={withQuery('/', termQuery)}>{m.nav.back}</a><LanguageToggle /></div><p className="eyebrow">{p.eyebrow}</p><h1>{p.h1}</h1><p className="document-lead">{p.lead}</p>
    <section><h2>{p.s1h}</h2><p>{p.s1p}</p></section>
    <section><h2>{p.s2h}</h2><p>{p.s2p1}</p><p>{p.s2p2}</p><p>{p.s2p3}</p></section>
    <section><h2>{p.s3h}</h2><p>{p.s3p1}</p><p>{p.s3p2}</p></section>
    <section><h2>{p.s4h}</h2><p>{p.s4p1}</p><p>{p.s4p2}</p></section>
    <section><h2>{p.s5h}</h2><p>{p.s5p1}</p><p>{p.s5p2Before}<a href={withQuery('/limits', termQuery)}>{p.limitsLinkText}</a>{p.s5p2After}</p></section>
    <footer><a href={withQuery('/limits', termQuery)}>{p.limitsLinkText}</a> · {p.footerUpdated}</footer>
  </main>;
}
