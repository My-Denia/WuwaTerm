"use client";

import { useEffect, useState } from 'react';
import { msg } from '@/lib/messages';
import { htmlLang, type UiLanguage } from '@/lib/ui-language';
import { useLoadFailure } from './components/use-load-failure';

// Replaces the framework's English-only page when the whole app fails to render, usually because a file of the build
// could not be fetched. Retrying the render cannot fetch a failed module again, so the only action is a reload.
export default function GlobalError({ error }: { error: Error & { digest?: string } }) {
  const [lang] = useState<UiLanguage>(() => (typeof document !== 'undefined' && document.documentElement.lang.startsWith('en') ? 'en' : 'zh'));
  const m = msg(lang);
  const load = useLoadFailure(error);
  useEffect(() => { console.error(error); }, [error]);
  return (
    <html lang={htmlLang(lang)}>
      <body>
        <main id="top" className="site-main" data-load-failed={load || undefined}>
          <section className="workspace-card not-found-card">
            <h1>{m.errorPage.title}</h1>
            <div className="error-actions">
              <button className="chip-button" type="button" onClick={() => window.location.reload()}>{m.errorPage.reload}</button>
            </div>
          </section>
        </main>
      </body>
    </html>
  );
}
