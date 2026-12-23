// Recovery when a file of this build cannot be fetched, as happens for under a minute after a new version goes live. At
// most one reload, once the files answer again, and never after the workbench has started or text was typed.
export const LOAD_NOTICE_ID = 'wuwaterm-load-notice';

export type LoadNoticeWords = { title: string; loadRetrying: string; loadKeep: string; reload: string };

declare global {
  interface Window {
    wuwatermLoadFailed?: (url?: string) => void;
    wuwatermStarted?: boolean;
  }
}

// Whatever precedes /_next stays, a self-hosted base path included. Brackets end it: webpack writes "(error: <url>)".
const ASSET_URL = /[^\s'"()]*\/_next\/static\/[^\s'"()]+/u;

// What browsers and bundlers say when an imported file did not arrive.
const LOAD_ERROR = /dynamically imported module|Importing a module script failed|Unable to preload CSS|Loading (?:CSS )?chunk \S+ failed/iu;

export function isLoadError(error: Error): boolean {
  return error.name === 'ChunkLoadError' || LOAD_ERROR.test(error.message);
}

export function failedAssetUrl(error: Error): string | undefined {
  return ASSET_URL.exec(error.message)?.[0];
}

// Plain script text at the top of <head>: it must work when no file of the build arrives. `error` fires only on the
// failing element, hence the capture. The navigation type stops a loop without storage: a reloaded page does not reload.
export function loadGuardScript(words: { zh: LoadNoticeWords; en: LoadNoticeWords }): string {
  const text = JSON.stringify(words).replace(/</gu, '\\u003c');
  return `(function (words) {
  var pending = [], touched = false, until = 0, good = 0, bar = null, state = '';
  var assetUrl = ${ASSET_URL.toString()};
  var loadError = ${LOAD_ERROR.toString()};
  ['input', 'change', 'paste', 'drop'].forEach(function (type) { addEventListener(type, function () { touched = true; }, true); });
  // Before the app starts, the server-rendered inputs are all a reader can have put work into.
  function mustKeep() {
    return window.wuwatermStarted || touched || [].some.call(document.querySelectorAll('textarea, input'), function (field) {
      return /^(textarea|text|search)$/.test(field.type) && field.value !== field.defaultValue;
    });
  }
  function addressIn(message) {
    return (assetUrl.exec(message) || [])[0];
  }
  // A build file of this site: an extension or a user script can fail with the same words and the same paths.
  function ours(url) {
    return url.indexOf('/_next/static/') >= 0 && new URL(url, location.href).origin === location.origin;
  }
  function want(url) {
    if (url && ours(url) && pending.indexOf(url) < 0) {
      pending.push(url);
      good = 0;
    }
  }
  function place() {
    if (!bar || bar.isConnected || !document.body || document.readyState === 'loading') return;
    if (!document.querySelector('[data-error-page]')) document.body.appendChild(bar);
  }
  // A module whose own dependency is missing fails under its own name, so every file the page names is asked for too.
  // They are noted now: the framework's full error page drops the preload links.
  addEventListener('DOMContentLoaded', function () {
    [].forEach.call(document.querySelectorAll('script[src], link[href]'), function (node) { want(node.src || node.href); });
    place();
  });
  function notice(next) {
    if (!bar) {
      bar = document.createElement('div');
      bar.id = '${LOAD_NOTICE_ID}';
      bar.setAttribute('role', 'alert');
      bar.style.cssText = 'position:fixed;left:0;right:0;top:0;z-index:2147483647;display:flex;flex-wrap:wrap;gap:12px;align-items:center;justify-content:center;padding:12px 16px;background:#fff4d6;color:#3a2a00;border-bottom:1px solid #d9b45b;font:14px/1.5 system-ui,sans-serif';
      bar.innerHTML = '<span></span><button type="button"></button>';
      bar.lastChild.style.cssText = 'font:inherit;padding:6px 14px;border:1px solid currentColor;border-radius:6px;background:#fff;color:inherit;cursor:pointer';
      bar.lastChild.onclick = function () { location.reload(); };
    }
    // Rewriting the same words would have a screen reader say them again.
    if (next !== state) {
      state = next;
      var shown = words[(document.documentElement.lang || '').indexOf('en') === 0 ? 'en' : 'zh'];
      bar.firstChild.textContent = shown[state];
      bar.lastChild.textContent = shown.reload;
    }
    place();
  }
  function probe() {
    if (mustKeep()) return notice('loadKeep');
    // no-cache: a conditional request, so the files that are fine are not downloaded again in every round.
    Promise.all(pending.map(function (url) {
      return fetch(url, { cache: 'no-cache' }).then(function (response) { return response.ok; }, function () { return false; });
    })).then(function (answers) {
      if (mustKeep()) return notice('loadKeep');
      // A round with nothing to ask about is not a good one.
      good = answers.length && answers.indexOf(false) < 0 ? good + 1 : 0;
      // Two good rounds, the second even past the deadline: an address was seen answering 200 and then 404 again.
      if (good > 1) return location.reload();
      if (good || Date.now() < until) return setTimeout(probe, 3000);
      notice('title');
    });
  }
  function failed(url) {
    want(url);
    if (mustKeep()) return notice('loadKeep');
    if (state) return place();
    var navigation = performance.getEntriesByType('navigation')[0];
    if (!navigation || navigation.type === 'reload') return notice('title');
    notice('loadRetrying');
    // Seen once: files still missing 12 s after the first failure, all back within 51 s.
    until = Date.now() + 60000;
    setTimeout(probe, 3000);
  }
  addEventListener('error', function (event) {
    var element = event.target || {};
    var url = '';
    if (element.tagName === 'SCRIPT') url = element.src;
    if (element.tagName === 'LINK' && element.rel === 'stylesheet') url = element.href;
    if (url && ours(url)) return failed(url);
    // With the error page's own files missing too, React can only report the failed import on the window.
    var message = String(event.message);
    if (!loadError.test(message)) return;
    var named = addressIn(message);
    // Safari names no address; the reporting script, if the event names one, then has to be this site's.
    var anonymous = message.indexOf('://') < 0 && (!event.filename || event.filename.indexOf(location.origin + '/') === 0);
    if ((named && ours(named)) || anonymous) failed(named);
  }, true);
  addEventListener('vite:preloadError', function (event) {
    var message = String(event.payload && event.payload.message);
    failed(addressIn(message));
  });
  window.wuwatermLoadFailed = failed;
})(${text});`;
}
