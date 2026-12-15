import { createRoot } from 'react-dom/client';
import { UiLanguageProvider } from '../app/components/ui-language-context';
import { RuntimeProvider } from '../lib/runtime-provider';
import { htmlLang, UI_LANGUAGE_COOKIE, uiLanguageOrZh } from '../lib/ui-language';
import { installLocalCore } from '../lib/ui-runtime';
import { LocalWorkspace } from './workspace';
import { localFetch } from './transport.js';
import '../app/globals.css';
import './style.css';

installLocalCore(localFetch);
const lang = uiLanguageOrZh(document.cookie.split('; ').find(item => item.startsWith(UI_LANGUAGE_COOKIE + '='))?.split('=')[1]);
document.documentElement.lang = htmlLang(lang);
createRoot(document.getElementById('root')!).render(
  <UiLanguageProvider initial={lang}>
    <main id="top" className="site-main">
      <RuntimeProvider pool={false}>
        <LocalWorkspace />
      </RuntimeProvider>
    </main>
  </UiLanguageProvider>,
);
