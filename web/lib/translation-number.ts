// The number a page gives one translation until all of it has arrived. The server charges a part once per number, so what was
// charged and then lost on the way is sent again for nothing; asking anew for text that did arrive takes a new number.
const KEY = 'wuwaterm-unfinished-translation';
// The server forgets what it charged for at 00:00 UTC, so a number is of no use after its day.
const today = () => `${Math.floor(Date.now() / 86_400_000)}.`;

export const newTranslationNumber = () => (
  today() + Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join(''));

// A reload must survive another tab finishing. The browser-wide copy is
// still needed when the original tab has been closed. Neither stores text.
const stores = ['sessionStorage', 'localStorage'] as const;

function keptNumber(): string | null {
  for (const name of stores) {
    try {
      const kept = window[name].getItem(KEY);
      if (kept?.startsWith(today())) return kept;
      if (kept) window[name].removeItem(KEY);
    } catch { /* Each storage area can be unavailable independently. */ }
  }
  return null;
}

export function translationNumber(keep: boolean) {
  // Undefined until this page's first request, which goes on with what an earlier page left unfinished.
  let value: string | null | undefined;
  let arrived = false;
  let made = false;
  const persist = (finish = false) => {
    if (!keep || !value) return;
    for (const name of stores) {
      try {
        const storage = window[name];
        if (!finish) storage.setItem(KEY, value);
        else if (storage.getItem(KEY) === value) storage.removeItem(KEY);
      } catch { /* Keep the in-memory number if storage is unavailable. */ }
    }
  };
  return {
    /** Whether something may have been charged for and not have arrived. */
    pending: () => Boolean(value === undefined ? keep && keptNumber() : value),
    /** The number for the next request. */
    take(): string {
      if (value === undefined && keep) value = keptNumber();
      if (!value?.startsWith(today())) {
        value = newTranslationNumber();
        arrived = false;
        made = true;
      }
      persist();
      return value;
    },
    arrived(): void {
      arrived = true;
      persist();
    },
    /**
     * The next request asks for the whole text. That is a new translation if some of it arrived under this number, or if a
     * translation there is gets replaced and an earlier page made the number: only that page knew what had arrived.
     */
    startOver(replacing = false): void { if (arrived || (replacing && !made)) value = null; },
    finish(): void {
      persist(true);
      value = null;
    },
  };
}
