"use client";

import Link from 'next/link';
import { useEffect } from 'react';
import { msg } from '@/lib/messages';
import { useUiLanguage } from './components/ui-language-context';
import { useLoadFailure } from './components/use-load-failure';

export default function ErrorPage({ error, reset }: { error: Error & { digest?: string }; reset: () => void }) {
  const { lang } = useUiLanguage();
  const m = msg(lang);
  const load = useLoadFailure(error);
  useEffect(() => { console.error(error); }, [error]);
  return (
    <main id="top" className="site-main" data-load-failed={load || undefined}>
      <section className="workspace-card not-found-card">
        <p className="eyebrow">{m.errorPage.kicker}</p>
        <h1>{m.errorPage.title}</h1>
        <p className="card-intro">{m.errorPage.body}</p>
        <div className="error-actions">
          <button className="chip-button" type="button" onClick={load ? () => window.location.reload() : reset}>{load ? m.errorPage.reload : m.errorPage.retry}</button>
          <Link className="text-button" href="/">{m.errorPage.home}</Link>
        </div>
      </section>
    </main>
  );
}
