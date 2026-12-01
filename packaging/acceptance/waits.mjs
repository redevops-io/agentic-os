// Waits for the browser acceptance scripts. Nothing sleeps for a fixed time and then hopes: every wait names what it waits for, has a
// deadline, and when the deadline passes says what it saw last. The short pauses inside are poll intervals.
//
//   waitFor(what, probe, {timeoutMs})   until probe() returns something truthy (a probe that throws is asked again)
//   watch(page)                         start counting the page's requests (call it right after the page is made)
//   settled(page, what, {quietMs})      until, for quietMs without interruption, the page had no request still unanswered, started none
//                                       and did not change its document. It cannot return sooner than quietMs after the call, so a check
//                                       that asserts that something did NOT happen (no console error, no failed request, no second
//                                       write) looks for at least that long.
//   exited(proc, {timeoutMs})           until the child process has ended; false when it has not by the deadline

const pause = (ms) => new Promise((r) => setTimeout(r, ms));
const show = (v) => { try { return String(JSON.stringify(v)).slice(0, 300); } catch { return String(v).slice(0, 300); } };

export async function waitFor(what, probe, { timeoutMs = 15000, intervalMs = 100 } = {}) {
  const t0 = Date.now(); let last, error;
  for (;;) {
    try { last = await probe(); error = undefined; if (last) return last; } catch (e) { error = e; }
    if (Date.now() - t0 >= timeoutMs) throw new Error(`timed out after ${timeoutMs} ms waiting for ${what}; last: ${error ? String(error.message || error).slice(0, 300) : show(last)}`);
    await pause(intervalMs);
  }
}

const watched = new WeakMap();
export function watch(page) {
  let w = watched.get(page);
  if (w) return w;
  w = { inFlight: new Set(), started: 0, last: 0 };            // last: when a request last started or was last answered
  page.on('request', (r) => { w.inFlight.add(r); w.started += 1; w.last = Date.now(); });
  // A request stops counting when its answer has arrived (that is also when a check records a failed one). Waiting for the body to be
  // loaded would wait for ever for an answer whose body the page never reads, which the browser does not report as finished.
  const answered = (r) => { if (w.inFlight.delete(r)) w.last = Date.now(); };
  page.on('response', (r) => answered(r.request()));
  page.on('requestfinished', answered);
  page.on('requestfailed', answered);
  watched.set(page, w);
  return w;
}

// a fingerprint of what the document says now: its length and a 32-bit hash of its markup
const fingerprint = () => { const s = document.documentElement ? document.documentElement.outerHTML : ''; let h = 0; for (let i = 0; i < s.length; i++) h = (Math.imul(h, 31) + s.charCodeAt(i)) | 0; return s.length + ':' + h; };

export async function settled(page, what, { quietMs = 500, timeoutMs = 30000, intervalMs = 50 } = {}) {
  const w = watch(page);
  const t0 = Date.now(); let since = Date.now(), print = null, started = w.started, why = 'not looked yet';
  for (;;) {
    let now;
    try { now = await page.evaluate(fingerprint); } catch (e) { now = null; why = 'the page could not be read: ' + String(e.message || e).slice(0, 120); }
    if (now === null || w.inFlight.size || w.started !== started || now !== print) {
      if (now !== null) why = w.inFlight.size ? 'requests in flight: ' + [...w.inFlight].slice(0, 3).map((r) => r.url().replace(/^https?:\/\/[^/]+/, '')).join(', ') : (w.started !== started ? 'a new request' : 'the document changed');
      since = Date.now(); started = w.started; print = now;
    } else if (Date.now() - Math.max(since, w.last) >= quietMs) return;     // the window also restarts at an answer that arrived between two polls
    if (Date.now() - t0 >= timeoutMs) throw new Error(`timed out after ${timeoutMs} ms waiting for ${what} (${quietMs} ms without a request or a change); last: ${why}`);
    await pause(intervalMs);
  }
}

export async function exited(proc, { timeoutMs = 20000 } = {}) {
  if (proc.exitCode !== null || proc.signalCode !== null) return true;
  return new Promise((resolve) => { const t = setTimeout(() => resolve(false), timeoutMs); proc.once('exit', () => { clearTimeout(t); resolve(true); }); });
}
