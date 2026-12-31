// Launcher page logic. External file (CSP script-src 'self'): no inline script, no eval, no HTML injection.
// Every value that reaches the DOM goes through textContent; no URL from data is ever turned into a link.
(() => {
  "use strict";

  const invoke = (name, args) => window.__TAURI__.core.invoke(name, args || {});
  const $ = (id) => document.getElementById(id);
  const out = $("out");
  const say = (t) => (out.textContent = t);
  const run = (name) => async () => {
    say("Working…");
    try { say(await invoke(name) || "Done."); }
    catch (e) { say("Error:\n" + e); }
  };

  $("check").onclick = run("device_report");

  // Native-first: start the control plane from the frozen sidecar (no Docker), then open it. The window says "opened in your
  // browser" only when the system's opener reported success (open_ui's answer). Otherwise it says what happened and shows the
  // app's plain address to open by hand: it carries no secret; the page that opens it asks to be signed in and shows a code,
  // which the person types under "Sign-in requests" (docs/LOCAL_API_SECURITY.md 4.3).
  // Every Start & open, address request and Stop takes a new generation; an answer that arrives after a newer action (a late
  // open after Stop, the first of a double click) is dropped instead of overwriting what the window says now.
  let openGen = 0, starting = false, linkGen = -1;   // linkGen: the generation an address request is in flight for
  const hideLink = () => {
    $("signin-link-url").value = "";
    $("signin-link-msg").textContent = "";
    $("signin-link").hidden = true;
  };
  const showLink = (link) => {
    hideLink();
    if (!link) return false;
    $("signin-link-url").value = link;
    $("signin-link").hidden = false;
    // the window is short (640 px): bring the address into view under the status text
    try { $("signin-link").scrollIntoView({ block: "nearest" }); } catch (e) { /* not essential */ }
    return true;
  };
  $("signin-link-copy").onclick = async () => {
    const v = $("signin-link-url").value;
    if (!v) return;
    try { await navigator.clipboard.writeText(v); $("signin-link-msg").textContent = "Copied. Paste it into your browser's address bar."; }
    catch (e) { $("signin-link-url").select(); $("signin-link-msg").textContent = "Could not copy: the address is selected, copy it with the keyboard."; }
  };
  $("signin-link-get").onclick = async () => {
    if (linkGen === openGen || starting) return;   // one request at a time; Start & open brings its own address
    const gen = openGen;
    linkGen = gen;
    try {
      const r = openAnswer(await invoke("open_ui", { linkOnly: true }));
      if (gen !== openGen) return;
      if (!showLink(r.link)) say("The app's address is not available. Press “Start & open” to try again.");
    } catch (e) { if (gen === openGen) { hideLink(); say("Could not show the app's address:\n" + e); } }
    finally { if (linkGen === gen) linkGen = -1; }
  };
  // The app's service started without its saved keys (a cancelled, denied or timed-out prompt, a locked keychain or keyring): said on the home
  // too, with the launcher's own reason, not only in the Model view (B8-01 N-L5). `key_problem` comes from open_ui; nothing else is asked for
  // it. `key_store` is this platform's store as the launcher names it (credentials_key.rs STORE_NAME, B8-01 N-C2): a keychain or a keyring is
  // unlocked; Windows Credential Manager is not, and asks nothing.
  // `key_unlock` false: the cause is one that unlocking does not fix (a missing item), so no unlock step follows its own way out.
  // A key that does not open the saved keys (`key_mismatch`, the sidecar's own words, B8-01 W-N2) is said too: pressing Start & open again
  // does not change it, so no such step is offered. With no saved keys in the app's folder (`key_saved` false, B8-01 W-C7) nothing is said
  // of reading saved keys again.
  const keyNote = (r) => {
    const mismatch = str(obj(r).key_mismatch);
    const why = mismatch || str(obj(r).key_problem);
    if (!why) return "";
    if (obj(r).key_saved === false) return "\nThe app's credential store is not open: " + why;
    if (mismatch) return "\nSaved keys cannot be read now: " + mismatch;
    // a missing item (or a key kept in another store) gives its own way out; unlocking or answering a prompt does not fix it (B8-01 N-D4)
    if (obj(r).key_unlock === false) return "\nSaved keys cannot be read now: " + why;
    const store = str(obj(r).key_store);
    const hint = store === "Windows Credential Manager" ? ""
      : " (unlock " + (store || "the computer's secret store") + " or answer the prompt if one asks)";
    return "\nSaved keys cannot be read now: " + why + " Press “Start & open” again to read them once more" + hint
      + "; the running app then gets them, with no restart.";
  };
  const openAnswer = (raw) => {
    try { const r = JSON.parse(raw); if (r && typeof r.opened === "string") return r; } catch (e) { /* below */ }
    return { opened: "failed", detail: "the launcher gave an unexpected answer", link: "" };
  };

  // Sign-in requests (docs/LOCAL_API_SECURITY.md 4.3): while the control plane this window started runs, it is asked every
  // SIGNIN_POLL_MS how many browser pages wait to be signed in. This window never shows their codes: the person types the code
  // their own page shows, so nobody else's request can be put in front of them to approve. Sign in and Deny all go to the
  // control plane over the launcher's authenticated channel.
  const SIGNIN_POLL_MS = 2000;
  const CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789";
  let signinTimer = null;
  const normaliseCode = (typed) => {
    const raw = String(typed || "").toUpperCase().replace(/[\s-]/g, "");
    if (raw.length !== 6 || [...raw].some((c) => !CODE_ALPHABET.includes(c))) return "";
    return raw.slice(0, 3) + "-" + raw.slice(3);
  };
  const renderRequests = (r) => {
    const waiting = r && Number.isInteger(r.waiting) && r.waiting > 0 ? r.waiting : 0;
    $("signin-requests-count").textContent = waiting === 0 ? "No browser page is waiting to be signed in." :
      waiting === 1 ? "1 browser page is waiting to be signed in." : waiting + " browser pages are waiting to be signed in.";
    $("signin-requests-contested").hidden = !(waiting && r.contested);
    // stays in view while there is something to say about the last decision
    $("signin-requests").hidden = waiting === 0 && !$("signin-requests-msg").textContent;
  };
  const decideSignin = async (code, approve) => {
    $("signin-approve").disabled = $("signin-deny-all").disabled = true;
    const msg = $("signin-requests-msg");
    try {
      const n = Number(JSON.parse(await invoke("signin_decide", { code, approve })).decided) || 0;
      msg.textContent = code === "*" ? (n === 1 ? "Denied 1 waiting request." : "Denied " + n + " waiting requests.") :
        n ? "Signed in: the page that shows " + code + " opens in a moment." :
        "No waiting page shows " + code + ". Check the code on your browser page; it is valid for two minutes.";
      if (n && code !== "*") $("signin-code").value = "";
    } catch (e) { msg.textContent = String(e); }
    $("signin-approve").disabled = $("signin-deny-all").disabled = false;
    pollRequests();
  };
  const approveTyped = () => {
    const code = normaliseCode($("signin-code").value);
    if (!code) { $("signin-requests-msg").textContent = "That is not a sign-in code: a code has six letters and digits, like ABC-DEF."; return; }
    decideSignin(code, true);
  };
  $("signin-approve").addEventListener("click", approveTyped);
  $("signin-code").addEventListener("keydown", (ev) => { if (ev.key === "Enter") { ev.preventDefault(); approveTyped(); } });
  $("signin-deny-all").addEventListener("click", () => decideSignin("*", false));
  const pollRequests = async () => {
    clearTimeout(signinTimer);
    signinTimer = null;
    const gen = openGen;
    let r = null;
    try { r = JSON.parse(await invoke("signin_requests")); } catch (e) { r = null; }
    if (gen !== openGen) return;
    if (r && r.running === false) { renderRequests(null); return; }    // stopped: nothing to ask about, no more polling
    if (r) renderRequests(r);
    signinTimer = setTimeout(pollRequests, SIGNIN_POLL_MS);
  };
  const stopRequests = () => { clearTimeout(signinTimer); signinTimer = null; $("signin-requests-msg").textContent = ""; $("signin-code").value = ""; renderRequests(null); };

  $("start").onclick = async () => {
    if (starting) return;                  // a double click starts and opens once
    const gen = ++openGen;
    starting = true;
    try { await startAndOpen(gen); } finally { if (gen === openGen) starting = false; }
  };
  const startAndOpen = async (gen) => {
    const current = () => gen === openGen;
    hideLink();
    say("Starting the control plane…");
    let url;
    try { url = await invoke("start_native"); } catch (e) { if (current()) say("Error:\n" + e); return; }
    if (current()) $("signin-code-origin").textContent = String(url).replace(/\/+$/, "");   // the exact origin a page must show
    if (!current()) return;
    $("signin-link-get").hidden = false;
    pollRequests();
    say("Running at " + url + ". Opening your browser…");
    let r;
    try { r = openAnswer(await invoke("open_ui")); }
    catch (e) { if (current()) say("Running at " + url + ", but the app was not opened.\nError:\n" + e); return; }
    const note = keyNote(r) + await legacyNote();
    if (!current()) return;
    if (r.opened === "confirmed") { say("Running at " + url + " — opened in your browser." + note); return; }
    const linked = showLink(r.link);
    const next = (linked ? "\nOpen the address below in your browser, then type the code it shows into this window." : "\nPress “Start & open” to try again.") +
      (r.revoke_failed ? "\nThe app could not cancel the link it tried to open. If a sign-in request appears that you did not make, press “Deny all waiting”." : "");
    if (r.opened === "started") {
      say("Running at " + url + ". Your browser was asked to open it, but did not confirm. If no browser window shows the app:" + next + note);
    } else {
      say("Running at " + url + ", but your browser could not be opened: " + (r.detail || "no reason given") + "." + next + note);
    }
  };
  $("stop").onclick = async () => { openGen++; starting = false; hideLink(); stopRequests(); $("signin-link-get").hidden = true; await run("stop_native")(); };

  // Advanced Docker controls appear only when Docker is actually present.
  $("docker-up").onclick = run("advanced_docker_up");
  $("docker-down").onclick = run("advanced_docker_down");
  // The destructive purge needs two deliberate steps. The launcher webview (macOS WKWebView) has no native
  // dialogs (the three window dialog functions are silent no-ops), so the confirmation is in the page: the first click
  // ARMS the button, and a second, deliberate click runs it. A single click never runs it. The confirming activation is
  // ignored for PURGE_CONFIRM_DELAY_MS after arming (a double-click, two quick Enter presses or a held key must not
  // confirm); during that moment the button says so and is aria-disabled (never `disabled`: it keeps keyboard focus).
  // It disarms by itself PURGE_ARM_MS after arming, on Escape, when focus leaves the button, and on any other click;
  // the state is shown as text (and a colour change), and announced through the live region.
  const PURGE_ARM_MS = 8000;
  const PURGE_CONFIRM_DELAY_MS = 800;
  const purge = $("docker-purge"), purgeMsg = $("purge-msg");
  const PURGE_LABEL = "Remove container data";
  let purgeTimer = null, purgeReadyTimer = null, purgeReady = false;
  const disarmPurge = (announce) => {
    if (purgeTimer === null) return;
    clearTimeout(purgeTimer);
    clearTimeout(purgeReadyTimer);
    purgeTimer = null;
    purgeReadyTimer = null;
    purgeReady = false;
    purge.textContent = PURGE_LABEL;
    purge.classList.remove("armed");
    purge.removeAttribute("aria-disabled");
    purgeMsg.textContent = announce ? "Cancelled. Nothing was removed." : "";
  };
  const armPurge = () => {
    purgeReady = false;
    purge.textContent = "Armed: confirm available in a moment";
    purge.classList.add("armed");
    purge.setAttribute("aria-disabled", "true");
    purgeMsg.textContent = "Not removed yet. Confirm becomes available in a moment; then press the button again to remove the container data. It cancels itself 8 seconds after the first press. Native data is untouched.";
    purgeReadyTimer = setTimeout(() => {
      purgeReady = true;
      purge.textContent = "Click again to confirm: remove container data";
      purge.removeAttribute("aria-disabled");
      purgeMsg.textContent = "Not removed yet. Press the button again to remove the container data. It cancels itself 8 seconds after the first press. Native data is untouched.";
    }, PURGE_CONFIRM_DELAY_MS);
    purgeTimer = setTimeout(() => disarmPurge(true), PURGE_ARM_MS);
  };
  purge.onclick = async () => {
    if (purgeTimer === null) { armPurge(); return; }
    if (!purgeReady) return;            // inside the delay: the early activation is ignored and the button stays armed
    disarmPurge(false);
    await run("advanced_docker_purge")();
  };
  purge.onblur = () => disarmPurge(true);
  document.addEventListener("click", (ev) => { if (ev.target !== purge) disarmPurge(true); }, true);
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") disarmPurge(true);
    // a held Enter auto-repeats keydown (and so click): the repeats of the button's own activation key never count
    else if (ev.repeat && ev.target === purge && (ev.key === "Enter" || ev.key === " ")) ev.preventDefault();
  }, true);
  // Warn (never act) when an OLD unauthenticated service is still running on port 8787.
  const legacyNote = async () => {
    try {
      const w = await invoke("legacy_service_warning");
      return w ? "\n\nWARNING: " + w : "";
    } catch (e) { return ""; }
  };
  legacyNote().then((n) => { if (n) say(out.textContent + n); });
  // The Apps screen is the same in every build: the suite's services as its imported manifest lists them (status and links),
  // the command that starts the suite, its model.env, and the connections (through the sidecar's `config` command). Only the
  // mechanics differ: the Mac App Store build ("mas") has no Docker commands and says the suite runs outside the app; the
  // default build shows its Docker controls only when Docker is actually present.
  let isMas = false, hasDocker = false;
  // The Mac App Store build names itself as its App Store record does ("rAIls Apps", App Review Guideline 2.3.8) and shows
  // no candidate or Docker wording (2.2). The launcher sets the window title the same way (main.rs, STORE_WINDOW_TITLE).
  const STORE_NAME = "rAIls Apps";
  const applyStoreText = () => {
    document.title = STORE_NAME;
    document.querySelector("header h1").textContent = STORE_NAME;
    $("tagline").textContent = "Your apps as one governed system, on your Mac.";
    $("release-line").remove();
    $("about-private-note").textContent = "Licence, warranty and source-code information for this version.";
    // "Check this device" runs the server's agent-runtime readiness report (`redevops-sidecar bootstrap`): containment and
    // execution-class verdicts for running host processes and containers, which this build never does, plus a model line read
    // only from environment variables. It does no hardware or model discovery (that is Settings > Models, "Look for a model
    // server"), and in the Store build it would show a blocked-by-design verdict as an error and a model line that ignores the
    // model chosen here. The Store build does not offer it.
    $("check").remove();
    if (out.textContent.startsWith("Click")) out.textContent = "Click \u201cStart & open\u201d to begin.";   // the initial hint only
  };
  // The Store build's own identifier, version and build number (its Info.plist, read by the launcher): About / Legal shows them
  // instead of the shared record's default-build values. Empty until known, and in every other build.
  let storeIdentity = {};
  const flavourKnown = (async () => {
    try { isMas = (await invoke("flavour")) === "mas"; } catch (e) { isMas = false; }
    $("conn-manifest-default").hidden = isMas;           // the suite's default state folder is named in the full desktop build only
    $("open-apps").hidden = false;                       // shown once the flavour (and so the Apps screen) is known
    if (!isMas) return;
    applyStoreText(); $("open-folders").hidden = false;
    try { storeIdentity = obj(JSON.parse(await invoke("store_identity"))); } catch (e) { storeIdentity = {}; }
  })();
  // Strict snap (Linux): the app reads only the folders the person chose through the desktop's file chooser, so it gets the Folders view
  // too. Every other build reads with the user's own permissions and has none.
  flavourKnown.then(async () => {
    if (isMas) return;
    try { if (await invoke("folders_available")) { portalFolders = true; $("open-folders").hidden = false; applyPortalText(); } }
    catch (e) { /* no Folders view */ }
  });
  flavourKnown.then(async () => {
    if (isMas) return;
    try { if (await invoke("docker_available")) { hasDocker = true; $("advanced").hidden = false; $("apps-docker").hidden = false; if (!$("view-apps").hidden) loadApps(); } }
    catch (e) { /* no Docker controls */ }
  });

  // ── Apps: checkable business-apps suite ───────────────────────────────────────────────
  // list_installable_apps (static metadata) and apps_status (which profiles are up) come from the
  // launcher's own Rust commands, wired to deploy/apps/compose.yml's profiles - see that file's
  // "PROFILES" header comment. Nothing here parses or renders anything from the Docker output itself.
  const appsSetStatus = (t) => { $("apps-status").textContent = t; };
  const appsShowError = (message) => {
    const box = $("apps-error");
    box.replaceChildren(el("p", { text: message }));
    box.hidden = false;
    appsSetStatus("");
  };

  // Whether this build can start the apps itself (list_installable_apps says why not, in plain words: the deb, AppImage, DMG and
  // Windows builds do not carry the suite's compose project, and the snap needs its Docker permission connected).
  // When it cannot, the reason is shown, no checkbox is offered and Apply stays disabled: it never offers an action that cannot run.
  // Apply is enabled only once the list and the running state have both loaded (never while loading, after a load error, or
  // while an apply is still running), so a click always does something.
  let appsAvailable = false, appsLoaded = false, appsApplying = false;
  let lastSuite = null;              // the suite text mentions Apply only where it can run: re-rendered when that becomes known
  const syncApply = () => { $("apps-apply").disabled = !(appsAvailable && appsLoaded) || appsApplying; };
  const setAppsAvailable = (why) => {
    appsAvailable = !why;
    $("apps-unavailable").textContent = why;
    $("apps-unavailable").hidden = !why;
    $("apps-private-note").hidden = !!why;
    syncApply();
    if (lastSuite !== null) renderSuite(lastSuite);
  };
  const loadApps = async () => {
    $("apps-error").hidden = true;
    $("apps-list").replaceChildren();
    appsLoaded = false;
    syncApply();
    appsSetStatus("Loading apps…");
    let apps, active;
    try {
      const listing = JSON.parse(await invoke("list_installable_apps"));
      apps = Array.isArray(listing) ? listing : (Array.isArray(obj(listing).apps) ? listing.apps : []);
      setAppsAvailable(Array.isArray(listing) ? "" : str(obj(listing).unavailable));
      if (!appsAvailable) { appsSetStatus(""); return; }
      active = new Set(JSON.parse(await invoke("apps_status")));
    } catch (e) { appsShowError("Could not load the apps list: " + e); return; }
    for (const a of apps) {
      const id = "app-" + a.profile;
      const cb = el("input", { type: "checkbox", id, name: "profile", value: a.profile });
      if (active.has(a.profile)) cb.checked = true;
      const label = el("label", { for: id, class: "app-row" },
        cb,
        el("span", { class: "app-label", text: a.label }),
        el("span", { class: "note", text: "Tested against " + a.tested_against.join(", ") }));
      $("apps-list").append(label);
    }
    appsLoaded = true;
    syncApply();
    appsSetStatus("");
  };

  $("apps-apply").onclick = async () => {
    if (!(appsAvailable && appsLoaded) || appsApplying) return;   // the button is disabled then; this only guards a stale event
    const checked = Array.from($("apps-list").querySelectorAll('input[name="profile"]:checked')).map((i) => i.value);
    appsSetStatus("Applying…");
    appsApplying = true;
    syncApply();
    try {
      await invoke("apply_selected_apps", { profiles: checked });
      appsSetStatus("Applied.");
    } catch (e) { appsShowError("Could not apply: " + e); }
    finally { appsApplying = false; syncApply(); }
  };

  const showApps = () => {
    disarmPurge(false);
    $("view-main").hidden = true;
    $("view-apps").hidden = false;
    $("apps-title").focus();
    if (hasDocker) loadApps();
    loadConn();
  };
  const hideApps = () => {
    disarmStep(false);
    clearConnFields();
    $("view-apps").hidden = true;
    $("view-main").hidden = false;
    $("open-apps").focus();
  };
  $("open-apps").onclick = showApps;
  $("apps-back").onclick = hideApps;

  // Status words of a suite service, from the launcher's probe (linked_urls_status): fixed sentences, shown as text.
  const STATES = ["up", "partial", "signin", "other", "error", "down", "unchecked"];

  // ── Folders, Mac App Store build: the folders this sandboxed app may read ───────────────────
  // folders_choose shows the system's folder panel (the launcher keeps a bookmark and holds the access), folders_list returns
  // {id, path, state} per folder, folders_remove takes the access away. The page sends only ids; paths are shown as text.
  let portalFolders = false;
  const FOLDER_STATES = {
    ok: "Readable.",
    unreadable: "Not readable: this app is not allowed to read this folder now (for example, its permissions were changed). Change them back, or remove it and choose another folder.",
    unavailable: "Not available: the folder was moved to the Trash, deleted, or is on a disk that is not connected. Remove it, then choose it again.",
  };
  // The strict snap: the access comes from the desktop's file chooser (XDG Desktop Portal) and stays in the desktop's own permission store.
  const applyPortalText = () => {
    FOLDER_STATES.unavailable = "Not available: the permission for this folder was removed in your desktop's settings, or the folder was moved, deleted or is on a drive that is not connected. Remove it, then choose it again.";
    $("folders-note").textContent = "This app is a confined snap: it can read only the folders you choose here, through your desktop's file chooser, and the folders inside them. " +
      "To use one in the app: Connections, Data sources, Add source, Local files, enter the folder's path on your disk, or the path of a folder inside it (not a path under /run/user), then Connect & scan. " +
      "Removing a folder here ends the sources made from it; your desktop keeps the permission until you remove it in its settings. " +
      "A USB drive can also be allowed for the whole app with: snap connect railsapps:removable-media";
  };
  const foldersSetStatus = (t) => { $("folders-status").textContent = t; };
  const foldersShowError = (message) => {
    const box = $("folders-error");
    box.textContent = message;
    box.hidden = false;
    foldersSetStatus("");
  };
  const loadFolders = async () => {
    let rows;
    try { rows = arr(JSON.parse(await invoke("folders_list"))); }
    catch (e) { foldersShowError("Could not load the folders: " + e); return; }
    const list = $("folders-list");
    list.replaceChildren();
    for (const r of rows) {
      const f = obj(r), id = str(f.id), path = str(f.path);
      if (!/^[0-9a-f]{12}$/.test(id) || !path) continue;
      const state = Object.prototype.hasOwnProperty.call(FOLDER_STATES, f.state) ? f.state : "unavailable";
      const input = el("input", { type: "text", id: "folder-path-" + id, class: "mono", readonly: "", spellcheck: "false", "aria-label": "Path of the folder" });
      input.value = path;
      input.onfocus = () => input.select();
      const remove = el("button", { type: "button", text: "Remove", "aria-label": "Remove access to " + path });
      remove.onclick = async () => {
        $("folders-error").hidden = true;
        remove.disabled = true;
        try {
          await invoke("folders_remove", { id });
          await loadFolders();
          foldersSetStatus("Removed access to " + path + ".");
          $("folders-choose").focus();
        } catch (e) { foldersShowError("Could not remove the folder: " + e); remove.disabled = false; }
      };
      list.append(el("div", { class: "folder-row", role: "group", "aria-label": path },
        input,
        el("span", { class: "folder-state state-" + state, text: FOLDER_STATES[state] }),
        remove));
    }
    if (!list.childElementCount) list.append(el("p", { class: "note", text: "No folder yet. Choose one to let Projects read it." }));
  };
  $("folders-choose").onclick = async () => {
    const btn = $("folders-choose");
    $("folders-error").hidden = true;
    btn.disabled = true;
    foldersSetStatus("Choose one or more folders in the window that opened…");
    try {
      const n = Number(await invoke("folders_choose")) || 0;
      await loadFolders();
      foldersSetStatus(n === 0 ? "No folder was added." : n === 1 ? "Added 1 folder." : "Added " + n + " folders.");
    } catch (e) { foldersShowError("Could not add the folder: " + e); await loadFolders(); }
    finally { btn.disabled = false; btn.focus(); }
  };
  const showFolders = () => {
    $("view-main").hidden = true;
    $("view-folders").hidden = false;
    $("folders-error").hidden = true;
    foldersSetStatus("");
    $("folders-title").focus();
    loadFolders();
  };
  const hideFolders = () => {
    $("view-folders").hidden = true;
    $("view-main").hidden = false;
    $("open-folders").focus();
  };
  $("open-folders").onclick = showFolders;
  $("folders-back").onclick = hideFolders;
  // A folder can also arrive from Finder ("Open With", a drop on the Dock icon): show it when the window comes back.
  window.addEventListener("focus", () => { if (!$("view-folders").hidden) loadFolders(); });

  // ── Model: the model that answers Sidekick ───────────────────────────────────────────────────────────
  // Every build. Every action is one launcher command that runs the sidecar's `model` command and returns its JSON answer. A key
  // typed here is sent once to be kept in the app's encrypted credential store; the answers say only whether a key is kept
  // ("key_stored"). "List models" sends the address and the typed key once to read the server's model list; nothing is kept.
  const MODEL_ID = /^me_[0-9a-f]{10}$/;
  const modelSetStatus = (t) => { $("model-status").textContent = t; };
  const modelShowError = (message) => {
    const box = $("model-error");
    box.textContent = message;
    box.hidden = false;
  };
  const modelCats = () => [...document.querySelectorAll("#model-cats input[type=checkbox]")].filter((c) => c.checked).map((c) => c.value);
  // Roles are sent only when one is ticked: none ticked keeps the endpoint for everything it may receive.
  const ROLE_WORDS = { sidekick: "Sidekick", apps: "the business apps", planner: "planning" };
  const modelRoles = () => [...document.querySelectorAll("#model-roles input[type=checkbox]")].filter((c) => c.checked).map((c) => c.value);
  const withRoles = (args) => { const r = modelRoles(); return r.length ? { ...args, roles: r } : args; };
  // Where the app keeps keys, in the sidecar's own words (credentials.words): shown as text.
  const showStoreWords = (res, id) => {
    const words = str(obj(res.credentials).words);
    if (!words) return;
    $(id).textContent = words;
    $(id).hidden = false;
  };
  let modelWords = {};
  // "Save anyway": offered only after Save's test failed, and it repeats that same save with the person's choice to keep it.
  let pendingAnyway = null;
  const offerSaveAnyway = (again) => { pendingAnyway = again; $("model-save-anyway").hidden = !again; if (again) $("model-save-anyway").focus(); };
  // What Save's test found (`check` in the answer), in words.
  const checkWords = (res, anyway) => {
    const words = str(obj(res.check).words);
    if (anyway) return " The address was kept although its test did not pass" + (words ? ": " + words : ".");
    return words ? " Test: " + words : " Press Test to check that it answers.";
  };
  const parseModel = (raw) => {
    const res = obj(JSON.parse(raw));
    // only NEW keys wait for the store: a key saved earlier stays with its address (B8-01 W-C4, N-L3). With no saved keys in the app's folder
    // (`key_saved` false, main.rs keys_saved, B8-01 W-C7 / N-R3) nothing is said of a key saved earlier
    if (str(res.keychain_problem)) {
      modelShowError(str(res.keychain_problem) + " A new key cannot be saved until this is solved"
        + (res.key_saved === false ? "." : "; a key saved earlier is kept."));
    }
    if (res.ok === false) {
      const err = new Error(str(res.words) || "That did not work.");
      err.code = str(res.error);                      // test_failed: Save's test did not pass; the person may choose "Save anyway"
      throw err;
    }
    if (res.categories) modelWords = obj(res.categories);
    showStoreWords(res, "model-store");
    return res;
  };
  // One status with Settings › Models (B8-01): "Selected" is the person's choice, never a claim that the model answers (nothing probes it; Test
  // does). Whether it can answer now comes from the sidecar's status: the endpoint's `usable`, `key` and `problem`, and `selected_words`.
  // An address that needs confirming again is used for nothing, selected or not: its row says so in the sidecar's words (B8-01 N1).
  const needsConsent = (e) => e.problem === "needs_consent" || e.needs_consent === true;
  const modelLine = (res, e, isServing, name) => {
    const selected = e.selected === true || (e.selected === undefined && isServing);
    if (needsConsent(e)) return "Not selected: it needs your confirmation again. " + (str(e.problem_words) || "Nothing is sent to it until you save it again.");
    if (!selected) return "Allowed, not selected.";
    const words = str(res.selected_words);
    if (e.usable === false && e.problem === "key_inaccessible") return "Selected · cannot answer now. " + (words || name + " is selected, but its key cannot be read now.");
    if (e.usable === false && e.problem === "key_missing") return "Selected · key missing. " + (words || name + " is selected, but its key is missing.");
    if (e.usable === false) return "Selected · cannot answer now. " + (words || str(e.problem_words));
    return "Selected. " + (words || "Your questions go to " + name + ".");
  };
  const keyLine = (e, creds) => {
    if (e.key_stored === true) {
      // the same words as Settings › Models (redevops-projects ContextPlaces.tsx keyWords), true also when the store's item is missing (B8-01 N-D2).
      // A row that cannot answer for another reason too (its address needs confirming, or its key may not travel there) is not promised to
      // answer once the store opens (B8-01 N-R2): only that the key is not removed
      const other = needsConsent(e) || (str(e.problem) !== "" && e.problem !== "key_inaccessible");
      if (e.key === "inaccessible" && other) return "Key: saved, but it cannot be read now. It is not removed.";
      if (e.key === "inaccessible") return "Key: saved, but it cannot be read now. It is not removed: once the app's credential store opens again, it is used without being entered again.";
      // its file is gone while the store is closed (B8-01 N-FD1): missing, and it can be typed again only once the store opens
      if (e.key === "missing" && obj(creds).available === false) return "Key: missing. It can be typed again under API key below once the app's credential store is open, then Save this address again.";
      if (e.key === "missing") return "Key: missing. Type it again under API key below, then Save this address again.";
      return "Key: saved.";
    }
    if (str(e.key_env)) return "Key: read from the variable " + str(e.key_env) + (e.key === "missing" ? ", which is not set for this app." : ".");
    return "No key.";
  };
  const renderModels = (res) => {
    const list = $("model-list");
    list.replaceChildren();
    const eps = arr(res.endpoints);
    const serving = str(res.serving);
    const creds = obj(res.credentials);
    // a key that does not open the saved keys (problem key_mismatch) is not fixed by Start & open: the store note above gives the sidecar's
    // words for it, which say what does (B8-01 W-N2)
    if (creds.available === false && !str(res.keychain_problem) && str(creds.problem) !== "key_mismatch") {
      list.append(el("p", { class: "note", text: "Start the app once (Start & open) to open its credential store; a key can be saved after that." }));
    }
    for (const e of eps.map(obj)) {
      const id = str(e.id);
      if (!MODEL_ID.test(id)) continue;
      const name = str(e.url) + (str(e.model) ? " (" + str(e.model) + ")" : "");
      const facts = [
        modelLine(res, e, id === serving, name),
        // the boundary the address has now: one saved as inside that no longer counts as inside is outside (that is why it needs confirming)
        e.boundary === "outside" || needsConsent(e) ? "Outside this computer's network." : "On this computer or its network.",
        keyLine(e, creds),
        "May receive: " + (arr(e.categories).map((c) => str(modelWords[c]) || str(c)).join("; ") || "nothing") + ".",
      ];
      const roles = arr(e.roles).map(str).filter((r) => Object.prototype.hasOwnProperty.call(ROLE_WORDS, r));
      if (roles.length) facts.push("Used for: " + roles.map((r) => ROLE_WORDS[r]).join(", ") + ".");
      const result = el("span", { class: "model-result", role: "status" });
      const test = el("button", { type: "button", text: "Test", "aria-label": "Test " + name });
      test.onclick = async () => {
        $("model-error").hidden = true;
        test.disabled = true;
        result.textContent = "Asking the model…";
        result.className = "model-result";
        try {
          const r = parseModel(await invoke("model_test", { id }));
          const t = obj(r.test);
          result.textContent = str(t.words) || (t.ok ? "The model answered." : "The model did not answer.");
          result.className = "model-result " + (t.ok === true ? "state-up" : "state-down");
        } catch (err) { result.textContent = ""; modelShowError("Could not test the model: " + (err.message || err)); }
        finally { test.disabled = false; }
      };
      const remove = el("button", { type: "button", text: "Remove", "aria-label": "Remove " + name });
      remove.onclick = async () => {
        $("model-error").hidden = true;
        remove.disabled = true;
        try {
          renderModels(parseModel(await invoke("model_remove", { id })));
          modelSetStatus("Removed " + name + ". Nothing more is sent there, starting with your next question.");
          $("model-detect").focus();
        } catch (err) { modelShowError("Could not remove it: " + (err.message || err)); remove.disabled = false; }
      };
      list.append(el("div", { class: "model-row", role: "group", "aria-label": name },
        el("span", { class: "model-name", text: name }),
        el("span", { class: "model-facts", text: facts.join(" ") }),
        test, remove, result));
    }
    if (!list.querySelector(".model-row")) list.append(el("p", { class: "note", text: "No model is chosen yet: Sidekick answers only from this app's own help and your documents, without a model." }));
  };
  const loadModels = async () => {
    try { renderModels(parseModel(await invoke("model_status"))); }
    catch (e) { modelShowError("Could not load the model settings: " + (e.message || e)); }
  };
  $("model-detect").onclick = async () => {
    const btn = $("model-detect");
    const box = $("model-local");
    $("model-error").hidden = true;
    btn.disabled = true;
    modelSetStatus("Looking for a model server on this computer…");
    box.replaceChildren();
    try {
      const res = parseModel(await invoke("model_detect"));
      const found = arr(res.found).map(obj);
      for (const f of found) {
        const url = str(f.url), server = str(f.server) || "A model server";
        const authorized = arr(f.authorized).map(str);
        for (const m of arr(f.models).map(str).filter(Boolean)) {
          const pick = el("button", { type: "button", text: authorized.includes(m) ? "Allowed" : "Use this model", "aria-label": "Use " + m + " from " + server });
          if (authorized.includes(m)) pick.disabled = true;
          const use = async (anyway) => {
            $("model-error").hidden = true;
            offerSaveAnyway(null);
            pick.disabled = true;
            try {
              const args = withRoles({ url, model: m, categories: modelCats() });
              if (anyway) args.saveAnyway = true;
              const res = parseModel(await invoke("model_use_local", args));
              renderModels(res);
              modelSetStatus("Sidekick may now use " + m + " on this computer." + checkWords(res, anyway));
              pick.textContent = "Allowed";
            } catch (err) {
              if (err.code === "test_failed") {
                modelShowError("Not saved: the test failed. " + (err.message || err) + " Start the model in its server and try again, or choose Save anyway.");
                offerSaveAnyway(() => use(true));
              } else modelShowError("Could not use that model: " + (err.message || err));
              pick.disabled = false;
            }
          };
          pick.onclick = () => use(false);
          box.append(el("div", { class: "model-row", role: "group", "aria-label": m + " (" + server + ")" },
            el("span", { class: "model-name", text: m }), el("span", { class: "model-facts", text: server + " at " + url }), pick));
        }
      }
      const checked = arr(res.checked).map(obj).map((c) => str(c.server)).filter(Boolean).join(" and ");
      if (!found.length) box.append(el("p", { class: "note", text: "No model server answered on the usual ports of this computer" + (checked ? " (looked for " + checked + ")" : "") + ". Start one, load a model in it, then look again; or give its address below." }));
      modelSetStatus(found.length ? "Found a model server on this computer. Pick a model." : "");
    } catch (e) { modelShowError("Could not look for a model server: " + (e.message || e)); modelSetStatus(""); }
    finally { btn.disabled = false; }
  };
  const save = async (anyway) => {
    const btn = $("model-save");
    $("model-error").hidden = true;
    offerSaveAnyway(null);
    const outsideRow = $("model-outside-row");
    btn.disabled = true;
    modelSetStatus(anyway ? "Saving without a passing test…" : "Testing, then saving…");
    try {
      const args = withRoles({
        url: $("model-url").value, model: $("model-name").value, key: $("model-key").value, categories: modelCats(),
        allowExternal: !outsideRow.hidden && $("model-outside").checked,
      });
      if (anyway) args.saveAnyway = true;
      const res = parseModel(await invoke("model_set_remote", args));
      $("model-key").value = "";
      outsideRow.hidden = true;
      $("model-outside").checked = false;
      renderModels(res);
      const a = obj(res.authorization);
      // with the store closed no new key was saved: a key it has is the one saved earlier, kept (B8-01 W-C4, N-L3)
      const kept = a.key_stored === true && obj(res.credentials).available === false;
      modelSetStatus("Saved " + str(a.url) + (kept ? ", with the key saved earlier kept." : a.key_stored === true ? " with its key." : " without a key.") + checkWords(res, anyway));
    } catch (e) {
      const msg = String(e.message || e);
      if (/outside your trust boundary/.test(msg)) { outsideRow.hidden = false; $("model-outside").focus(); }
      if (e.code === "test_failed") {
        modelShowError("Not saved: the test failed. " + msg + " Check the address, the model name and the key, or choose Save anyway.");
        offerSaveAnyway(() => save(true));
      } else modelShowError("Not saved: " + msg);
      modelSetStatus("");
    } finally { btn.disabled = false; }
  };
  $("model-save").onclick = () => save(false);
  $("model-save-anyway").onclick = () => { const again = pendingAnyway; offerSaveAnyway(null); if (again) again(); };
  // List the models of the server at the typed address (its /v1/models), with the typed key if any; the key stays in its field
  // for Save and is not kept by this. The names fill a picker; picking one fills "Model name".
  const hidePick = () => { $("model-pick").hidden = true; $("model-pick-label").hidden = true; $("model-pick").replaceChildren(); };
  $("model-list-names").onclick = async () => {
    const btn = $("model-list-names");
    $("model-error").hidden = true;
    hidePick();
    btn.disabled = true;
    modelSetStatus("Asking the server for its models…");
    try {
      const listArgs = { url: $("model-url").value, key: $("model-key").value, id: "" };
      if (!$("model-outside-row").hidden && $("model-outside").checked) listArgs.allowExternal = true;      // asked only after the person confirmed it
      const res = parseModel(await invoke("model_list", listArgs));
      const names = [...new Set(arr(res.models).map((m) => str(m) || str(obj(m).id)).filter(Boolean))].slice(0, 500);
      if (!names.length) { modelSetStatus(str(res.words) || "The server listed no model."); return; }
      const pick = $("model-pick");
      pick.append(el("option", { value: "", text: "Choose a model…" }));
      for (const n of names) pick.append(el("option", { value: n, text: n }));
      pick.hidden = false;
      $("model-pick-label").hidden = false;
      modelSetStatus(names.length === 1 ? "The server lists 1 model." : "The server lists " + names.length + " models.");
      pick.focus();
    } catch (e) {
      const msg = String(e.message || e);
      if (/outside your trust boundary/.test(msg)) { $("model-outside-row").hidden = false; $("model-outside").focus(); }
      modelShowError("Could not list the models: " + msg);
      modelSetStatus("");
    }
    finally { btn.disabled = false; }
  };
  $("model-pick").onchange = () => { if ($("model-pick").value) $("model-name").value = $("model-pick").value; };
  $("model-url").oninput = () => { $("model-outside-row").hidden = true; $("model-outside").checked = false; hidePick(); offerSaveAnyway(null); };
  $("model-name").addEventListener("input", () => offerSaveAnyway(null));
  $("model-key").addEventListener("input", () => offerSaveAnyway(null));
  const showModel = () => {
    $("view-main").hidden = true;
    $("view-model").hidden = false;
    $("model-error").hidden = true;
    modelSetStatus("");
    $("model-title").focus();
    loadModels();
  };
  const hideModel = () => {
    $("view-model").hidden = true;
    $("model-key").value = "";
    hidePick();
    $("view-main").hidden = false;
    $("open-model").focus();
  };
  $("open-model").onclick = showModel;
  $("model-back").onclick = hideModel;

  // ── Connections: business apps and suite services, in every build ─────────────────────────────────────
  // config_action runs the sidecar's `config` command (the op and its checked arguments on its stdin, with the credential store's
  // key) and returns its JSON answer. An app's fields are sent once; every typed field is emptied after it is sent, and answers never
  // contain a key. Addresses are shown as text and opened by the launcher; the page contacts nothing itself. A sidecar without the
  // command answers `unsupported`: the section is replaced by a plain note.
  const PROVIDER = /^[a-z][a-z0-9_]{0,63}$/;
  const SERVICE_ID = /^[a-z0-9][a-z0-9_-]{0,62}$/;
  const connSetStatus = (t) => { $("conn-status").textContent = t; };
  const connShowError = (message) => {
    const box = $("conn-error");
    box.textContent = message;
    box.hidden = false;
    connSetStatus("");
  };
  const connUnsupported = () => {
    $("conn-body").hidden = true;
    $("conn-store").hidden = true;
    $("conn-error").hidden = true;
    connSetStatus("");
    const note = $("conn-unsupported");
    note.textContent = "Connections cannot be changed from this window with this version of the app's service. Use Apps in the browser (Start & open) instead.";
    note.hidden = false;
  };
  class ConnUnsupported extends Error {}
  // Leaving the view empties every field typed and not sent.
  const clearConnFields = () => { for (const i of document.querySelectorAll("#conn input")) i.value = ""; };
  const connCall = async (op, args) => {
    const res = obj(JSON.parse(await invoke("config_action", { op, args: args || {} })));
    if (res.ok === false) {
      const code = str(res.error);
      if (code === "unsupported" || (op === "status" && code === "bad_request")) { connUnsupported(); throw new ConnUnsupported(); }
      throw new Error(str(res.words) || "That did not work.");
    }
    return res;
  };
  const connFail = (what) => (e) => { if (!(e instanceof ConnUnsupported)) connShowError(what + (e.message || e)); };
  const healthClass = (h) => (h === "ok" ? "state-up" : h === "bad" ? "state-down" : "state-unchecked");

  const connAppRow = (r) => {
    const provider = str(r.provider);
    const name = str(r.display_name) || provider;
    const connected = r.state === "VERIFIED_READ";
    const result = el("span", { class: "conn-result", role: "status" });
    const facts = [str(r.used_for), connected ? (str(r.verified) || "Connected.") : "Not connected."].filter(Boolean).join(" ");
    const fields = arr(r.credential_fields).map(obj).filter((f) => PROVIDER.test(str(f.name))).slice(0, 16);
    const form = el("div", { class: "conn-fields", role: "group", "aria-label": "Connect " + name });
    form.hidden = true;
    const inputs = [];
    for (const f of fields) {
      const fname = str(f.name);
      const id = "conn-f-" + provider + "-" + fname;
      const props = { type: f.secret === true ? "password" : "text", id, maxlength: "4096", autocomplete: "off", spellcheck: "false" };
      if (f.secret !== true && str(f.example)) props.placeholder = str(f.example);
      const input = el("input", props);
      input.dataset.field = fname;
      input.dataset.optional = f.optional === true ? "1" : "";
      inputs.push(input);
      form.append(el("label", { for: id, text: (str(f.label) || fname) + (f.optional === true ? " (optional)" : "") }), input);
    }
    const send = el("button", { type: "button", class: "primary", text: "Connect and check", "aria-label": "Connect and check " + name });
    form.append(send);
    const buttons = [];
    if (fields.length) {
      const open = el("button", { type: "button", text: connected ? "Change" : "Connect", "aria-expanded": "false", "aria-label": (connected ? "Change the connection of " : "Connect ") + name });
      open.onclick = () => {
        form.hidden = !form.hidden;
        open.setAttribute("aria-expanded", String(!form.hidden));
        if (!form.hidden && inputs.length) inputs[0].focus();
      };
      buttons.push(open);
    }
    send.onclick = async () => {
      $("conn-error").hidden = true;
      const values = {};
      for (const input of inputs) if (input.value.trim() || !input.dataset.optional) values[input.dataset.field] = input.value;
      send.disabled = true;
      connSetStatus("Checking with " + name + "…");
      try {
        const res = await connCall("connect", { provider, fields: values });
        const o = obj(res.outcome);
        if (o.verified === true) renderConn(res);        // refused: nothing was kept, the form stays open to try again
        connSetStatus(o.verified === true ? name + " accepted it: connected." : (str(o.detail) || str(res.words) || name + " did not accept it; nothing was kept."));
      } catch (e) { connFail("Not connected: ")(e); }
      finally {
        for (const input of inputs) input.value = "";
        send.disabled = false;
      }
    };
    if (connected && r.can_check !== false) {
      const check = el("button", { type: "button", text: "Check", "aria-label": "Check " + name });
      check.onclick = async () => {
        $("conn-error").hidden = true;
        check.disabled = true;
        result.textContent = "Checking…";
        try {
          const res = await connCall("check", { provider });
          const o = obj(res.outcome);
          renderConn(res);
          connSetStatus(o.verified === true ? name + " answered: the connection works." : (str(o.detail) || str(res.words) || name + " did not accept the saved key."));
        } catch (e) { result.textContent = ""; connFail("Could not check it: ")(e); check.disabled = false; }
      };
      buttons.push(check);
    }
    if (connected && r.can_disconnect !== false) {
      const off = el("button", { type: "button", text: "Disconnect", "aria-label": "Disconnect " + name });
      off.onclick = async () => {
        $("conn-error").hidden = true;
        off.disabled = true;
        try {
          renderConn(await connCall("disconnect", { provider }));
          connSetStatus("Disconnected " + name + ". Its key was removed from this computer.");
        } catch (e) { connFail("Could not disconnect it: ")(e); off.disabled = false; }
      };
      buttons.push(off);
    }
    return el("div", { class: "conn-row", role: "group", "aria-label": name },
      el("span", { class: "conn-name", text: name }),
      el("span", { class: "conn-state " + healthClass(connected ? str(r.health) : "mut"), text: facts }),
      ...buttons, result, form);
  };

  // Suite services: the ones the configuration lists, from the imported suite manifest (console, suites, cores) or linked by the
  // person, the same in every build. There is no second list of apps or ports in the launcher. Each row's status comes from the
  // launcher (linked_urls_status, at the health path the manifest names), never from the page; Open goes through the launcher.
  const KIND_ORDER = ["console", "suite", "core"];
  let serviceRows = [];
  const PROBE_BATCH = 24;                 // the most addresses one linked_urls_status call checks; every row is checked, in batches
  // Each check has a generation; a re-render or a new check starts the next one. An older check stops between batches and leaves
  // the rows and "Check again" alone, so it never writes statuses onto rows that were replaced (review of #1200, D-3).
  let probeGen = 0;
  const probeServices = async () => {
    const gen = ++probeGen;
    const rows = serviceRows;
    if (!rows.length) return;
    $("suite-recheck").disabled = true;
    for (const r of rows) { r.state.className = "linked-state state-unchecked"; r.state.textContent = "Checking…"; }
    try {
      for (let at = 0; at < rows.length; at += PROBE_BATCH) {
        if (gen !== probeGen) return;
        const part = rows.slice(at, at + PROBE_BATCH);
        let res = [];
        try { res = arr(JSON.parse(await invoke("linked_urls_status", { urls: part.map((r) => r.url), health: part.map((r) => r.health) }))); }
        catch (e) { res = []; }
        if (gen !== probeGen) return;
        part.forEach((r, i) => {
          const st = obj(res[i]);
          const s = STATES.includes(st.state) ? st.state : "unchecked";
          r.state.className = "linked-state state-" + s;
          r.state.textContent = str(st.text) || "Not checked.";
        });
      }
    } finally { if (gen === probeGen) $("suite-recheck").disabled = false; }
  };
  $("suite-recheck").onclick = probeServices;
  const renderServices = (linked) => {
    const list = $("conn-services");
    list.replaceChildren();
    const rows = [];
    const seen = new Set();
    for (const l of arr(linked).map(obj)) {
      const id = str(l.id), url = str(l.url);
      if (!SERVICE_ID.test(id) || !url || seen.has(id)) continue;
      seen.add(id);
      const kind = str(l.kind);
      rows.push({ id, label: str(l.label) || id, url, health: /^\/[A-Za-z0-9._~\/-]{0,63}$/.test(str(l.health)) ? str(l.health) : "",
                  rank: KIND_ORDER.includes(kind) ? KIND_ORDER.indexOf(kind) : KIND_ORDER.length });
    }
    rows.sort((a, b) => a.rank - b.rank);
    probeGen++;                           // a check still running belongs to the rows being replaced: it stops and writes nothing
    serviceRows = rows.slice(0, 64);      // every row the configuration keeps (at most 64): each one has Open and Remove
    for (const r of serviceRows) {
      r.state = el("span", { class: "linked-state state-unchecked", text: "Not checked yet." });
      const open = el("button", { type: "button", text: "Open", "aria-label": "Open " + r.label + " in the browser" });
      open.onclick = async () => {
        $("conn-error").hidden = true;
        try {
          const how = await invoke("linked_url_open", { url: r.url });
          connSetStatus(how === "confirmed" ? "Opened " + r.label + " in your browser."
            : "Asked your browser to open " + r.label + "; it did not confirm. If nothing opened, open " + r.url + " in your browser yourself.");
        } catch (e) { connShowError("Could not open it: " + e); }
      };
      const unlink = el("button", { type: "button", text: "Remove", "aria-label": "Remove the link to " + r.label });
      unlink.onclick = async () => {
        $("conn-error").hidden = true;
        unlink.disabled = true;
        try {
          renderConn(await connCall("unlink", { id: r.id }));
          connSetStatus("Removed the link to " + r.label + ".");
          $("conn-link-id").focus();
        } catch (e) { connFail("Could not remove it: ")(e); unlink.disabled = false; }
      };
      list.append(el("div", { class: "conn-row", role: "group", "aria-label": r.label },
        el("span", { class: "conn-name", text: r.label }), el("span", { class: "conn-url mono", text: r.url }), r.state, open, unlink));
    }
    $("suite-recheck").hidden = !serviceRows.length;
    if (!serviceRows.length) { list.append(el("p", { class: "note", text: "No suite service is listed yet. Import the suite's connections below, or link a service." })); return; }
    probeServices();
  };

  // How the suite is started: the same words in every build, with the command; this app never runs it (it is long, needs Docker
  // and a terminal, and writes the suite's keys). The folder is the one the imported manifest names, shown as text.
  const shellQuote = (p) => "'" + p.replace(/'/g, "'\\''") + "'";
  const renderSuite = (suite) => {
    lastSuite = suite;
    const s = obj(suite);
    const folder = str(s.folder);
    const project = str(s.compose_project);
    const where = isMas
      ? "The suite runs outside this app, on this Mac or another computer, and is started there. "
      : "This app does not run ./suite.sh: you start the suite in Terminal, in the suite's folder. " +
        (hasDocker && appsAvailable ? "(Apply, above, only starts or stops the checked domain suites' containers with Docker Compose where this build can; " +
                     "it does not run ./suite.sh or import the connections.) " : "");
    $("suite-how").textContent = folder
      ? where + "Its manifest" + (project ? " (" + project + ")" : "") + " says it was started in " + folder +
        ". There, ./suite.sh up starts it or applies a change, ./suite.sh status shows each service, ./suite.sh down stops it. " +
        "After an up that changes the services, import its connections again."
      : where + "No suite is imported yet. The community suite is a free set of business apps (a CRM, an ERP, a support desk and others) " +
        "that you run yourself with Docker, on this computer or another one; this app connects to it and does not start it. How to start " +
        "it is described at github.com/redevops-io/agentic-os, in the folder deploy/apps. Its start command prints the folder of its " +
        "connection manifest; then import its connections below.";
    $("suite-cmd").textContent = (folder ? "cd " + shellQuote(folder) : "cd deploy/apps") + "\n./suite.sh up\n./suite.sh status";
  };

  // The suite's model.env: the copies this app keeps up to date, and the ones it could not remove (they may still hold a key).
  // Forget (DELETE /api/installation-config/suite-env in the browser; `suite_env_forget` here) needs two deliberate presses, like
  // "Remove container data"; stopping the tracking of copies that could not be removed is a separate control that first says
  // where a key may remain and, on its own second press, sends exactly those paths (drop_paths, as shown on the first press). A copy
  // another client added in between is not dropped; the answer names it. The answer's words are shown as they are.
  const STEP_ARM_MS = 8000, STEP_CONFIRM_DELAY_MS = 800;
  let step = null;
  const disarmStep = (announce) => {
    if (!step) return;
    const st = step;
    step = null;
    clearTimeout(st.timer);
    clearTimeout(st.readyTimer);
    st.btn.textContent = st.label;
    st.btn.classList.remove("armed");
    st.btn.removeAttribute("aria-disabled");
    if (announce) $("suite-env-msg").textContent = st.cancelled;
  };
  const armStep = (btn, cfg) => {
    disarmStep(false);
    const st = { btn, label: cfg.label, cancelled: cfg.cancelled, ready: false, run: cfg.run };
    step = st;
    btn.textContent = "Armed: confirm available in a moment";
    btn.classList.add("armed");
    btn.setAttribute("aria-disabled", "true");
    $("suite-env-msg").textContent = cfg.explain + " Confirm becomes available in a moment. It cancels itself 8 seconds after the first press.";
    st.readyTimer = setTimeout(() => {
      st.ready = true;
      btn.textContent = cfg.confirm;
      btn.removeAttribute("aria-disabled");
      $("suite-env-msg").textContent = cfg.explain + " Press the button again to confirm. It cancels itself 8 seconds after the first press.";
    }, STEP_CONFIRM_DELAY_MS);
    st.timer = setTimeout(() => disarmStep(true), STEP_ARM_MS);
  };
  const stepButton = (btn, cfg) => {
    btn.onclick = async () => {
      if (!step || step.btn !== btn) { armStep(btn, cfg()); return; }
      if (!step.ready) return;             // inside the delay: the early activation is ignored and the button stays armed
      const go = step.run;
      disarmStep(false);
      await go();
    };
    btn.onblur = () => { if (step && step.btn === btn) disarmStep(true); };
  };
  document.addEventListener("click", (ev) => { if (step && ev.target !== step.btn) disarmStep(true); }, true);
  document.addEventListener("keydown", (ev) => {
    if (!step) return;
    if (ev.key === "Escape") { disarmStep(true); ev.stopPropagation(); }      // Escape cancels the armed control; a second one leaves the view
    else if (ev.repeat && ev.target === step.btn && (ev.key === "Enter" || ev.key === " ")) ev.preventDefault();
  }, true);
  let envPending = [];
  const forgetEnv = async (dropPaths) => {
    const btn = dropPaths ? $("suite-env-drop") : $("suite-env-forget");
    btn.disabled = true;
    $("conn-error").hidden = true;
    try {
      const res = await connCall("suite_env_forget", dropPaths ? { drop_paths: dropPaths } : {});
      renderConn(res);
      $("suite-env-msg").textContent = str(obj(res.forgotten).words) || "Done.";
    } catch (e) { connFail("Not forgotten: ")(e); }
    finally { btn.disabled = false; }
  };
  stepButton($("suite-env-forget"), () => ({
    label: "Forget the suite's model.env", confirm: "Press again to confirm: forget the suite's model.env",
    cancelled: "Cancelled. Nothing was changed.",
    explain: "Not done yet. Forgetting stops writing the suite's model.env and deletes the copies this app can reach; the suite then uses its default model.",
    run: () => forgetEnv(null),
  }));
  stepButton($("suite-env-drop"), () => {
    const shown = envPending.slice();     // captured on the first press: the second press stops tracking these paths and no other
    return {
      label: "Stop tracking the copies not removed", confirm: "Press again to confirm: stop tracking them",
      cancelled: "Cancelled. The app still tracks them and removes them when it can.",
      explain: "Not done yet. A copy of model.env holding a key may remain at: " + shown.join(", ") +
        ". If you stop tracking these copies (only these), this app no longer tries to remove them; delete them yourself if they still exist.",
      run: () => forgetEnv(shown),
    };
  });
  const renderSuiteEnv = (env) => {
    const e = obj(env);
    const targets = arr(e.targets).map(str).filter(Boolean);
    const pending = arr(e.pending).map(obj).filter((p) => str(p.path));
    envPending = pending.map((p) => str(p.path));
    const err = str(e.error);
    disarmStep(false);
    $("suite-env").hidden = !targets.length && !pending.length && !err;
    $("suite-env-text").textContent = (targets.length
      ? "This app keeps the suite's model.env up to date at: " + targets.join(", ") + "."
      : "This app no longer writes the suite's model.env.") + (err ? " " + err : "");
    const list = $("suite-env-list");
    list.replaceChildren();
    for (const p of pending) list.append(el("li", { text: str(p.path) + ": " + str(p.why) }));
    $("suite-env-forget").hidden = !targets.length;
    // only once no copy is kept up to date: Forget runs first (a copy it cannot remove becomes pending and is listed), so the drop
    // control's first press lists exactly the copies it stops tracking (review of #1200, F-1)
    $("suite-env-drop").hidden = !pending.length || targets.length > 0;
  };

  const renderConn = (res) => {
    $("conn-unsupported").hidden = true;
    $("conn-body").hidden = false;
    showStoreWords(res, "conn-store");
    const list = $("conn-list");
    list.replaceChildren();
    const rows = (Array.isArray(res.connections) ? res.connections : arr(obj(res.connections).rows)).map(obj)
      .filter((r) => PROVIDER.test(str(r.provider)));
    for (const r of rows) list.append(connAppRow(r));
    if (!rows.length) list.append(el("p", { class: "note", text: "No business app can be connected from this window in this version." }));
    renderSuite(res.suite);
    renderServices(res.linked_services);
    renderSuiteEnv(res.suite_env);
  };
  const loadConn = async () => {
    $("conn-error").hidden = true;
    connSetStatus("Loading connections…");
    try { renderConn(await connCall("status")); connSetStatus(""); }
    catch (e) { connFail("Could not load the connections: ")(e); }
  };
  $("conn-link").onclick = async () => {
    const btn = $("conn-link");
    $("conn-error").hidden = true;
    btn.disabled = true;
    try {
      const label = $("conn-link-label").value.trim();
      const args = { id: $("conn-link-id").value.trim(), url: $("conn-link-url").value.trim() };
      if (label) args.label = label;
      renderConn(await connCall("link", args));
      connSetStatus("Linked " + (label || args.id) + ".");
      for (const id of ["conn-link-id", "conn-link-label", "conn-link-url"]) $(id).value = "";
    } catch (e) { connFail("Not linked: ")(e); }
    finally { btn.disabled = false; }
  };
  // Import suite connections: the system's file chooser (the only way in the Store build's sandbox, and the same in every build).
  // The person picks connection-manifest.json and keys.env; their TEXTS go to the launcher once (never a path) and are dropped here
  // right after. The launcher bounds them again; the sidecar resolves the manifest's key references from the chosen keys.env only.
  const MAX_MANIFEST_TEXT = 96 * 1024, MAX_KEYS_TEXT = 16 * 1024;
  const importSummary = (res) => {
    const imp = obj(res.imported);
    const linked = Array.isArray(imp.linked) ? imp.linked.length : 0;
    const conns = Array.isArray(imp.connections) ? imp.connections : [];
    const ok = conns.filter((c) => obj(c).connected === true).length;
    const refused = (Array.isArray(imp.refused) ? imp.refused : []).map((r) => str(obj(r).id) + ": " + str(obj(r).words)).filter((t) => t !== ": ");
    // the Store build writes no model.env outside its container: the sidecar says what to put there (never the key itself)
    const env = obj(imp.suite_env);
    const lines = env.store_build === true && Array.isArray(env.lines) ? env.lines.map(str).filter((l) => l) : [];
    $("conn-suite-env").textContent = lines.join("\n");
    $("conn-suite-env").hidden = !lines.length;
    return "Imported: " + linked + " linked, " + ok + " of " + conns.length + " apps connected." +
      (refused.length ? " Not done: " + refused.join(" ") : "") + (str(imp.words) ? " " + str(imp.words) : "") +
      (env.store_build === true && str(env.words) ? " " + str(env.words) : "");
  };
  $("conn-import").onclick = () => {
    $("conn-error").hidden = true;
    const input = $("conn-import-files");
    input.value = "";
    input.click();
  };
  $("conn-import-files").onchange = async () => {
    const input = $("conn-import-files");
    const files = Array.from(input.files || []);
    input.value = "";
    if (!files.length) return;
    const btn = $("conn-import");
    const manifest = files.find((f) => /\.json$/i.test(f.name));
    const keys = files.find((f) => f !== manifest && !/\.json$/i.test(f.name));
    if (!manifest || files.length > 2 || (files.length === 2 && !keys)) {
      connShowError("Not imported: choose connection-manifest.json, and keys.env from the same folder with it.");
      return;
    }
    if (manifest.size > MAX_MANIFEST_TEXT || (keys && keys.size > MAX_KEYS_TEXT)) {
      connShowError("Not imported: that is larger than a suite manifest and its keys file.");
      return;
    }
    btn.disabled = true;
    connSetStatus("Importing the suite connections…");
    let args = null;
    try {
      args = { manifest: await manifest.text() };
      if (keys) args.keys = await keys.text();
      const res = await connCall("import_manifest", args);
      renderConn(res);
      connSetStatus(importSummary(res));
    } catch (e) { connFail("Not imported: ")(e); }
    finally { args = null; btn.disabled = false; }
  };

  // ── AI agents: connect, list, disconnect ───────────────────────────────────────────────
  // The sidecar's own `agent` command owns every rule (scoped, read-only from here, expiring). This page sends a name and a client
  // type and shows what comes back. The default build keeps the token in a private file and never sends it here; the Mac App Store
  // build (no other app may read its files) returns client settings with the token ONCE, shown until this view is left, never stored.
  const agentsSetStatus = (t) => { $("agents-status").textContent = t; };
  const agentsShowError = (message) => {
    const box = $("agents-error");
    box.textContent = message;
    box.hidden = false;
    agentsSetStatus("");
  };
  const grantsText = (grants) => (grants || []).join(", ") || "no access";
  const when = (sec) => (sec ? new Date(sec * 1000).toLocaleString() : "never");
  // Whether the agent can reach the app, as the sidecar found it (its `health`: evidence, never the record alone). The actions (the new
  // settings, Reconnect) are on the app's own Agents page; this view says where. A sidecar that predates `health` sends none.
  const HEALTH_WORDS = {
    connected: "It reached the app since the app started.",
    needs_settings: "Its client's settings no longer lead to this app. Open the app, then Connections, Agents, to copy its new settings.",
    needs_reconnect: "Its token file is missing, so its client cannot sign in. Open the app, then Connections, Agents, and press Reconnect.",
  };
  const agentHealth = (a) => {
    const h = a.health;
    if (!h) return "";
    if (h.action === "connect_again") return "Its client's settings no longer lead to this app. Open the app, then Connections, Agents: revoke it and connect it again.";
    if (h.state === "connected" && h.action === "reconnect") return "It reached the app since the app started, but its token file is missing. Open the app, then Connections, Agents, and press Reconnect.";
    // connected by an earlier version, where its settings point can no longer be checked: the new settings are on the app's own page
    if (h.state === "not_seen" && h.action === "copy_settings") return "Not confirmed: it was connected by an earlier version of the app, and where its settings point can no longer be checked. If its client says the app is not running, open the app, then Connections, Agents, to copy its new settings.";
    if (h.state === "not_seen") return "Not confirmed. " + (h.detail || "");   // the sidecar's own sentence: it says whether the app is running
    return HEALTH_WORDS[h.state] || "";
  };
  const loadAgents = async () => {
    $("agents-error").hidden = true;
    $("agents-list").replaceChildren();
    agentsSetStatus("Loading…");
    let res;
    try { res = JSON.parse(await invoke("agents_list")); }
    catch (e) { agentsShowError("Could not load the connected agents: " + e); return; }
    const active = (res.agents || []).filter((a) => a.active);
    if (!active.length) $("agents-list").append(el("p", { class: "note", text: "No agent is connected." }));
    for (const a of active) {
      const btn = el("button", { type: "button", "data-agent": a.id, text: "Disconnect" });
      btn.setAttribute("aria-label", "Disconnect " + a.name);
      btn.onclick = async () => {
        btn.disabled = true;
        try { await invoke("agents_disconnect", { id: a.id }); await loadAgents(); agentsSetStatus("Disconnected " + a.name + "."); }
        catch (e) { agentsShowError("Could not disconnect: " + e); btn.disabled = false; }
      };
      $("agents-list").append(el("div", { class: "agent-row" },
        el("span", { class: "agent-name", text: a.name + (a.client ? " (" + a.client + ")" : "") }),
        btn,
        el("span", { class: "note", text: "May read: " + grantsText(a.grants) + ". Connected " + when(a.created_at) + ", last used " + when(a.last_used_at) + "." }),
        ...(agentHealth(a) ? [el("span", { class: "note agent-health", text: agentHealth(a) })] : [])));
    }
    agentsSetStatus("");
  };
  $("agent-connect").onclick = async () => {
    const name = $("agent-name").value.trim();
    $("agents-error").hidden = true;
    $("agent-result").hidden = true;
    if (!name) { agentsShowError("Give the agent a name you will recognise."); $("agent-name").focus(); return; }
    agentsSetStatus("Connecting…");
    $("agent-connect").disabled = true;
    try {
      const res = JSON.parse(await invoke("agents_connect", { name, client: $("agent-client").value }));
      $("agent-result-title").textContent = "Connected: " + res.agent.name;
      $("agent-result-setups").replaceChildren();
      if (Array.isArray(res.setup) && res.setup.length) {
        // What the settings hold decides the words (WX-2), never the bare presence of settings. The Mac App Store build: no other app may
        // read this app's files, so the settings carry the credential (`token_shown_once`); they are shown this once and kept nowhere here,
        // and leaving this view removes them from the page. Every other build: the settings name the agent's private token file on this
        // device (RAILS_TOKEN_FILE) and the bundled helper, and hold no credential.
        const lead = "It may read: " + grantsText(res.agent.grants) + ". It stops working in " + res.expires_in_days + " days. ";
        $("agent-result-note").textContent = res.token_shown_once === true
          ? lead + "Copy the settings for your client now: they contain the agent's credential and are shown only this once. Anyone who has them can read what this agent may read, until you disconnect it."
          : lead + "Copy the settings for your client: they hold no credential, only where the agent's private token file is on this device and the helper that reads it. Anyone who can read that file can read what this agent may read, until you disconnect it.";
        $("agent-result-config").textContent = "";
        $("agent-result-config").hidden = true;
        // Every client's settings start the bundled helper, which checks it is talking to this app before it sends the credential.
        // The bare web address (advanced: it sends the credential to whatever holds the port) is folded away, with its warning.
        let advanced = null;
        for (const s of res.setup) {
          const pre = el("pre", { tabindex: "0", text: s.text });
          pre.setAttribute("aria-label", s.title + " settings");
          const copy = el("button", { type: "button", text: "Copy" });
          copy.setAttribute("aria-label", "Copy the " + s.title + " settings");
          copy.onclick = async () => {
            try { await navigator.clipboard.writeText(s.text); agentsSetStatus("Copied the " + s.title + " settings."); }
            catch (e) { agentsSetStatus("Select the " + s.title + " settings and copy them."); }
          };
          const block = el("div", { class: "agent-setup" }, el("h4", { text: s.title }), el("p", { class: "note", text: s.where }), pre, copy);
          if (s.advanced) {
            if (!advanced) advanced = el("details", { class: "agent-advanced" }, el("summary", { text: "Advanced: a web address instead of the helper" }));
            advanced.append(block);
          } else {
            $("agent-result-setups").append(block);
          }
        }
        for (const n of (Array.isArray(res.setup_notes) ? res.setup_notes : [])) $("agent-result-setups").append(el("p", { class: "note", text: n }));
        if (advanced) $("agent-result-setups").append(advanced);
      } else {
        $("agent-result-note").textContent = "It may read: " + grantsText(res.agent.grants) + ". It stops working in " + res.expires_in_days + " days. Add this entry to the client's MCP settings (the credential is read from a private file on this device, not shown here).";
        $("agent-result-config").hidden = false;
        $("agent-result-config").textContent = JSON.stringify(res.mcp_server, null, 2);
      }
      $("agent-result").hidden = false;
      $("agent-name").value = "";
      await loadAgents();
      agentsSetStatus("Connected " + name + ".");
    } catch (e) { agentsShowError("Could not connect: " + e); }
    finally { $("agent-connect").disabled = false; }
  };
  const showAgents = () => {
    disarmPurge(false);
    $("view-main").hidden = true;
    $("view-agents").hidden = false;
    $("agents-title").focus();
    loadAgents();
  };
  const hideAgents = () => {
    $("view-agents").hidden = true;
    $("agent-result").hidden = true;
    $("agent-result-config").textContent = "";
    $("agent-result-setups").replaceChildren();          // a credential shown once does not stay in the page
    $("view-main").hidden = false;
    $("open-agents").focus();
  };
  $("open-agents").onclick = showAgents;
  $("agents-back").onclick = hideAgents;

  // ── About / Legal ──────────────────────────────────────────────────────────────────────
  // Data comes from two launcher commands that read fixed files of the app's own Licenses folder
  // (about_info: the build record redevops.about/1; about_text: one of six fixed text files). Nothing
  // here uses the network or the control plane, so it works with the service stopped.
  const ABOUT_SCHEMA = "redevops.about/1";
  const MAX_VIEW_BYTES = 256 * 1024;
  const MAX_ROWS = 1000;
  const SLOT_ORDER = [
    "LEGAL.COPYRIGHT_LINE", "LEGAL.LICENCE_STATEMENT", "LEGAL.NO_WARRANTY", "LEGAL.CONVEYANCE",
    "LEGAL.SECTION13_NOTICE", "LEGAL.SOURCE_OFFER", "DATA.SOURCE_LOCATION", "DATA.SOURCE_COMMIT",
  ];

  const str = (v) => (typeof v === "string" ? v : typeof v === "number" && Number.isFinite(v) ? String(v) : "");
  const obj = (v) => (v && typeof v === "object" && !Array.isArray(v) ? v : {});
  const arr = (v) => (Array.isArray(v) ? v : []);
  const el = (tag, props, ...kids) => {
    const n = document.createElement(tag);
    for (const [k, v] of Object.entries(props || {})) {
      if (k === "text") n.textContent = v;
      else if (k === "class") n.className = v;
      else n.setAttribute(k, v);
    }
    for (const kid of kids) if (kid) n.append(kid);
    return n;
  };

  let record = null;       // the parsed build record, once loaded
  let recordRead = null;   // the about_info answer (a promise): read once for the release line and About / Legal; "Try again" reads anew
  const readRecord = (again) => {
    if (again || !recordRead) recordRead = invoke("about_info");
    return recordRead;
  };

  // The build's release state (redevops.about/1 build.release_state), fixed when the build was made by its one build input
  // REDEVOPS_RELEASE_STATE (packaging/release_state.py): a private candidate (internal testing; also what a record without the field
  // is), a release candidate (public pre-release testing) or a release (qualified production distribution). The first screen's
  // release line, the About note and the About "Build" value say it. A release candidate or a release is shown only when the record
  // also says that the distribution gate was enforced (mode "distribution"); any other value, and a record that cannot be read, leave
  // "Private candidate", the page's own words and the least a build can claim. The Store build shows none of this (applyStoreText).
  const RELEASE_STATE_LABELS = { "private-candidate": "Private candidate", "release-candidate": "Release candidate", "release": "Release" };
  const releaseLabel = (rec) => {
    const b = obj(obj(rec).build), st = str(b.release_state) || "private-candidate";
    if (!Object.prototype.hasOwnProperty.call(RELEASE_STATE_LABELS, st) || (st !== "private-candidate" && b.mode !== "distribution")) {
      return RELEASE_STATE_LABELS["private-candidate"];
    }
    return RELEASE_STATE_LABELS[st];
  };
  // A release candidate or a release is a public build: like the Store build (B4-02), its About shows each approved legal text under a plain
  // heading and says what the view holds, without the slot machinery (slot ids, review tags, the private candidate's checking note). A
  // text that is not approved keeps its tag in every build, so a missing approval stays visible (a distribution record has none).
  const PRIVATE_NOTE = "This view shows the build's licence information and the state of each legal slot. Nothing in it is a legal statement or clearance.";
  const PUBLIC_NOTE = "Licence, warranty and source-code information for this version.";
  let publicBuild = false; // a release candidate or a release, from the record (never in the Store build, which has its own words)
  const showReleaseState = (rec) => {
    if (isMas || obj(rec).schema !== ABOUT_SCHEMA) return;
    const label = releaseLabel(rec), line = $("release-line");
    publicBuild = label !== RELEASE_STATE_LABELS["private-candidate"];
    if (line) line.textContent = label + ", release line " + (str(obj(obj(rec).product).release_line) || "r0-prime") + ".";
    $("about-private-note").textContent = label + ". " + (publicBuild ? PUBLIC_NOTE : PRIVATE_NOTE);
  };
  flavourKnown.then(async () => {
    if (isMas) return; // the Store build has its own words and reads its record only when About / Legal is opened, as before
    try { showReleaseState(JSON.parse(await readRecord(false))); }
    catch (e) { recordRead = null; /* the page keeps its own words ("Private candidate"); About / Legal reads the record anew */ }
  });
  let noticesBytes = null; // THIRD_PARTY_NOTICES.txt as UTF-8 bytes, once loaded
  let viewerOpener = null; // the button that opened the viewer (focus returns there)

  const setStatus = (t) => { $("about-status").textContent = t; };
  const showError = (message) => {
    const box = $("about-error");
    box.replaceChildren(el("p", { text: message }));
    const retry = el("button", { type: "button", text: "Try again" });
    retry.onclick = () => loadAbout(true);
    box.append(retry);
    box.hidden = false;
    setStatus("");
    $("about-body").replaceChildren();
  };

  // The record carries the final display text of each slot (redevops.about/1: legal.slots.<id>.text) and a fixed
  // state tag. Both are shown verbatim as text. States: pending (placeholder text), approved-verified,
  // unverified-draft (the label "Unverified draft, not an approved text." is already INSIDE text),
  // not-applicable (hidden). Only approved-verified gets an "approved" look. An unknown state or a slot without
  // text fails safe to a neutral marker and is never shown as legal text.
  const SLOT_STATES = ["pending", "approved-verified", "unverified-draft"];
  const slotState = (slot) => (SLOT_STATES.includes(obj(slot).state) ? obj(slot).state : "unknown");
  const slotTag = (slot) => {
    const s = obj(slot);
    return typeof s.tag === "string" && s.tag && slotState(slot) !== "unknown" ? s.tag : "State not recognised";
  };
  const slotText = (key, slot) => {
    const s = obj(slot), st = slotState(slot);
    if (st === "unknown") return "[LEGAL TEXT NOT AVAILABLE IN THIS VIEW]";
    if (typeof s.text === "string" && s.text) return s.text;
    if (st === "pending") {
      const ids = arr(s.decisions).filter((d) => typeof d === "string" && /^[A-Za-z0-9.-]{1,24}$/.test(d));
      return "[LEGAL TEXT PENDING DECISION" + (ids.length ? " " + ids.join(", ") : "") + "]";
    }
    return "[LEGAL TEXT NOT AVAILABLE IN THIS VIEW]";
  };
  // The Mac App Store build names each approved text under a plain heading, as the web About page does (agentic_os/about_assets/app.js):
  // the slot id and its state tag are release-checking aids of the default build, not words for a person reading the Store app's About
  // (Store build 4 UI audit B4-02). A text that is NOT approved keeps its tag there too, so a missing approval stays visible.
  const SLOT_LABELS = {
    "LEGAL.COPYRIGHT_LINE": "Copyright", "LEGAL.LICENCE_STATEMENT": "Licence", "LEGAL.NO_WARRANTY": "Warranty",
    "LEGAL.CONVEYANCE": "Conveyance", "LEGAL.SECTION13_NOTICE": "Network use", "LEGAL.SOURCE_OFFER": "Source code offer",
    "DATA.SOURCE_LOCATION": "Source location", "DATA.SOURCE_COMMIT": "Source commit",
  };
  // The state is a visible text tag (not colour alone) and part of the group's accessible name.
  const slotBlock = (key, slot) => {
    const st = slotState(slot), tag = slotTag(slot);
    if ((isMas || publicBuild) && st === "approved-verified" && SLOT_LABELS[key]) {
      return el("div", { class: "legal-text", role: "group", "aria-label": SLOT_LABELS[key], "data-slot": key },
        el("h3", { class: "legal-head", text: SLOT_LABELS[key] }),
        el("span", { class: "slot-text", text: slotText(key, slot) }));
    }
    return el("div", { class: "slot " + st, role: "group", "aria-label": key + ": " + tag },
      el("span", { class: "slot-id", text: key }),
      el("span", { class: "slot-tag", text: tag }),
      el("span", { class: "slot-text", text: slotText(key, slot) }));
  };

  const factRows = (rec) => {
    const p = obj(rec.product), b = obj(rec.build), src = obj(b.source), st = storeIdentity;
    // The Mac App Store build shares the default build's record: it shows its Store name, its own bundle identifier, version and
    // build number (storeIdentity), and no release line, candidate build mode or launcher version of the default build.
    const rows = [
      ["Product", isMas ? STORE_NAME : str(p.name)],
      ["Version", isMas ? str(st.version) : str(p.version)],
      ["Release line", isMas ? "" : str(p.release_line)],
      ["Build", isMas ? str(st.build) : releaseLabel(rec)],
      ["Platform", str(b.platform)],
      ["Bundle identifier", isMas ? str(st.bundle_identifier) : str(p.bundle_identifier)],
      ["Launcher version", isMas ? "" : str(obj(p.launcher).version)],
      ["Source commit", str(src.commit)],
      ["Commit time (UTC)", str(src.commit_time_utc)],
    ];
    const dl = el("dl", { class: "facts" });
    for (const [k, v] of rows) {
      if (!v) continue;
      dl.append(el("dt", { text: k }), el("dd", { text: v, class: k === "Source commit" || k === "Bundle identifier" ? "mono" : "" }));
    }
    return dl;
  };

  const legalBlock = (rec) => {
    const slots = obj(obj(rec.legal).slots);
    const keys = Object.keys(slots).filter((k) => /^[A-Z0-9_.]{1,64}$/.test(k) && !k.startsWith("DATA.") && obj(slots[k]).state !== "not-applicable");
    keys.sort((a, b) => {
      const ia = SLOT_ORDER.indexOf(a), ib = SLOT_ORDER.indexOf(b);
      return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib) || a.localeCompare(b);
    });
    const wrap = el("div", { role: "group", "aria-label": "Copyright, warranty and licence" });
    for (const k of keys) {
      if (k === "LEGAL.SOURCE_OFFER") continue; // shown under "Source code access"
      wrap.append(slotBlock(k, slots[k]));
    }
    if (!wrap.children.length) wrap.append(el("p", { class: "note", text: "No legal text slots are listed in this build record." }));
    return wrap;
  };

  const sourceBlock = (rec) => {
    const sa = obj(rec.source_access);
    const slots = obj(obj(rec.legal).slots);
    const wrap = el("div");
    if (sa.state === "not-published") {
      wrap.append(el("p", { text: isMas ? "Source access for this build is not published yet." : "Source access for this build is not published yet (private candidate)." }));
    } else if (sa.state === "offer-recorded") {
      wrap.append(el("p", { text: "A source access text is recorded for this build:" }));
    } else {
      wrap.append(el("p", { text: "Source access information is not available in this view." }));
    }
    for (const k of ["LEGAL.SOURCE_OFFER", "DATA.SOURCE_LOCATION", "DATA.SOURCE_COMMIT"]) {
      if (slots[k] === undefined || obj(slots[k]).state === "not-applicable") continue;
      wrap.append(slotBlock(k, slots[k]));
    }
    return wrap;
  };

  // ── viewer ──
  const closeViewer = () => {
    $("viewer").hidden = true;
    $("viewer-text").textContent = "";
    const back = viewerOpener;
    viewerOpener = null;
    if (back && back.isConnected) back.focus();
  };
  const openViewer = (opener, title, note, text) => {
    const enc = new TextEncoder();
    let shown = text, extra = "";
    const bytes = enc.encode(text);
    if (bytes.length > MAX_VIEW_BYTES) {
      shown = new TextDecoder().decode(bytes.subarray(0, MAX_VIEW_BYTES));
      extra = " Showing the first " + MAX_VIEW_BYTES + " of " + bytes.length + " bytes; the complete file is in the Licenses folder of the application.";
    }
    viewerOpener = opener;
    $("viewer-title").textContent = title;
    $("viewer-note").textContent = note + extra;
    $("viewer-text").textContent = shown;
    $("viewer").hidden = false;
    $("viewer").focus();
  };
  const viewFile = (opener, file, title, note) => async () => {
    setStatus("Loading " + title + "…");
    try {
      const text = await invoke("about_text", { slug: file });
      setStatus("");
      openViewer(opener(), title, note, text);
    } catch (e) {
      setStatus("Could not show the text: " + e);
    }
  };

  const viewButton = (label, onclick) => {
    const b = el("button", { type: "button", text: "View", "aria-label": label });
    b.onclick = onclick(b);
    return b;
  };

  const fileRows = (rec) => {
    const ul = el("ul", { class: "rows", "aria-label": "Licence files" });
    const files = arr(rec.licence_files).slice(0, 50);
    for (const f of files) {
      const o = obj(f), name = str(o.file);
      if (!name) continue;
      const li = el("li", null,
        el("span", { class: "name mono", text: name }),
        el("span", { text: str(o.label) }),
        el("span", { class: "note", text: str(o.bytes) ? str(o.bytes) + " bytes" : "" }));
      li.append(viewButton("View " + name, (b) => async () => {
        const t = "File " + name;
        await viewFile(() => b, name, t, str(o.sha256) ? "sha256 " + str(o.sha256) : "")();
      }));
      ul.append(li);
    }
    return ul;
  };

  const loadNotices = async () => {
    if (noticesBytes) return noticesBytes;
    const file = str(obj(record.notices).file);
    const text = await invoke("about_text", { slug: file });
    noticesBytes = new TextEncoder().encode(text);
    return noticesBytes;
  };

  // A notice is a byte range of the notices file as shipped (offset and length come from the record).
  const viewNotice = (aria, title, n, off, len) => viewButton(aria, (b) => async () => {
    setStatus("Loading " + title + "…");
    try {
      const bytes = await loadNotices();
      if (off + len > bytes.length) throw new Error("ABOUT_OFFSET_MISMATCH: the notice position does not fit the notices file of this build.");
      setStatus("");
      openViewer(b, title, "Part of " + str(n.file) + ", as shipped.", new TextDecoder().decode(bytes.subarray(off, off + len)));
    } catch (e) { setStatus("Could not show the text: " + e); }
  });

  const componentRows = (rec, filter) => {
    const n = obj(rec.notices);
    const comps = arr(n.components);
    const f = filter.trim().toLowerCase();
    const ul = el("ul", { class: "rows", "aria-label": "Third-party components" });
    let shown = 0, matched = 0;
    for (const c of comps) {
      const o = obj(c), name = str(o.name), ver = str(o.version);
      const label = (name + " " + ver).trim();
      if (!label) continue;
      if (f && !(label + " " + str(o.declared)).toLowerCase().includes(f)) continue;
      matched++;
      if (shown >= MAX_ROWS) continue;
      shown++;
      const li = el("li", null,
        el("span", { class: "name", text: label }),
        el("span", { class: "note", text: str(o.declared) ? "declared: " + str(o.declared) : "" }));
      if (o.status === "text-not-found") li.append(el("span", { class: "badge", text: "Licence text not found in this build" }));
      const off = o.offset, len = o.length;
      if (Number.isInteger(off) && Number.isInteger(len) && off >= 0 && len > 0 && o.status !== "text-not-found") {
        li.append(viewNotice("View notice for " + label, "Notice for " + label, n, off, len));
      }
      ul.append(li);
    }
    // statically linked libraries that are not package components (same file, same slicing)
    for (const r of arr(n.reference_notices)) {
      const o = obj(r), title = str(o.title);
      if (!title) continue;
      if (f && !(title + " " + str(o.declared)).toLowerCase().includes(f)) continue;
      matched++;
      if (shown >= MAX_ROWS) continue;
      shown++;
      const li = el("li", null,
        el("span", { class: "name", text: title }),
        el("span", { class: "note", text: str(o.declared) ? "declared: " + str(o.declared) : "" }));
      if (o.status === "text-not-found") li.append(el("span", { class: "badge", text: "Licence text not found in this build" }));
      if (Number.isInteger(o.offset) && Number.isInteger(o.length) && o.offset >= 0 && o.length > 0 && o.status !== "text-not-found") {
        li.append(viewNotice("View notice for " + title, "Notice for " + title, n, o.offset, o.length));
      }
      ul.append(li);
    }
    return { ul, matched, shown, total: comps.length + arr(n.reference_notices).length };
  };

  const noticesBlock = (rec) => {
    const n = obj(rec.notices);
    const wrap = el("div");
    const total = arr(n.components).length;
    wrap.append(el("p", { class: "note", text: total + " components listed. Licences are shown as declared in each package; they are not verified." }));
    if (str(n.file)) {
      const ul = el("ul", { class: "rows", "aria-label": "Notices file" });
      const li = el("li", null, el("span", { class: "name mono", text: str(n.file) }), el("span", { class: "note", text: str(n.bytes) ? str(n.bytes) + " bytes" : "" }));
      li.append(viewButton("View " + str(n.file), (b) => viewFile(() => b, str(n.file), "File " + str(n.file), str(n.sha256) ? "sha256 " + str(n.sha256) : "")));
      ul.append(li);
      wrap.append(ul);
    }
    const label = el("label", { class: "filter", for: "comp-filter", text: "Filter components" });
    const input = el("input", { id: "comp-filter", type: "search", maxlength: "100", autocomplete: "off" });
    const holder = el("div");
    const count = el("div", { role: "status", "aria-live": "polite", class: "note" });
    let timer = null;
    const draw = () => {
      const r = componentRows(rec, input.value);
      holder.replaceChildren(r.ul);
      count.textContent = r.matched + " of " + r.total + " entries" + (r.matched > r.shown ? " (first " + r.shown + " shown)" : "");
    };
    input.oninput = () => { clearTimeout(timer); timer = setTimeout(draw, 150); };
    wrap.append(label, input, count, holder);
    draw();
    return wrap;
  };

  const section = (id, title, ...kids) => el("section", { "aria-labelledby": id }, el("h3", { id, text: title }), ...kids);

  const renderAbout = (rec) => {
    showReleaseState(rec);
    $("about-error").hidden = true;
    $("about-body").replaceChildren(
      section("h-product", "Product and version", factRows(rec)),
      section("h-legal", "Copyright, warranty and licence", legalBlock(rec)),
      section("h-source", "Source code access", sourceBlock(rec)),
      section("h-texts", "Licence texts and third-party notices", fileRows(rec), noticesBlock(rec)),
    );
    setStatus("");
  };

  const loadAbout = async (force) => {
    if (record && !force) return;
    record = null; noticesBytes = null;
    $("about-error").hidden = true;
    $("about-body").replaceChildren();
    setStatus("Loading build information…");
    await flavourKnown;
    let raw;
    try { raw = await readRecord(force); }
    catch (e) { showError(String(e)); return; }
    let rec;
    try { rec = JSON.parse(raw); } catch (e) { showError("ABOUT_RECORD_INVALID: the build record is not valid JSON."); return; }
    if (obj(rec).schema !== ABOUT_SCHEMA) { showError("ABOUT_RECORD_INVALID: the build record has an unsupported schema."); return; }
    record = rec;
    renderAbout(rec);
  };

  const showAbout = () => {
    disarmPurge(false);
    $("view-main").hidden = true;
    $("view-about").hidden = false;
    $("about-title").focus();
    loadAbout(false);
  };
  const hideAbout = () => {
    $("viewer").hidden = true;
    $("view-about").hidden = true;
    $("view-main").hidden = false;
    $("open-about").focus();
  };
  $("open-about").onclick = showAbout;
  $("about-back").onclick = hideAbout;
  $("viewer-close").onclick = closeViewer;
  document.addEventListener("keydown", (ev) => {
    if (ev.key !== "Escape") return;
    if (!$("viewer").hidden) closeViewer();
    else if (!$("view-about").hidden) hideAbout();
    else if (!$("view-apps").hidden) hideApps();
    else if (!$("view-folders").hidden) hideFolders();
    else if (!$("view-model").hidden) hideModel();
    else if (!$("view-agents").hidden) hideAgents();
  });
})();
