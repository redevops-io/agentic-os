"""The person's side of the integrated journey: a real browser (Playwright, Chromium) on the UI the installed app serves.

Every step here clicks and types what a person would, finds controls by their accessible names and visible words (never by CSS internals
where a name exists), takes a screenshot after each step, and records which of the known ways of doing it the build offered. When a
control a step needs is not on the screen, the step fails naming the control it looked for and the screen it was on.

The API is called only to READ what the screen claims (through the page's own session, as the existing UI gates do) and, for an agent,
to learn what the app handed the person (the connect answer the screen also shows).
"""
from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional


class UiError(RuntimeError):
    pass


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:80]


#: the business applications' credential fields (app_connections.py) and the suite manifest's names for the same values
FIELD_ALIASES = {"api_key": ("api_key",), "api_secret": ("api_secret",), "api_token": ("api_token", "api_access_token", "token"),
                 "api_user": ("api_user", "username", "user"), "account_id": ("account_id",), "username": ("username", "user"), "password": ("password",)}


class UI:
    def __init__(self, evidence: Path, browser: str = "chromium", headless: bool = True):
        from playwright.sync_api import sync_playwright  # noqa: PLC0415 - optional dependency, only for the UI steps
        self.evidence = evidence
        self.shots = evidence / "screens"
        self.shots.mkdir(parents=True, exist_ok=True)
        self._pw = sync_playwright().start()
        self.browser = getattr(self._pw, browser).launch(headless=headless)
        self.ctx = None
        self.page = None
        self.origin = ""
        self.console_errors: List[str] = []
        self.responses: List[Dict[str, Any]] = []
        self.n = 0

    # ── session ─────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def open(self, launch_url: str, origin: str) -> str:
        if self.ctx is not None:
            self.ctx.close()
        self.ctx = self.browser.new_context(viewport={"width": 1360, "height": 900})
        self.page = self.ctx.new_page()
        self.origin = origin
        self.page.on("console", lambda m: self.console_errors.append(m.text[:200]) if m.type == "error" else None)
        self.page.on("pageerror", lambda e: self.console_errors.append("pageerror: " + str(e)[:200]))
        self.page.goto(launch_url, wait_until="load")
        self.page.wait_for_timeout(2500)
        st = self.api("GET", "/api/desktop")
        if st["status"] != 200:
            raise UiError(f"the launch code did not open a session in the page (GET /api/desktop answered {st['status']})")
        doc = st["json"] if isinstance(st["json"], dict) else {}
        self.features = doc
        return f"session opened in the page; the app offers: {sorted(k for k, v in doc.items() if v is True)}"

    def api(self, method: str, route: str, body: Any = None) -> Dict[str, Any]:
        return self.page.evaluate("""async ([m, r, b]) => { const x = await fetch(r, { method: m, headers: { 'content-type': 'application/json' },
            body: b === null ? undefined : JSON.stringify(b) }); let j = null; try { j = await x.json(); } catch (e) { } return { status: x.status, json: j }; }""",
                                  [method, route, body])

    def shot(self, label: str) -> str:
        self.n += 1
        p = self.shots / f"{self.n:03d}-{_slug(label)}.png"
        try:
            self.page.screenshot(path=str(p), full_page=True)
        except Exception:  # noqa: BLE001 - a screenshot never fails a step
            return ""
        return str(p)

    def go(self, section: str) -> None:
        self.page.goto(f"{self.origin}/#/{section}", wait_until="load")
        self.page.wait_for_timeout(1500)

    def open_tab(self, name: str) -> bool:
        for loc in (self.page.get_by_role("tab", name=name), self.page.get_by_role("button", name=name), self.page.get_by_role("link", name=name),
                    self.page.get_by_text(name, exact=True)):
            if self._visible(loc, 1200):
                loc.first.click()
                self.page.wait_for_timeout(800)
                return True
        return False

    def _visible(self, locator, timeout: int = 2500) -> bool:
        try:
            locator.first.wait_for(state="visible", timeout=timeout)
            return True
        except Exception:  # noqa: BLE001
            return False

    def _button(self, names: List[str], scope=None):
        root = scope or self.page
        for n in names:
            loc = root.get_by_role("button", name=re.compile(n, re.I))
            if self._visible(loc, 1500):
                return loc.first, n
        return None, None

    def wait_text(self, pattern: str, timeout_s: float = 30, scope=None) -> Optional[str]:
        rx = re.compile(pattern, re.I)
        root = scope or self.page
        deadline = time.time() + timeout_s
        while time.time() < deadline:
            txt = root.inner_text("body") if scope is None else root.inner_text()
            m = rx.search(txt)
            if m:
                return m.group(0)
            self.page.wait_for_timeout(500)
        return None

    # ── model ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def connect_model(self, url: str, model: str) -> Dict[str, Any]:
        """Connect a generic OpenAI-compatible endpoint through the screens. Tries the unified Model view first (base URL + model + key,
        "Connect"/"Connect & verify"), then the authorization form of Settings > Models. Returns what was done and seen."""
        out: Dict[str, Any] = {"tried": []}
        # 1. a unified model connection (Settings > Models or a Model view) with a base URL and a model field and a connect button
        for section, tab in (("settings", "Models"), ("context", "Where your words may go")):
            self.go(section)
            if tab:
                self.open_tab(tab)
            base = self.page.get_by_label(re.compile(r"^(base url|endpoint|server address|address)", re.I))
            connect, cname = self._button([r"^connect( & verify| and verify)?$", r"^connect model$"])
            if self._visible(base) and connect is not None:
                out["tried"].append(f"{section}: unified connect form")
                base.first.fill(url)
                m = self.page.get_by_label(re.compile(r"^model", re.I))
                if self._visible(m):
                    m.first.fill(model)
                connect.click()
                out["way"] = f"{section}: '{cname}'"
                break
            form = self.page.get_by_role("form", name=re.compile("authorize a model address", re.I))
            if self._visible(form):
                out["tried"].append(f"{section}: Authorize a model address")
                form.get_by_label(re.compile(r"^address", re.I)).first.fill(url)
                form.get_by_label(re.compile(r"^model name", re.I)).first.fill(model)
                boxes = form.locator("fieldset input[type=checkbox]")
                for i in range(boxes.count()):
                    if not boxes.nth(i).is_checked():
                        boxes.nth(i).check()
                form.get_by_role("button", name=re.compile(r"^authorize$", re.I)).first.click()
                out["way"] = f"{section}: Authorize a model address (all content kinds)"
                break
            out["tried"].append(f"{section}: no model connection form")
        if "way" not in out:
            raise UiError("no screen offers to connect a model: " + "; ".join(out["tried"]))
        self.page.wait_for_timeout(2500)
        out["shot_connected"] = self.shot("model connected")
        # a test through the screen, when it offers one
        test = self.page.get_by_role("button", name=re.compile(r"^(test|check)( " + re.escape(url) + r")?", re.I))
        if self._visible(test, 4000):
            test.first.click()
            out["test_words"] = self.wait_text(r"(answered|working|connected|reached|ok\b|did not answer|failed|could not)[^\n]{0,120}", 120)
            out["shot_tested"] = self.shot("model tested")
        else:
            out["test_words"] = None
        eg = self.api("GET", "/api/model-egress")
        out["egress_status"] = eg["status"]
        if isinstance(eg["json"], dict):
            eps = eg["json"].get("endpoints") or []
            out["endpoints"] = [{k: e.get(k) for k in ("id", "url", "model", "categories", "serves_questions", "in_use")} for e in eps]
            out["serving"] = eg["json"].get("serving")
        return out

    def ask_sidekick(self, question: str, wait_s: float = 180) -> Dict[str, Any]:
        box = self.page.get_by_label("Ask Sidekick")
        if not self._visible(box, 5000):
            self.go("today")
            if not self._visible(box, 5000):
                raise UiError("no 'Ask Sidekick' box on the screen")
        # Sidekick's replies, not its "Still working…" notice: that is a .msg.sk too, inside the role=status live region, shown while
        # the model is still answering (after 8 s). Counting it returned before a slow model had answered.
        replies = self.page.locator(".msg.sk:not([role=status] .msg.sk)")
        before = replies.count()
        box.first.fill(question)
        box.first.press("Enter")
        deadline = time.time() + wait_s
        while time.time() < deadline and replies.count() <= before:
            self.page.wait_for_timeout(500)
        self.page.wait_for_timeout(800)
        n = replies.count()
        text = replies.last.inner_text() if n > before else ""
        return {"answered": n > before, "answer_chars": len(text), "shot": self.shot("sidekick answer")}

    # ── apps ────────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def business_apps(self) -> Dict[str, Dict[str, Any]]:
        r = self.api("GET", "/api/apps/connect-info")
        if r["status"] != 200 or not isinstance(r["json"], dict):
            detail = (r["json"] or {}).get("detail") if isinstance(r["json"], dict) else None
            raise UiError(f"GET /api/apps/connect-info answered {r['status']}" + (f" ({str(detail)[:160]})" if detail else ""))
        return {a["provider"]: a for a in r["json"].get("business_apps") or [] if isinstance(a, dict) and a.get("provider")}

    def connect_app(self, provider: str, display: str, cfg: Dict[str, Any], read_secret) -> Dict[str, Any]:
        """Connections > Apps: open the app's card, fill its fields from the suite manifest, Connect & verify; return what the screen said."""
        self.go("apps")
        avail = self.page.get_by_role("tab", name=re.compile("^available$", re.I))
        if self._visible(avail):
            avail.first.click()
            self.page.wait_for_timeout(600)
        # The card: the smallest element that holds the app's name (as connect-info gives it) and a button.
        title = self.page.get_by_text(re.compile(rf"^\s*{re.escape(display)}\s*$", re.I))
        if not self._visible(title, 4000):
            raise UiError(f"no card for {display} on Connections > Apps")
        card = title.first.locator("xpath=ancestor::*[.//button][1]")
        opener = card.get_by_role("button", name=re.compile(r"^connect$", re.I))
        if self._visible(opener, 1500):
            opener.first.click()
            self.page.wait_for_timeout(600)
        if card.locator("input").count() == 0:                 # the fields may open in a dialog rather than on the card
            dlg = self.page.get_by_role("dialog")
            if self._visible(dlg, 2000):
                card = dlg.first
        filled = []
        inputs = card.locator("input")
        for i in range(inputs.count()):
            el = inputs.nth(i)
            name = (el.get_attribute("name") or el.get_attribute("id") or "").rsplit("-", 1)[-1]
            label = (el.get_attribute("aria-label") or "").lower()
            key = name if name in FIELD_ALIASES or name == "base_url" else next(
                (k for k in FIELD_ALIASES if k.replace("_", " ") in label), "base_url" if ("address" in label or "url" in label) else "")
            if not key:
                continue
            if key == "base_url":
                value = str(cfg.get("base_url") or "")
            else:
                value = next((read_secret(cfg.get("credentials") or {}, a) for a in FIELD_ALIASES[key] if read_secret(cfg.get("credentials") or {}, a)), "")
                if not value and key == "account_id":
                    value = str(cfg.get("account_id") or "")
            if value:
                el.fill(str(value))
                filled.append(key)
        submit = card.get_by_role("button", name=re.compile(r"connect (&|and) verify", re.I))
        if not self._visible(submit, 2000):
            raise UiError(f"{display}: no 'Connect & verify' button on its card")
        submit.first.click()
        # The outcome: the app's row says it is verified, or the card says why not (only the card: the page header has its own
        # "Health: not checked"). The app checks the key with the real core, which may be slow to answer its first request.
        said, rx = None, re.compile(r"[^\n]*(could not|refused|rejected|not (checked|saved)|failed|did not|isn't|is not)[^\n]*", re.I)
        deadline = time.time() + 150
        while time.time() < deadline and said is None:
            row = self.business_apps().get(provider) or {}
            if row.get("state") == "VERIFIED_READ":
                said = str(row.get("verified") or "verified")
                break
            try:
                m = rx.search(card.inner_text(timeout=2000))
                said = m.group(0).strip() if m else None
            except Exception:  # noqa: BLE001 - the card re-rendered; the row decides
                pass
            if said is None:
                self.page.wait_for_timeout(1500)
        return {"filled": filled, "said": said, "shot": self.shot(f"connect {provider}")}

    # ── agent ───────────────────────────────────────────────────────────────────────────────────────────────────────────────────
    def connect_agent(self, name: str, secret_out: Path) -> Dict[str, Any]:
        """Connections > Agents: the connect form; the connect answer (which the screen shows once) is kept in a 0600 file for the MCP
        client, never in evidence."""
        self.go("agents")
        form_name = self.page.get_by_label(re.compile(r"^name", re.I))
        if not self._visible(form_name, 5000):
            raise UiError("no agent connect form (Name) on Connections > Agents")
        form_name.first.fill(name)
        # the grants it may use: the read-only ones (what the MCP read tool needs), else the first offered
        grants = self.page.locator("label.grant").filter(has=self.page.locator("input[type=checkbox]"))
        ticked = []
        for i in range(grants.count()):
            g = grants.nth(i)
            if re.search(r"\.read\b", g.inner_text()):
                box = g.locator("input[type=checkbox]")
                if not box.is_checked():
                    box.check()
                ticked.append(g.inner_text().split()[0])
        if not ticked and grants.count():
            grants.first.locator("input[type=checkbox]").check()
            ticked.append(grants.first.inner_text().split()[0])
        captured: Dict[str, Any] = {}

        def grab(resp):
            if resp.request.method == "POST" and resp.url.split("?")[0].endswith("/api/local-agents"):
                try:
                    captured["doc"] = resp.json()
                    captured["status"] = resp.status
                except Exception:  # noqa: BLE001
                    captured["status"] = resp.status
        self.page.on("response", grab)
        btn, _ = self._button([r"^connect$"])
        if btn is None:
            raise UiError("no Connect button in the agent form")
        shot = self.shot("agent connect form")                       # before Connect: the screen after it shows the agent's token once
        btn.click()
        deadline = time.time() + 30
        while time.time() < deadline and "status" not in captured:
            self.page.wait_for_timeout(300)
        self.page.remove_listener("response", grab)
        self.go("approvals")                                          # off the screen that shows the token: no screenshot or page text keeps it
        if captured.get("status") != 200 or not isinstance(captured.get("doc"), dict):
            raise UiError(f"connecting the agent answered {captured.get('status')}")
        doc = captured["doc"]
        fd = os.open(secret_out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(doc, f)
        server = doc.get("mcp_server") or {}
        return {"agent_id": (doc.get("agent") or {}).get("id"), "mcp_command": Path(str(server.get("command", ""))).name, "grants": ticked,
                "token_shown_once": bool(doc.get("token_shown_once")), "shot": shot}

    # ── workflow templates and approvals ────────────────────────────────────────────────────────────────────────────────────────
    def choose_replacement_supplier(self, supplier: str) -> None:
        self.go("context")
        if not self.open_tab("Add or edit"):
            raise UiError("Your context does not offer Add or edit")
        form = self.page.get_by_role("form", name="Add an entry")
        form.get_by_label("What would you like to customise").select_option(label="Support escalation")
        form.get_by_label("The supplier a replacement order").fill(supplier)
        form.get_by_role("radio", name="This workflow only").check()
        form.get_by_role("button", name="Save", exact=True).click()
        self.page.get_by_text("ERPNext name).: saved.", exact=False).first.wait_for(timeout=10000)

    def launch_template(self, tpl: Dict[str, Any], subject: str = "") -> Dict[str, Any]:
        """Automations > Workflows: the template's card (``data-template-id``), "Run" (or "Run with sample data" when the seeded record
        is offered only there), the seeded record in "Record to run on", then "Launch" once the preview allows it."""
        tried = []
        kid = tpl.get("kernel_id") or tpl["id"]
        if not subject:
            raise UiError("the workflow needs a seeded record identifier")
        for section in ("workflows", "automations"):
            self.go(section)
            # A blocked preview can stay open across hash navigation and hide every Run button.
            previous = self.page.get_by_test_id("workflow-launcher")
            if self._visible(previous, 500):
                previous.get_by_role("button", name="Close", exact=True).click()
                previous.wait_for(state="hidden", timeout=5000)
            card = self.page.locator(f"[data-template-id='{kid}']")
            if not self._visible(card, 3000):
                card = self.page.locator(".card").filter(has_text=re.compile("|".join(re.escape(t) for t in tpl["match"]), re.I))
            if not self._visible(card, 1500):
                tried.append(f"#/{section}: no '{tpl['title']}'")
                continue
            card = card.first
            for run_name in (r"^run$", r"^run with sample data$"):
                btn = card.get_by_role("button", name=re.compile(run_name, re.I))
                if not self._visible(btn, 1500):
                    tried.append(f"#/{section}: no '{run_name.strip('^$')}' button on '{tpl['title']}'")
                    continue
                if btn.first.is_disabled():
                    tried.append(f"#/{section}: '{run_name.strip('^$')}' is disabled on '{tpl['title']}' (the template says it is not ready)")
                    continue
                btn.first.click()
                launcher = self.page.locator("[data-testid='workflow-launcher']")
                if not self._visible(launcher, 8000):
                    tried.append(f"#/{section}: '{run_name.strip('^$')}' opened no launcher")
                    continue
                picked = ""
                sel = launcher.locator("select")
                deadline = time.time() + 30
                while time.time() < deadline and sel.count() == 0:
                    self.page.wait_for_timeout(500)
                if sel.count():
                    opts = sel.first.locator("option")
                    for i in range(opts.count()):
                        txt = opts.nth(i).inner_text()
                        if opts.nth(i).get_attribute("value") == subject:
                            sel.first.select_option(value=subject)
                            picked = txt.strip()
                            break
                if not picked:
                    tried.append(f"#/{section}: '{run_name.strip('^$')}' does not offer the seeded record ({subject})")
                    close = launcher.get_by_role("button", name=re.compile(r"^close$", re.I))
                    if self._visible(close, 1000):
                        close.first.click()
                    continue
                go = launcher.get_by_role("button", name=re.compile(r"^launch$", re.I))
                deadline = time.time() + 60                      # the preview is read from the real apps before Launch is allowed
                while time.time() < deadline and (not self._visible(go, 1000) or go.first.is_disabled()):
                    self.page.wait_for_timeout(1000)
                if not self._visible(go, 1000) or go.first.is_disabled():
                    said = launcher.inner_text()[:300].replace("\n", " ")
                    self.shot(f"no launch {tpl['id']}")
                    raise UiError(f"the preview for {picked} does not allow a launch: {said}")
                if sel.first.input_value() != subject:
                    raise UiError("the selected record changed before launch")
                go.first.click()
                self.page.wait_for_timeout(2000)
                return {"where": section, "title": tpl["title"], "button": run_name.strip("^$"), "subject": picked,
                        "shot": self.shot(f"launched {tpl['id']}")}
        offered = self.api("GET", "/api/workflows/templates")
        if offered["status"] != 200:
            raise UiError(f"this build offers no workflow templates (GET /api/workflows/templates answered {offered['status']}); "
                          + "; ".join(tried))
        body = offered["json"]
        rows = body.get("templates", []) if isinstance(body, dict) else body if isinstance(body, list) else []
        ids = sorted({str(t.get("id")) for t in rows if isinstance(t, dict)})
        where = "the kernel offers it" if kid in ids else f"the kernel offers {ids}, not {kid}"
        raise UiError(f"{where}, but it cannot be launched from the UI: " + "; ".join(tried))

    def waiting_approvals(self) -> List[Dict[str, Any]]:
        r = self.api("GET", "/api/approvals")
        if r["status"] != 200 or not isinstance(r["json"], dict):
            raise UiError(f"GET /api/approvals answered {r['status']}")
        return [w for w in r["json"].get("waiting") or [] if isinstance(w, dict)]

    #: the states of a decided approval card, by decision (agentic_os/projects/approval_center.py)
    UNDECIDED = {"pending", "awaiting_approval", "AWAITING_APPROVAL"}
    REJECTED = {"rejected", "REJECTED"}
    NOT_APPROVED = UNDECIDED | REJECTED | {"expired", "withdrawn"}

    def decide(self, match: List[str], decision: str, known_ids: List[str], confirm_s: float = 90) -> Dict[str, Any]:
        """Approvals: open the NEW waiting card (not in known_ids) whose title matches the template, press Approve or Reject, and confirm
        that the decision registered: that approval leaves the waiting list and is among the recent ones with the decision's outcome."""
        deadline = time.time() + 180
        fresh: List[Dict[str, Any]] = []
        while time.time() < deadline:
            fresh = [w for w in self.waiting_approvals() if str(w.get("id")) not in known_ids]
            if fresh:
                break
            time.sleep(2)
        if not fresh:
            raise UiError("no approval waits for the run within 180 s")
        rx = re.compile("|".join(re.escape(m) for m in match), re.I)
        mine = [w for w in fresh if rx.search(json.dumps(w))]
        if not mine:
            raise UiError(f"no new waiting approval matches the template ({len(fresh)} new, none named {match})")
        target = mine[0]
        self.go("approvals")
        review = self.page.get_by_role("button", name=re.compile(r"^review: ", re.I)).filter(has_text=re.compile(r"review", re.I))
        title = str(target.get("title") or "")
        btn = self.page.get_by_role("button", name=re.compile(r"^review: " + re.escape(title[:60]), re.I)) if title else review
        if not self._visible(btn, 5000):
            raise UiError(f"the approval '{title[:60]}' is not on the Approvals screen")
        btn.first.click()
        self.page.wait_for_timeout(1200)
        before_shot = self.shot(f"approval {decision} before")
        label = {"approve": r"^approve$", "reject": r"^reject$"}[decision]
        act = self.page.get_by_role("button", name=re.compile(label, re.I))
        if not self._visible(act, 4000):
            raise UiError(f"no {decision.title()} button on the approval")
        if not act.first.is_enabled():
            raise UiError(f"the {decision.title()} button is disabled on the approval (an attestation or a second person may be required)")
        act.first.click()
        self.page.wait_for_timeout(2500)
        after_shot = self.shot(f"approval {decision} after")
        settled = self.decision_registered(str(target.get("id")), decision, confirm_s)
        return {"approval_id": target.get("id"), "title": title[:120], "decision": decision, "registered_state": settled,
                "shot_before": before_shot, "shot_after": after_shot}

    def decision_registered(self, approval_id: str, decision: str, wait_s: float = 90) -> str:
        """The state the approval settled in, once it left the waiting list and shows among the recent ones with the decision's outcome
        (rejected for a rejection; anything decided but a rejection or an expiry for an approval). UiError when it does not."""
        deadline = time.time() + wait_s
        seen = "not read"
        while True:
            r = self.api("GET", "/api/approvals")
            if r["status"] == 200 and isinstance(r["json"], dict):
                waiting = {str(w.get("id")) for w in r["json"].get("waiting") or [] if isinstance(w, dict)}
                done = next((c for c in r["json"].get("recent") or [] if isinstance(c, dict) and str(c.get("id")) == approval_id), None)
                seen = "still waiting" if approval_id in waiting else (f"recent, state {done.get('state')!r}" if done else "neither waiting nor recent")
                if approval_id not in waiting and done is not None:
                    state = str(done.get("state"))
                    ok = state in self.REJECTED if decision == "reject" else state not in self.NOT_APPROVED
                    if ok:
                        return state
            else:
                seen = f"GET /api/approvals answered {r['status']}"
            if time.time() >= deadline:
                raise UiError(f"the {decision} of approval {approval_id} did not register within {int(wait_s)} s ({seen})")
            time.sleep(2)

    def close(self) -> None:
        try:
            if self.ctx is not None:
                self.ctx.close()
            self.browser.close()
        finally:
            self._pw.stop()
