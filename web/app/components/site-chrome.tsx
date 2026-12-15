'use client';

import { useEffect } from 'react';
import { isLocalCore } from '../../lib/ui-runtime';
import { msg } from '../../lib/messages';
import { useTermQuery, withQuery } from '../query-state';
import { useUiLanguage } from './ui-language-context';
import { LanguageToggle } from './language-toggle';

export function SiteChrome({ children, workspace = true }: { children: React.ReactNode; workspace?: boolean }) {
  // Cross-page links load a document so beforeunload also protects Back/Forward.
  // Keep section anchors as same-document navigation.
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const local = isLocalCore();
  const termQuery = useTermQuery();
  // The document title is server-rendered per language; keep it in step with
  // an in-place switch so the tab never shows the previous language.
  useEffect(() => { document.title = m.meta.title; }, [lang, m.meta.title]);
  return (
    <>
      {workspace && <a className="skip-link" href="#terms-title">{m.nav.skipToTerms}</a>}
      <nav className="topbar" aria-label={m.nav.ariaLabel}>
        <a className="brand" href="#top" aria-label={m.nav.homeAria}>
          <span className="brand-mark" aria-hidden="true">W</span>
          <span><strong>WuwaTerm</strong><small>{m.nav.brandSmall}</small></span>
        </a>
        {workspace && <div className="section-pills" role="navigation" aria-label={m.terms.quickJumpTitle}>
          <a href="#terms-title" className="section-pill">{m.terms.jumpTerms}</a>
          <a href="#workspace-title" className="section-pill">{m.terms.jumpWorkspace}</a>
        </div>}
        <div className="nav-links">{!local && <><a href={withQuery('/limits', termQuery)}>{m.nav.limits}</a><a href={withQuery('/privacy', termQuery)}>{m.nav.privacy}</a><span className="beta-badge">{m.nav.betaBadge}</span></>}<LanguageToggle /></div>
      </nav>
      {children}
      {!local && <footer><p>{m.nav.footerTagline}</p><div><a href={withQuery('/limits', termQuery)}>{m.nav.footerLimits}</a><a href={withQuery('/privacy', termQuery)}>{m.nav.footerPrivacy}</a></div></footer>}
    </>
  );
}
