// Recovery when a script or stylesheet of this build cannot be fetched, which happens for under a minute after a new
// version goes live while some edge nodes still serve the old one. Retries are bounded: the page reloads itself at most
// once, only after the missing files answer again, and never once the reader has typed something.
export const LOAD_NOTICE_ID = 'wuwaterm-load-notice';

export type LoadNoticeWords = { title: string; loadRetrying: string; loadKeep: string; reload: string };

declare global {
  interface Window {
    wuwatermLoadFailed?: (url?: string) => void;
  }
}

// Brackets end the address: webpack words its error "(error: <url>)".
const ASSET_URL = /(?:https?:\/\/[^\s'"()]+)?\/_next\/static\/[^\s'"()]+/u;

export function isLoadError(error: Error): boolean {
  return error.name === 'ChunkLoadError'
    || /dynamically imported module|Importing a module script failed|Unable to preload CSS|Loading (?:CSS )?chunk \S+ failed/iu.test(error.message);
}

export function failedAssetUrl(error: Error): string | undefined {
  return ASSET_URL.exec(error.message)?.[0];
}

// Runs before anything else in <head>, so it is plain script text: it must work when no file of the build arrives.
// A resource that fails to load fires `error` only on its own element, hence the capturing listener. The navigation
// type stops a loop without storing anything: a page that was reloaded does not reload itself again.
export function loadGuardScript(words: { zh: LoadNoticeWords; en: LoadNoticeWords }): string {
  const text = JSON.stringify(words).replace(/</gu, '\\u003c');
  return `(function (words) {
  var pending = [], started = false, touched = false, until = 0, good = 0, bar = null, state = '';
  ['input', 'change', 'paste', 'drop'].forEach(function (type) { addEventListener(type, function () { touched = true; }, true); });
  function hasContent() {
    return touched || [].some.call(document.querySelectorAll('textarea, input'), function (field) {
      return /^(textarea|text|search)$/.test(field.type) && field.value !== field.defaultValue;
    });
  }
  function place() {
    if (!bar || bar.isConnected || document.readyState === 'loading' || document.querySelector('[data-load-failed]')) return;
    document.body.appendChild(bar);
  }
  function notice(next) {
    state = next;
    if (!bar) {
      bar = document.createElement('div');
      bar.id = '${LOAD_NOTICE_ID}';
      bar.setAttribute('role', 'alert');
      bar.style.cssText = 'position:fixed;left:0;right:0;top:0;z-index:2147483647;display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:center;padding:12px 16px;background:#fff4d6;color:#3a2a00;border-bottom:1px solid #d9b45b;font:14px/1.5 system-ui,sans-serif';
      bar.appendChild(document.createElement('span'));
      var button = bar.appendChild(document.createElement('button'));
      button.type = 'button';
      button.style.cssText = 'font:inherit;padding:6px 14px;border:1px solid currentColor;border-radius:6px;background:#fff;color:inherit;cursor:pointer';
      button.onclick = function () { location.reload(); };
      addEventListener('DOMContentLoaded', place);
      // The framework rebuilds the document when rendering fails, which removes the notice.
      new MutationObserver(place).observe(document, { childList: true, subtree: true });
    }
    var shown = words[(document.documentElement.lang || '').indexOf('en') === 0 ? 'en' : 'zh'];
    bar.firstChild.textContent = shown[state];
    bar.lastChild.textContent = shown.reload;
    place();
  }
  function probe() {
    Promise.all(pending.map(function (url) {
      return fetch(url, { cache: 'reload' }).then(function (response) { return response.ok; }, function () { return false; });
    })).then(function (answers) {
      if (hasContent()) return notice('loadKeep');
      good = answers.indexOf(false) < 0 ? good + 1 : 0;
      // One good answer is not enough: the same address was seen answering 200 and then 404 again.
      if (good >= 2) return location.reload();
      if (Date.now() < until) return setTimeout(probe, 3000);
      notice('title');
    });
  }
  function failed(url) {
    if (url && pending.indexOf(url) < 0) { pending.push(url); good = 0; }
    if (started) return;
    if (hasContent()) return notice('loadKeep');
    var navigation = performance.getEntriesByType('navigation')[0];
    if (!pending.length || !navigation || navigation.type === 'reload') return notice('title');
    started = true;
    notice('loadRetrying');
    // Seen once: files still missing 12 s after the first failure, all back within 51 s.
    until = Date.now() + 60000;
    setTimeout(probe, 3000);
  }
  addEventListener('error', function (event) {
    var element = event.target;
    var url = !element ? '' : element.tagName === 'SCRIPT' ? element.src
      : element.tagName === 'LINK' && /^(stylesheet|modulepreload)$/.test(element.rel) ? element.href : '';
    if (url && url.indexOf('/_next/static/') >= 0) failed(url);
  }, true);
  addEventListener('vite:preloadError', function (event) {
    var found = ${ASSET_URL.toString()}.exec(String(event.payload && event.payload.message));
    failed(found ? found[0] : undefined);
  });
  window.wuwatermLoadFailed = failed;
})(${text});`;
}
