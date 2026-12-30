// macOS GUI driver for a real-build UI audit. Runs IN the audited user's GUI session (osascript -l JavaScript gui.js COMMAND ...), on the account or VM
// where the app was installed from its DMG. Input is posted with CoreGraphics; the accessibility tree is read through System Events, so the account
// running it needs the Accessibility permission (System Settings > Privacy & Security > Accessibility) for the process that starts osascript.
// Commands (screen points, origin top-left):
//   click X Y | dclick X Y | rclick X Y | move X Y | drag X1 Y1 X2 Y2
//   scroll X Y LINES          wheel at a point (negative = down)
//   type TEXT                 keystrokes through System Events (never pass a secret here: the shell history keeps it)
//   key CODE [cmd,shift,alt,ctrl]
//   front PROCESS             bring a process to the front
//   windows                   visible processes and their window titles, positions and sizes (JSON)
//   ax PROCESS [DEPTH]        the accessibility tree of PROCESS's windows (JSON: role, subrole, name, title, desc, value, enabled, pos, size, kids)
//   press PROCESS NAME [N]    AXPress the Nth (default 0) button/link/checkbox whose name, title or description is NAME (the search stops at
//                             that match: on a long page, such as the launcher's About / Legal list, a full walk takes many minutes)
//   copytext PROCESS          the visible text of PROCESS's front window, fast: Select All and Copy in it, then the pasteboard (the selection is
//                             left in the window; click once to clear it). Use it where `ax` is too slow; it gives no positions.
ObjC.import('CoreGraphics');
ObjC.import('Foundation');
ObjC.import('AppKit');

