// The number a page gives one translation until all of it has arrived. The server charges a part once per number, so what was
// charged and then lost on the way is sent again for nothing; asking anew for text that did arrive takes a new number.
const KEY = 'wuwaterm-unfinished-translation';
// The server forgets what it charged for at 00:00 UTC, so a number is of no use after its day.
const today = () => `${Math.floor(Date.now() / 86_400_000)}.`;

export const newTranslationNumber = () => (
  today() + Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, '0')).join(''));

/** The latest number of this browser that is still in use, for a page opened after the one that took it is gone. */
function keptNumber(): string | null {
  try {
    const kept = window.localStorage.getItem(KEY);
    if (!kept || kept.startsWith(today())) return kept;
    window.localStorage.removeItem(KEY);
  } catch {
    // Without storage only this page can go on.
  }
  return null;
}

export function translationNumber(keep: boolean) {
  // Undefined until this page's first request, which goes on with what an earlier page left unfinished.
  let value: string | null | undefined;
  let arrived = false;
  let made = false;
  const write = () => {
    // A page goes on with its number in memory and writes it again whenever it is used, so storage has the latest one.
    try { if (keep && value) window.localStorage.setItem(KEY, value); } catch { /* as above */ }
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
      write();
      return value;
    },
    arrived(): void {
      arrived = true;
      write();
    },
    /**
     * The next request asks for the whole text. That is a new translation if some of it arrived under this number, or if a
     * translation there is gets replaced and an earlier page made the number: only that page knew what had arrived.
     */
    startOver(replacing = false): void { if (arrived || (replacing && !made)) value = null; },
    finish(): void {
      try { if (value && window.localStorage.getItem(KEY) === value) window.localStorage.removeItem(KEY); } catch { /* as above */ }
      value = null;
    },
  };
}
