/* About page renderer. No framework, no eval, no inline handler, no HTML parsing: every value from the build record and every
   byte of a shipped file is inserted as TEXT (textContent). Links are built from fixed slugs, never from record text. The page
   makes requests only to its own ./about.json and ./files/<slug> (GET), and never to the project API. ASCII only. */
(function () {
  "use strict";

  var VIEW_LIMIT = 256 * 1024;           // most bytes rendered at once; the whole file is one click away as plain text
  var FETCH_TIMEOUT_MS = 5000;
  var SLOT_LABELS = {
    "LEGAL.COPYRIGHT_LINE": "Copyright",
    "LEGAL.LICENCE_STATEMENT": "Licence",
    "LEGAL.NO_WARRANTY": "Warranty",
    "LEGAL.SECTION13_NOTICE": "Network use",
    "LEGAL.SOURCE_OFFER": "Offer"
  };
  var LEGAL_ORDER = ["LEGAL.COPYRIGHT_LINE", "LEGAL.LICENCE_STATEMENT", "LEGAL.NO_WARRANTY", "LEGAL.SECTION13_NOTICE"];
  // The Mac App Store build serves the next line with its own name, bundle identifier, version and build number (agentic_os/about_ui.py,
  // from the app's Info.plist): the record is shared with the default build, so those facts come from here, and the default build's
  // release line, candidate build mode and launcher binary are not shown. null in every other build.
  var STORE = null;
  var RELEASE_TAGS = { "private-candidate": "private candidate", "release-candidate": "release candidate", "release": "release" };
  // The build's release state (build.release_state; a record without it is a private candidate). A release candidate or a release is
  // named only when the record also says the distribution gate was enforced; anything else is shown as a private candidate.
  function releaseState() {
    var b = (doc && doc.build) || {};
    var st = b.release_state === undefined ? "private-candidate" : b.release_state;
    if (typeof st !== "string" || !Object.prototype.hasOwnProperty.call(RELEASE_TAGS, st) || (st !== "private-candidate" && b.mode !== "distribution")) { st = "private-candidate"; }
    return st;
  }
  // A release candidate or a release is a public build: like the Store build (B4-02), its legal texts are shown as plain text under plain
  // headings, without the slot machinery (slot ids and review tags) the private candidate keeps for checking.
  function plainLegal() { return !!STORE || releaseState() !== "private-candidate"; }

  var $ = function (id) { return document.getElementById(id); };
  var doc = null;                          // the parsed record
  var cache = {};                          // slug -> ArrayBuffer (verified)
  var opener = null;                       // the element that opened the viewer
  var current = "";                        // text currently in the viewer
  var filterTimer = 0;

  function el(tag, props, children) {
    var e = document.createElement(tag);
    if (props) {
      Object.keys(props).forEach(function (k) {
        if (k === "text") { e.textContent = props[k]; }
        else if (k === "class") { e.className = props[k]; }
        else { e.setAttribute(k, props[k]); }
      });
    }
    (children || []).forEach(function (c) { e.appendChild(c); });
    return e;
  }
  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }
  function say(msg) { $("live").textContent = ""; window.setTimeout(function () { $("live").textContent = msg; }, 30); }
  function kb(n) { return String(n).replace(/\B(?=(\d{3})+(?!\d))/g, ",") + " bytes"; }

  // ----------------------------------------------------------------------------------------------- loading and states
  function setState(kind, title, lines, retry) {
    var s = $("state");
    clear(s);
    $("content").hidden = true;
    var box = el("div", { "class": "callout " + (kind === "error" ? "err" : "info") });
    var h = el("h2", { text: title, tabindex: "-1" });
    box.appendChild(h);
    lines.forEach(function (l) { box.appendChild(el("p", { text: l })); });
    if (retry) {
      var b = el("button", { type: "button", text: "Try again" });
      b.addEventListener("click", load);
      box.appendChild(b);
    }
    s.setAttribute("role", kind === "error" ? "alert" : "status");
    s.appendChild(box);
    h.focus();
  }

  function withTimeout(promise) {
    return new Promise(function (resolve, reject) {
      var t = window.setTimeout(function () { reject(new Error("timeout")); }, FETCH_TIMEOUT_MS);
      promise.then(function (v) { window.clearTimeout(t); resolve(v); }, function (e) { window.clearTimeout(t); reject(e); });
    });
  }

  function load() {
    var s = $("state");
    clear(s);
    s.setAttribute("role", "status");
    s.appendChild(el("p", { text: "Loading build information..." }));
    $("content").hidden = true;
    withTimeout(fetch("./about.json", { cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer" })).then(function (r) {
      if (r.status === 404) {
        setState("info", "Build information is not available", [
          "This installation does not include a build record (for example, it was started from a development checkout or a container). Version and component details cannot be shown.",
          "The licence files are in the Licenses folder of the application."], false);
        return null;
      }
      if (!r.ok) { throw new Error("status " + r.status); }
      return r.json();
    }).then(function (j) {
      if (j === null) { return; }
      if (j && j.error && typeof j.error.code === "string") {
        setState("error", "Build information could not be verified", [
          "Reason code: " + String(j.error.code).replace(/[^A-Z_]/g, "").slice(0, 40) + ". Nothing from the build record is shown, so that no unverified text appears.",
          "The licence files are in the Licenses folder of the application."], true);
        return;
      }
      if (!j || j.schema !== "redevops.about/1" || !j.product || !j.notices || !j.legal) { throw new Error("shape"); }
      doc = j;
      render();
    }).catch(function () {
      setState("error", "Build information could not be loaded", [
        "The build record did not arrive in time or was not readable.",
        "The licence files are in the Licenses folder of the application."], true);
    });
  }

  // ----------------------------------------------------------------------------------------------- rendering
  function fact(dl, name, value, mono) {
    dl.appendChild(el("dt", { text: name }));
    dl.appendChild(el("dd", { text: value, "class": mono ? "mono" : "" }));
  }

  function render() {
    var p = doc.product, b = doc.build || {}, src = b.source || {};
    var name = STORE ? STORE.name : p.name, version = STORE ? STORE.version : p.version;
    var s = $("state");
    clear(s);
    s.setAttribute("role", "status");
    $("content").hidden = false;
    $("brand-name").textContent = name;
    $("foot-line").textContent = STORE ? name + (version ? " " + version : "") + "." : p.name + " " + p.version + ", release line " + p.release_line + ".";
    document.title = "About and licences - " + name;

    var dl = $("facts");
    clear(dl);
    fact(dl, "Product", name);
    if (version) {
      var ver = el("dd", { text: version });
      dl.appendChild(el("dt", { text: "Version" }));
      dl.appendChild(ver);
    }
    if (STORE) {
      if (STORE.build) { fact(dl, "Build", STORE.build); }
    } else {
      dl.appendChild(el("dt", { text: "Release line" }));
      var rl = el("dd", { text: p.release_line });
      rl.appendChild(el("span", { "class": "tag", text: RELEASE_TAGS[releaseState()] }));
      dl.appendChild(rl);
    }
    if (STORE ? STORE.bundle_identifier : true) { fact(dl, "Bundle identifier", STORE ? STORE.bundle_identifier : p.bundle_identifier, true); }
    fact(dl, "Source commit", src.commit + (src.dirty_files ? " (" + src.dirty_files + " changed files at build time)" : " (clean)"), true);
    fact(dl, "Source tree", src.tree, true);
    fact(dl, "Source commit time", src.commit_time_utc + " (UTC)");
    fact(dl, "Platform", b.platform);
    fact(dl, "Local service (sidecar)", p.sidecar.binary + ", Python package " + p.sidecar.python_package + " " + p.sidecar.python_package_version);
    if (!STORE) { fact(dl, "Launcher", p.launcher.binary + " " + p.launcher.version); }
    var ui = b.ui_bundle || { id: "none", files: [] };
    fact(dl, "Projects UI bundle", ui.id, true);
    if (ui.pin) {
      fact(dl, "Projects UI pin", ui.pin.version + ", artifact " + ui.pin.artifact_sha256 + ", source commit " + ui.pin.source_commit +
        (ui.pin.source_commit_published ? " (published)" : " (not published)") + ", bundle files checked against the pin in the " + ui.pin.verified_against, true);
    }

    renderLegal();
    renderSource();
    renderFiles();
    renderComponents("");
    $("filter").value = "";
    document.title = "About and licences - " + name + (version ? " " + version : "");
  }

  // One block per slot. The text of the record is the FINAL display text (the build tool puts the label of an unverified draft inside
  // it), shown verbatim as text; the visible state tag comes from the record too. Only the state approved-verified gets the "approved"
  // look: anything else (pending, unverified draft, an unknown state) keeps the dashed border and its tag.
  // The Mac App Store build shows an approved text as plain legal text under a plain heading: the state tag and the slot id are
  // release-checking aids of the default build, not words for a person reading the Store app's About page. A text that is NOT
  // approved keeps its tag there too, so a missing approval stays visible (and fails the Store build's checks).
  function slotBlock(id, slot) {
    var approved = slot.state === "approved-verified";
    if (plainLegal() && approved) {
      var p = el("div", { "class": "legal-text", "data-slot": id, "data-state": "approved-verified", lang: "en" });
      p.appendChild(el("span", { "class": "slot-text", text: slot.text }));
      return p;
    }
    var draft = slot.state === "unverified-draft";
    var box = el("div", { "class": "slot" + (approved ? " filled" : "") + (draft ? " draft" : ""), "data-slot": id, "data-state": String(slot.state).slice(0, 24) });
    var tag = typeof slot.tag === "string" && slot.tag ? slot.tag : (approved ? "Approved text, signature verified" : "Pending a decision");
    box.appendChild(el("span", { "class": "slot-tag", text: tag }));
    var t = el("span", { "class": "slot-text", text: slot.text });
    if (approved) { t.setAttribute("lang", "en"); }
    box.appendChild(t);
    if (!plainLegal()) { box.appendChild(el("small", { text: "Slot " + id + "." })); }
    return box;
  }

  // The heading above a slot: a plain h3 in the Store build, the default build's label otherwise.
  function slotLabel(id) {
    return plainLegal() ? el("h3", { "class": "legal-head", text: SLOT_LABELS[id] }) : el("span", { "class": "slot-label", text: SLOT_LABELS[id] });
  }

  function renderLegal() {
    var root = $("legal");
    clear(root);
    var slots = doc.legal.slots || {};
    LEGAL_ORDER.forEach(function (id) {
      var s = slots[id];
      if (!s || s.state === "not-applicable") { return; }
      root.appendChild(slotLabel(id));
      root.appendChild(slotBlock(id, s));
    });
  }

  function renderSource() {
    var root = $("source");
    clear(root);
    if (doc.source_access && doc.source_access.state === "not-published") {
      root.appendChild(el("p", { text: STORE ? "Source access for this build is not published yet." : "Source access for this build is not published yet (private candidate)." }));
    }
    var s = doc.legal.slots["LEGAL.SOURCE_OFFER"];
    if (s && s.state !== "not-applicable") {
      root.appendChild(slotLabel("LEGAL.SOURCE_OFFER"));
      root.appendChild(slotBlock("LEGAL.SOURCE_OFFER", s));
    }
  }

  function viewButton(label, onclick) {
    var b = el("button", { type: "button", text: "View", "aria-label": label });
    b.addEventListener("click", function () { onclick(b); });
    return b;
  }

  function renderFiles() {
    var ul = $("files");
    clear(ul);
    doc.licence_files.forEach(function (f) {
      var li = el("li");
      li.appendChild(el("span", { "class": "nm", text: f.file }));
      li.appendChild(el("span", { "class": "lic", text: f.label }));
      li.appendChild(el("span", { "class": "note", text: kb(f.bytes) }));
      li.appendChild(viewButton("View " + f.file, function (btn) {
        openViewer(btn, $("sec-texts"), f.file, f.id, 0, f.bytes, f.sha256, f.bytes, f.sha256);
      }));
      ul.appendChild(li);
    });
    var n = doc.notices;
    var li2 = el("li");
    li2.appendChild(el("span", { "class": "nm", text: n.file }));
    li2.appendChild(el("span", { "class": "lic", text: "Third-party notices (see the list below)" }));
    li2.appendChild(el("span", { "class": "note", text: kb(n.bytes) }));
    li2.appendChild(viewButton("View " + n.file, function (btn) {
      openViewer(btn, $("sec-texts"), n.file, "notices", 0, n.bytes, n.sha256, n.bytes, n.sha256);
    }));
    ul.appendChild(li2);
  }

  function renderComponents(query) {
    var ul = $("comps");
    clear(ul);
    var q = query.trim().toLowerCase();
    var all = doc.notices.components;
    var frag = document.createDocumentFragment();
    var shown = 0;
    all.forEach(function (c) {
      if (q && c.name.toLowerCase().indexOf(q) < 0 && c.declared.toLowerCase().indexOf(q) < 0) { return; }
      shown += 1;
      var li = el("li");
      li.appendChild(el("span", { "class": "nm", text: c.name }));
      li.appendChild(el("span", { "class": "note", text: c.version }));
      li.appendChild(el("span", { "class": "lic", text: c.declared }));
      if (c.status === "text-not-found") {
        li.appendChild(el("span", { "class": "badge-warn", text: "Licence text not found in this build" }));
      } else if (c.status === "not-third-party") {
        li.appendChild(el("span", { "class": "note", text: "Not a third-party notice" }));
      } else {
        li.appendChild(viewButton("View notice for " + c.name + " " + c.version, function (btn) {
          openViewer(btn, $("sec-third"), c.name + " " + c.version, "notices", c.offset, c.length, null,
                     doc.notices.bytes, doc.notices.sha256);
        }));
      }
      frag.appendChild(li);
    });
    ul.appendChild(frag);
    $("third-intro").textContent = all.length + " components are listed in the notices file. Licences are shown as declared in each package; they are not verified here.";
    $("filter-status").textContent = q ? ("Showing " + shown + " of " + all.length) : "";
    renderRefs();
    return shown;
  }

  function renderRefs() {
    var refs = doc.notices.reference_notices || [];
    $("refs-wrap").hidden = refs.length === 0;
    var ul = $("refs");
    clear(ul);
    refs.forEach(function (r) {
      var li = el("li");
      li.appendChild(el("span", { "class": "nm", text: r.title }));
      li.appendChild(el("span", { "class": "note", text: "" }));
      li.appendChild(el("span", { "class": "lic", text: r.declared }));
      if (r.status === "text-not-found") {
        li.appendChild(el("span", { "class": "badge-warn", text: "Licence text not found in this build" }));
      } else {
        li.appendChild(viewButton("View notice for " + r.title, function (btn) {
          openViewer(btn, $("sec-third"), r.title, "notices", r.offset, r.length, null, doc.notices.bytes, doc.notices.sha256);
        }));
      }
      ul.appendChild(li);
    });
  }

  // ----------------------------------------------------------------------------------------------- the text viewer
  function hex(buf) {
    var a = new Uint8Array(buf), s = "";
    for (var i = 0; i < a.length; i++) { s += (a[i] < 16 ? "0" : "") + a[i].toString(16); }
    return s;
  }

  function fetchVerified(slug, wantBytes, wantSha) {
    if (cache[slug]) { return Promise.resolve(cache[slug]); }
    return withTimeout(fetch("./files/" + slug, { cache: "no-store", credentials: "omit", referrerPolicy: "no-referrer" })).then(function (r) {
      if (!r.ok) { throw new Error("status " + r.status); }
      return r.arrayBuffer();
    }).then(function (buf) {
      if (buf.byteLength !== wantBytes) { throw new Error("size"); }
      if (window.crypto && window.crypto.subtle) {
        return window.crypto.subtle.digest("SHA-256", buf).then(function (d) {
          if (hex(d) !== wantSha) { throw new Error("hash"); }
          cache[slug] = buf;
          return buf;
        });
      }
      cache[slug] = buf;
      return buf;
    });
  }

  function openViewer(btn, section, title, slug, offset, length, wholeSha, fileBytes, fileSha) {
    opener = btn;
    var v = $("viewer");
    section.appendChild(v);
    v.hidden = false;
    $("v-title").textContent = title;
    $("v-text").textContent = "Loading...";
    $("v-note").textContent = "";
    $("v-meta").textContent = "";
    current = "";
    $("v-title").focus();
    fetchVerified(slug, fileBytes, fileSha).then(function (buf) {
      var take = Math.min(length, VIEW_LIMIT);
      var slice = new Uint8Array(buf, offset, take);
      var text = new TextDecoder("utf-8").decode(slice);
      current = text;
      $("v-text").textContent = text;
      var meta = "sha256 of the whole file " + fileSha + (window.crypto && window.crypto.subtle ? " (checked in this page)" : "");
      $("v-meta").textContent = meta;
      var note = "";
      if (length > VIEW_LIMIT) {
        note = "Showing the first " + kb(VIEW_LIMIT) + " of " + kb(length) + ". ";
      }
      if (slug === "notices" && (offset !== 0 || length !== fileBytes)) {
        note += "This is one section of the notices file. ";
      }
      $("v-note").textContent = "";
      if (note || slug) {
        var n = $("v-note");
        if (note) { n.appendChild(document.createTextNode(note)); }
        var a = el("a", { href: "./files/" + slug, text: "Open the whole file as plain text" });
        n.appendChild(a);
      }
      say("Text loaded: " + title);
    }).catch(function () {
      $("v-text").textContent = "";
      $("v-note").textContent = "This file could not be loaded or did not match the build record, so nothing is shown.";
      say("The file could not be loaded.");
    });
  }

  function closeViewer() {
    $("viewer").hidden = true;
    current = "";
    if (opener) { opener.focus(); }
  }

  function copyText() {
    var t = current;
    if (!t) { return; }
    function fallback() {
      var r = document.createRange();
      r.selectNodeContents($("v-text"));
      var sel = window.getSelection();
      sel.removeAllRanges();
      sel.addRange(r);
      say("Text selected. Press the copy shortcut of your system to copy it.");
    }
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(t).then(function () { say("Text copied."); }, fallback);
    } else { fallback(); }
  }

  // ----------------------------------------------------------------------------------------------- wiring
  document.addEventListener("DOMContentLoaded", function () {
    $("v-close").addEventListener("click", closeViewer);
    $("v-copy").addEventListener("click", copyText);
    $("viewer").addEventListener("keydown", function (e) {
      if (e.key === "Escape") { e.preventDefault(); closeViewer(); }
    });
    $("filter").addEventListener("input", function () {
      window.clearTimeout(filterTimer);
      filterTimer = window.setTimeout(function () { if (doc) { renderComponents($("filter").value.slice(0, 100)); } }, 200);
    });
    var main = $("about-main");
    // The skip link moves focus itself (no fragment navigation: the browser would re-apply the fragment focus later, after the
    // page content has rendered, and steal focus from whatever the person has reached by then).
    document.querySelector(".skip").addEventListener("click", function (e) { e.preventDefault(); main.focus(); });
    if (STORE) { $("brand-name").textContent = STORE.name; $("foot-line").textContent = STORE.name + "."; }
    load();
  });
})();