function sleep(s) { $.NSThread.sleepForTimeInterval(s); }
function mouse(type, x, y, button) {
  const e = $.CGEventCreateMouseEvent($(), type, $.CGPointMake(x, y), button || 0);
  $.CGEventPost(0, e); sleep(0.06);
}
function click(x, y, n, right) {
  const down = right ? 3 : 1, up = right ? 4 : 2;
  mouse(5, x, y); sleep(0.1);
  for (let i = 1; i <= (n || 1); i++) {
    let e = $.CGEventCreateMouseEvent($(), down, $.CGPointMake(x, y), right ? 1 : 0);
    $.CGEventSetIntegerValueField(e, 1, i); $.CGEventPost(0, e); sleep(0.05);
    e = $.CGEventCreateMouseEvent($(), up, $.CGPointMake(x, y), right ? 1 : 0);
    $.CGEventSetIntegerValueField(e, 1, i); $.CGEventPost(0, e); sleep(0.08);
  }
}
const FLAGS = { cmd: 1 << 20, shift: 1 << 17, alt: 1 << 19, ctrl: 1 << 18 };
const MOD_KEYS = { cmd: 55, shift: 56, alt: 58, ctrl: 59 };
function key(code, mods) {
  let f = 0; (mods || []).forEach(m => { f |= FLAGS[m]; });
  for (const down of [true, false]) {
    const e = $.CGEventCreateKeyboardEvent($(), code, down);
    if (f) $.CGEventSetFlags(e, f);
    $.CGEventPost(0, e); sleep(0.04);
  }
  // Release each modifier with no flags set. Without this the session can keep the modifiers as held, and the next mouse event carries
  // them: a later `drag` in a DMG window then becomes a Command-Option drag, which makes an alias in /Applications instead of a copy.
  (mods || []).forEach(m => {
    const e = $.CGEventCreateKeyboardEvent($(), MOD_KEYS[m], false);
    $.CGEventSetFlags(e, 0); $.CGEventPost(0, e); sleep(0.02);
  });
}
function safe(f) { try { return f(); } catch (e) { return null; } }
function node(el, depth, max) {
  const o = {
    role: safe(() => el.role()), subrole: safe(() => el.subrole()),
    name: safe(() => el.name()), title: safe(() => el.title()), desc: safe(() => el.description()),
    value: safe(() => { const v = el.value(); return (v === null || typeof v === 'object') ? null : String(v).slice(0, 2000); }),
    help: safe(() => el.help()), enabled: safe(() => el.enabled()), focused: safe(() => el.focused()),
    pos: safe(() => el.position()), size: safe(() => el.size()),
  };
  Object.keys(o).forEach(k => { if (o[k] === null || o[k] === '' || o[k] === undefined) delete o[k]; });
  if (depth < max) {
    const kids = safe(() => el.uiElements()) || [];
    if (kids.length) o.kids = kids.map(k => node(k, depth + 1, max));
  }
  return o;
}
function find(el, name, out, depth, want) {
  if (depth > 60 || out.length > want) return;
  const role = safe(() => el.role());
  const labels = [safe(() => el.name()), safe(() => el.title()), safe(() => el.description())];
  if (['AXButton', 'AXLink', 'AXCheckBox', 'AXRadioButton', 'AXMenuItem', 'AXPopUpButton'].includes(role) && labels.includes(name)) out.push(el);
  (safe(() => el.uiElements()) || []).forEach(k => find(k, name, out, depth + 1, want));
}
function run(argv) {
  const cmd = argv[0];
  const se = Application('System Events');
  if (cmd === 'click') { click(+argv[1], +argv[2], 1); return 'ok'; }
  if (cmd === 'dclick') { click(+argv[1], +argv[2], 2); return 'ok'; }
  if (cmd === 'rclick') { click(+argv[1], +argv[2], 1, true); return 'ok'; }
  if (cmd === 'drag') {
    const [x1, y1, x2, y2] = argv.slice(1, 5).map(Number);
    mouse(5, x1, y1); sleep(0.2); mouse(1, x1, y1); sleep(0.3);
    for (let i = 1; i <= 20; i++) { mouse(6, x1 + (x2 - x1) * i / 20, y1 + (y2 - y1) * i / 20); sleep(0.05); }
    sleep(0.5); mouse(2, x2, y2); return 'ok';
  }
  if (cmd === 'scroll') {
    mouse(5, +argv[1], +argv[2]); sleep(0.1);
    const n = +argv[3], step = n < 0 ? -1 : 1;
    for (let i = 0; i < Math.abs(n); i++) { const e = $.CGEventCreateScrollWheelEvent($(), 1, 1, step * 3); $.CGEventPost(0, e); sleep(0.03); }
    return 'ok';
  }
  if (cmd === 'move') { mouse(5, +argv[1], +argv[2]); return 'ok'; }
  if (cmd === 'type') { sleep(0.4); se.keystroke(argv.slice(1).join(' ')); return 'ok'; }   // the wait: right after a click the first keys were lost
  if (cmd === 'key') { key(+argv[1], argv[2] ? argv[2].split(',') : []); return 'ok'; }
  if (cmd === 'front') { se.processes.byName(argv[1]).frontmost = true; return 'ok'; }
  if (cmd === 'windows') {
    return JSON.stringify(se.processes.whose({ backgroundOnly: false })().map(p => ({
      name: p.name(), front: p.frontmost(), windows: safe(() => p.windows().map(w => [w.name(), w.position(), w.size()])) })), null, 1);
  }
  if (cmd === 'ax') {
    const p = se.processes.byName(argv[1]);
    const max = +(argv[2] || 40);
    return JSON.stringify((safe(() => p.windows()) || []).map(w => node(w, 0, max)), null, 1);
  }
  if (cmd === 'press') {
    const out = [];
    const n = +(argv[3] || 0);
    (safe(() => se.processes.byName(argv[1]).windows()) || []).forEach(w => find(w, argv[2], out, 0, n));
    const el = out[n];
    if (!el) return `no control named ${JSON.stringify(argv[2])} (found ${out.length})`;
    el.actions.byName('AXPress').perform(); return 'pressed';
  }
  if (cmd === 'copytext') {
    se.processes.byName(argv[1]).frontmost = true; sleep(0.4);
    const pb = $.NSPasteboard.generalPasteboard; pb.clearContents;
    key(0, ['cmd']); sleep(0.2); key(8, ['cmd']); sleep(0.6);
    const t = pb.stringForType($.NSPasteboardTypeString);
    return t.isNil() ? '' : t.js;
  }
  return 'unknown command: ' + cmd;
}
