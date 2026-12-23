import type { Metadata } from 'next';
import Script from 'next/script';
import { publicOrigin } from '@/lib/public-metadata';
import { loadGuardScript } from '@/lib/load-guard';
import { msg } from '@/lib/messages';
import { htmlLang, ogLocale, uiLanguageOrZh, type UiLanguage } from '@/lib/ui-language';
import { readUiLanguage } from './ui-language-server';
import { UiLanguageProvider } from './components/ui-language-context';
import './globals.css';

export async function generateMetadata(): Promise<Metadata> {
  const [origin, lang] = await Promise.all([publicOrigin(), readUiLanguage()]);
  const title = msg(lang).meta.title;
  const description = msg(lang).meta.description;
  return {
    title, description,
    ...(origin ? { metadataBase: new URL(origin), alternates: { canonical: '/' } } : {}),
    openGraph: { title, description, locale: ogLocale(lang), type: 'website', ...(origin ? { url: origin, images: [{ url: origin + '/og.png', alt: title }] } : {}) },
    twitter: { card: 'summary_large_image', title, description, ...(origin ? { images: [origin + '/og.png'] } : {}) },
    robots: { index: !!origin, follow: !!origin, nocache: true },
  };
}
export default async function RootLayout({ children }: Readonly<{ children: React.ReactNode }>) {
  const lang: UiLanguage = uiLanguageOrZh(await readUiLanguage());
  // beforeInteractive puts the guard above the stylesheet and entry scripts of the Sites build. The self-host (Next)
  // build runs it only after its own scripts have loaded, so there it covers later chunks only.
  return <html lang={htmlLang(lang)}><body>
    <Script id="wuwaterm-load-guard" strategy="beforeInteractive" dangerouslySetInnerHTML={{ __html: loadGuardScript({ zh: msg('zh').errorPage, en: msg('en').errorPage }) }} />
    <UiLanguageProvider initial={lang}>{children}</UiLanguageProvider>
  </body></html>;
}
