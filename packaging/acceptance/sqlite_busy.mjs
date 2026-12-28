// A write by an acceptance script to a store the INSTALLED app has open. The app writes to its own stores from time to time (polling, expiry, capture); node:sqlite's default is to
// fail at once with "database is locked", so a script that writes at the moment the app does fails by chance (found in the second 0.1.10 candidate acceptance run, Linux AppImage,
// open_screens_ui.mjs: 295 passed, 1 failed). The write waits for the lock (busy_timeout) and, if the wait is still not enough, is tried again. Anything else is never retried.
import { setTimeout as sleep } from 'node:timers/promises';

export const isBusy = (e) => /database (table )?is (locked|busy)|SQLITE_BUSY|SQLITE_LOCKED/i.test(String((e && (e.message || e.code)) || e));

export async function writeRetrying(DatabaseSync, file, work, { timeoutMs = 10000, tries = 20, pauseMs = 250 } = {}) {
  let last;
  for (let i = 0; i < tries; i++) {
    let db;
    try {
      db = new DatabaseSync(file);
      db.exec(`PRAGMA busy_timeout = ${Number(timeoutMs) | 0}`);
      return work(db);
    } catch (e) {
      last = e;
      if (!isBusy(e)) throw e;
    } finally {
      try { db && db.close(); } catch { /* closed already */ }
    }
    await sleep(pauseMs);
  }
  throw new Error(`the store stayed locked for ${tries} tries: ${last && last.message}`);
}
