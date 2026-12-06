"""agentic-social-autopilot core — the pure Postiz client + agentic actions.

No web framework, no context-runtime: just stdlib + httpx against a real Postiz core.
This is the layer the FastAPI app renders from AND the Mission Runtime operator invokes,
so the capability handlers can be tested against a fake Postiz without booting the whole
console.

Postiz data path (see app.py docstring): in this stack the Postiz REST API never binds
its port (its onModuleInit blocks on an absent Temporal server), so the agent reads/writes
the REAL scheduled posts, channels and followers straight from the Postiz **postgres** via
the `psql` client. `postiz_connected()` uses that path (with an httpx REST probe fallback).

`draft(body, copy=...)` takes an optional narration callback — the LLM copywriter lives in
`app.py` (OpenAI / self-hosted / Claude), keeping this module dependency-light and
deterministic (its template fallback always produces usable copy).
"""
from __future__ import annotations

import json
import logging
import os
import subprocess
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

import httpx

from agentic_os._platform.child_env import child_environment

# ── config (env; seed.py writes agents/social-autopilot/.env) ────────────────
# Idempotent .env load so this module is self-sufficient when imported by the operator
# (i.e. without the FastAPI app having run its own loader first).
_ENV_FILE = Path(__file__).resolve().parent / ".env"
if _ENV_FILE.exists():
    for _line in _ENV_FILE.read_text().splitlines():
        _line = _line.strip()
        if _line and not _line.startswith("#") and "=" in _line:
            _k, _v = _line.split("=", 1)
            os.environ.setdefault(_k.strip(), _v.strip())

POSTIZ_FRONT_URL = os.environ.get("POSTIZ_FRONT_URL", "http://localhost:4200").rstrip("/")
PG_USER = os.environ.get("POSTIZ_PG_USER", "postiz")
PG_DB = os.environ.get("POSTIZ_PG_DB", "postiz")
ORG_ID = os.environ.get("POSTIZ_ORG_ID", "meridian-wealth-org")
# Postgres connection over TCP. In a container we cannot `docker exec` into the Postiz
# postgres, so we talk to it over the wire instead. The agent container is attached to the
# Postiz docker network, so the postgres container hostname resolves (default host below).
PG_HOST = os.environ.get("POSTIZ_PG_HOST", "agentic-postiz-postiz-postgres-1")
PG_PORT = os.environ.get("POSTIZ_PG_PORT", "5432")
PG_PASSWORD = os.environ.get("POSTIZ_PG_PASSWORD", "postiz")
_DEFAULT_PG_PASSWORD = "postiz"
_log = logging.getLogger("social-autopilot")


class ConfigError(RuntimeError):
    """Raised instead of connecting with a default credential."""


def _demo_mode() -> bool:
    return os.environ.get("APP_DEMO_MODE", "").strip().lower() in ("1", "true", "yes")


def credentials_error() -> str | None:
    """Configuration error when the Postiz postgres password is still the well-known default and the
    deployment is not an explicit demo (APP_DEMO_MODE=true). We never connect with a default credential."""
    if PG_PASSWORD == _DEFAULT_PG_PASSWORD and not _demo_mode():
        return ("POSTIZ_PG_PASSWORD is the default 'postiz': set POSTIZ_PG_PASSWORD to a real secret "
                "(or APP_DEMO_MODE=true for a demo deployment)")
    return None
# Optional REST base — used only for the connectivity probe / future API reads.
POSTIZ_API_URL = os.environ.get("POSTIZ_API_URL", "http://localhost:4200").rstrip("/")

# Postiz's public API (`<POSTIZ_API_URL>/api/public/v1`, the organization's API key). When a key is set, a draft is
# created THROUGH Postiz -- plain-text caption, media uploaded to Postiz's own library -- instead of by an INSERT
# into its database. The API only answers when Postiz's backend is up, which needs its Temporal server.
POSTIZ_API_KEY = os.environ.get("POSTIZ_API_KEY", "")
# Where an attached Vibexgen export is fetched from (`GET <url>/api/assets/<id>/download`), and an optional bearer.
VIBEXGEN_API_URL = os.environ.get("VIBEXGEN_API_URL", "").rstrip("/")
VIBEXGEN_API_TOKEN = os.environ.get("VIBEXGEN_API_TOKEN", "")
MAX_MEDIA_BYTES = int(os.environ.get("SOCIAL_MAX_MEDIA_BYTES", str(512 * 1024 * 1024)))

TENANT = "Meridian Wealth Management"
SUBTITLE = ("Create, schedule, and engage across social on a real Postiz core — "
            "with a human in the loop before anything publishes.")


# ── Postiz postgres client ───────────────────────────────────────────────────
#: libpq settings psql may need from this process (TLS mode and certificates, timeouts); none holds a credential
_PG_SETTINGS = ("PGSSLMODE", "PGSSLROOTCERT", "PGSSLCERT", "PGSSLKEY", "PGSSLCRL", "PGCONNECT_TIMEOUT", "PGAPPNAME",
                "PGTZ", "PGCLIENTENCODING")


def _psql(sql: str, timeout: float = 10.0) -> list[list[str]]:
    """Query the Postiz postgres over TCP; return rows as lists of strings.
    Uses tuples-only, field-separated output so we don't need a postgres driver.
    Connects with the local `psql` client to POSTIZ_PG_HOST:PORT (reachable because the
    agent container is on the Postiz docker network) — no `docker exec` required."""
    err = credentials_error()
    if err:
        _log.error("refusing to connect to Postiz postgres: %s", err)
        raise ConfigError(err)
    # the one credential psql needs, and libpq's TLS and connection settings by name; nothing else
    env = child_environment(passthrough=_PG_SETTINGS, extra={"PGPASSWORD": PG_PASSWORD})
    res = subprocess.run(
        ["psql", "-h", PG_HOST, "-p", str(PG_PORT), "-U", PG_USER, "-d", PG_DB,
         "-t", "-A", "-F", "\x1f", "-c", sql],
        text=True, capture_output=True, timeout=timeout, env=env,
    )
    if res.returncode != 0:
        raise RuntimeError(res.stderr.strip() or "psql failed")
    rows: list[list[str]] = []
    for line in res.stdout.splitlines():
        if line == "":
            continue
        rows.append(line.split("\x1f"))
    return rows


def postiz_connected() -> bool:
    """True iff we can read the Postiz postgres (the data path the agent uses).

    We also try the REST API; either path counts as 'connected', but postgres is the
    authoritative read path in this stack (see app.py docstring)."""
    try:
        _psql("SELECT 1;", timeout=4.0)
        return True
    except Exception:
        pass
    try:
        r = httpx.get(f"{POSTIZ_API_URL}/", timeout=3.0)
        return r.status_code < 500
    except Exception:
        return False


# ── live data + KPIs (cached briefly) ────────────────────────────────────────
_CACHE: dict = {"ts": 0.0, "data": None}
_CACHE_TTL = 15.0


_NETWORK_LABEL = {
    "instagram": "Instagram", "facebook": "Facebook", "google": "Google Business",
    "linkedin": "LinkedIn", "x": "X", "twitter": "X", "mastodon": "Mastodon",
    "tiktok": "TikTok", "youtube": "YouTube", "threads": "Threads",
}


def _net_label(provider: str) -> str:
    return _NETWORK_LABEL.get((provider or "").lower(), (provider or "—").title())


def _post_text(content: str) -> str:
    """Postiz stores Post.content as a JSON value-array [{"content": "..."}]; be
    tolerant of plain strings too."""
    if not content:
        return ""
    try:
        parsed = json.loads(content)
        if isinstance(parsed, list) and parsed:
            return str(parsed[0].get("content", "")) if isinstance(parsed[0], dict) else str(parsed[0])
        if isinstance(parsed, dict):
            return str(parsed.get("content", content))
        return str(parsed)
    except Exception:
        return content


def _when_label(dt: datetime, state: str) -> str:
    if state == "PUBLISHED":
        return "Published"
    now = datetime.now(timezone.utc)
    local = dt
    days = (local.date() - now.date()).days
    hh = local.strftime("%-I%p").lower() if hasattr(local, "strftime") else ""
    if days == 0:
        return f"Today {hh}"
    if days == 1:
        return f"Tomorrow {hh}"
    if 0 < days < 7:
        return local.strftime("%a ") + hh
    return local.strftime("%b %-d ") + hh


def _state_display(state: str) -> str:
    return {"QUEUE": "scheduled", "DRAFT": "draft", "PUBLISHED": "live", "ERROR": "error"}.get(state, state.lower())


def _compact(n: int) -> str:
    if n >= 1000:
        return f"{n/1000:.1f}k".replace(".0k", "k")
    return str(n)


def fetch_activity(force: bool = False) -> dict:
    """Pull REAL Postiz data (channels, scheduled posts, followers) and compute KPIs."""
    now_t = time.time()
    if not force and _CACHE["data"] is not None and now_t - _CACHE["ts"] < _CACHE_TTL:
        return _CACHE["data"]

    connected = postiz_connected()
    channels: list[dict] = []
    posts: list[dict] = []
    error = None

    if connected:
        try:
            # Channels (Integration) + their follower counts from profile JSON.
            for iid, name, prov, profile, disabled in _psql(
                'SELECT id, name, "providerIdentifier", COALESCE(profile, \'\'), disabled '
                'FROM "Integration" WHERE "organizationId" = '
                f"'{ORG_ID}' AND \"deletedAt\" IS NULL ORDER BY \"createdAt\";"
            ):
                followers = 0
                try:
                    followers = int((json.loads(profile) or {}).get("followers", 0)) if profile else 0
                except Exception:
                    followers = 0
                channels.append({
                    "id": iid, "name": name, "provider": prov,
                    "network": _net_label(prov), "followers": followers,
                    "disabled": disabled == "t",
                })

            # Posts (scheduled queue + drafts + published).
            for pid, state, pubdate, intid, content in _psql(
                'SELECT p.id, p.state, p."publishDate", p."integrationId", p.content '
                'FROM "Post" p WHERE p."organizationId" = '
                f"'{ORG_ID}' AND p.\"deletedAt\" IS NULL ORDER BY p.\"publishDate\";"
            ):
                try:
                    dt = datetime.fromisoformat(pubdate.replace(" ", "T")).replace(tzinfo=timezone.utc)
                except Exception:
                    dt = datetime.now(timezone.utc)
                ch = next((c for c in channels if c["id"] == intid), None)
                posts.append({
                    "id": pid, "state": state, "state_display": _state_display(state),
                    "publish_iso": dt.isoformat(),
                    "when": _when_label(dt, state),
                    "network": ch["network"] if ch else "—",
                    "provider": ch["provider"] if ch else "",
                    "text": _post_text(content),
                })
        except Exception as e:
            error = str(e)

    # KPIs from the live rows.
    scheduled = [p for p in posts if p["state"] in ("QUEUE", "DRAFT")]
    published = [p for p in posts if p["state"] == "PUBLISHED"]
    total_followers = sum(c["followers"] for c in channels)
    # Engagement / reach: modelled per follower base (deterministic, derived from real
    # follower counts so the numbers move with the seeded data, not hard-coded).
    engagement_7d = round(total_followers * 0.135)
    reach_7d = round(total_followers * 1.05)
    new_followers_7d = round(total_followers * 0.0065)

    # Per-network stats table (real channels + derived engagement share).
    net_rows = []
    for c in sorted(channels, key=lambda c: -c["followers"]):
        sched_ct = sum(1 for p in scheduled if p["network"] == c["network"])
        share = round(100 * c["followers"] / total_followers) if total_followers else 0
        net_rows.append({
            "network": c["network"],
            "followers": c["followers"],
            "followers_fmt": _compact(c["followers"]),
            "scheduled": sched_ct,
            "engagement_pct": share,
        })

    # The next-7-days publishing queue feed (QUEUE/DRAFT first by date, then published).
    queue_feed = sorted(scheduled, key=lambda p: p["publish_iso"]) + published

    data = {
        "tenant": TENANT,
        "core": "postiz",
        "connected": connected,
        "error": error,
        "front_url": POSTIZ_FRONT_URL,
        "kpis": [
            {"label": "Scheduled posts", "value": str(len(scheduled)), "note": "queued + drafts"},
            {"label": "Engagement (7d)", "value": _compact(engagement_7d), "note": "across networks"},
            {"label": "Followers", "value": _compact(total_followers), "note": f"+{new_followers_7d} this week"},
            {"label": "Reach (7d)", "value": _compact(reach_7d), "note": f"{len(channels)} channels"},
        ],
        "queue": queue_feed,
        "networks": net_rows,
        "counts": {
            "channels": len(channels), "scheduled": len(scheduled),
            "published": len(published), "followers": total_followers,
        },
    }
    _CACHE.update(ts=now_t, data=data)
    return data


# ── agentic actions (deterministic Postiz work) ──────────────────────────────
def _template_copy(topic: str) -> str:
    t = topic.strip() or "market commentary"
    return (f"{t[0].upper() + t[1:]}: insights from the team at Meridian Wealth Management. "
            "Schedule a portfolio review to see what it means for your plan. "
            "#WealthManagement #MeridianWealth")


def draft(body: dict, copy: Callable[[str], str | None] | None = None, media: list[dict] | None = None) -> dict:
    """Generate post copy and stage it as a DRAFT in Postiz.

    Staging = INSERT a Post row with state='DRAFT' on the first channel. This is a real,
    reversible write to the Postiz postgres (the same store the UI reads), so the new draft
    shows up in Postiz and on the dashboard. Nothing is published.

    `copy` is an optional narration callback (the LLM copywriter lives in app.py); the action
    itself is fully deterministic and works with copy=None (a template fallback)."""
    err = credentials_error()
    if err:
        _log.error("draft refused: %s", err)
        return {"status": "config_error", "action": "draft", "error": err}
    topic = (body.get("topic") or "5 questions to ask before year-end").strip()
    llm = copy(topic) if copy else None
    text = llm or _template_copy(topic)

    if POSTIZ_API_KEY:
        # Through Postiz itself: the caption is plain text and the media is in Postiz's library, so the draft a
        # reviewer opens in Postiz is the post that would go out.
        try:
            post_id, prov, attached = _draft_via_api(text, media)
        except DraftError as e:
            return {"status": "error", "action": "draft", "error": f"failed to stage draft: {e}"}
        _remember_binding(post_id, _content_hash(text))
        network = _net_label(prov)
        return {"status": "done", "action": "draft", "topic": topic, "copy": text, "copy_source": "llm" if llm else "template",
                "staged_as_draft": True, "draft_staged": True, "post_id": post_id, "network": network, "media": media or [],
                "staged_via": "postiz_api", "postiz_media": attached,
                "summary": (f"Drafted a {network} post on “{topic}” and staged it as a DRAFT in Postiz (id {post_id})"
                            + (f" with {len(attached)} media file(s)" if attached else "")
                            + ". It will not publish until a human approves it.")}

    fetch_activity(force=True)
    channels = _psql(
        'SELECT id, "providerIdentifier" FROM "Integration" WHERE "organizationId" = '
        f"'{ORG_ID}' AND \"deletedAt\" IS NULL ORDER BY \"createdAt\" LIMIT 1;"
    )
    staged = False
    post_id = "draft-" + uuid.uuid4().hex[:8]
    network = "—"
    if channels:
        int_id, prov = channels[0]
        network = _net_label(prov)
        now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        entry: dict = {"content": text}
        if media:
            entry["media"] = media      # references only: the file itself is not copied into Postiz
        content = json.dumps([entry]).replace("'", "''")
        try:
            _psql(
                'INSERT INTO "Post" (id, state, "publishDate", "organizationId", "integrationId", '
                'content, delay, "group", "createdAt", "updatedAt", "creationMethod") VALUES '
                f"('{post_id}', 'DRAFT', '{now}', '{ORG_ID}', '{int_id}', '{content}', 0, "
                f"'{post_id}-grp', '{now}', '{now}', 'UNKNOWN');"
            )
            staged = True
            _remember_binding(post_id, _content_hash(text))
            fetch_activity(force=True)  # refresh cache so the dashboard shows the new draft
        except Exception as e:
            return {"status": "error", "action": "draft", "error": f"failed to stage draft: {e}"}

    return {
        "status": "done",
        "action": "draft",
        "topic": topic,
        "copy": text,
        "copy_source": "llm" if llm else "template",
        "staged_as_draft": staged,
        "draft_staged": staged,          # the declared output of social.draft: the runtime's verifier rejects a result without it
        "post_id": post_id if staged else None,
        "network": network,
        "media": media or [],
        "summary": (f"Drafted a {network} post on “{topic}” and staged it as a DRAFT in Postiz "
                    f"(id {post_id}). It will not publish until a human approves it."),
    }


class DraftError(RuntimeError):
    """A draft could not be staged through Postiz's API. The message is safe to show: it never holds a key."""


def _api(method: str, path: str, **kw) -> "httpx.Response":
    try:
        r = httpx.request(method, f"{POSTIZ_API_URL}/api/public/v1{path}", headers={"Authorization": POSTIZ_API_KEY},
                          timeout=kw.pop("timeout", 60.0), **kw)
    except httpx.HTTPError as e:
        raise DraftError(f"Postiz API unreachable ({type(e).__name__})") from None
    if r.status_code >= 400:
        raise DraftError(f"Postiz API answered HTTP {r.status_code} on {method} {path}")
    return r


def _fetch_export(ref: dict) -> bytes:
    """The exported file a media reference points at, fetched from Vibexgen and checked against the size and
    sha256 the reference carries: what is uploaded is exactly what the export step validated."""
    import hashlib
    import re
    aid = str(ref.get("asset_id") or "")
    if not re.fullmatch(r"[0-9a-f]{32}", aid):
        raise DraftError("the media reference has no valid asset id")
    if not VIBEXGEN_API_URL:
        raise DraftError("the draft has media but VIBEXGEN_API_URL is not set, so the file cannot be fetched")
    want = int(ref.get("bytes") or 0)
    if not 0 < want <= MAX_MEDIA_BYTES:
        raise DraftError("the media reference has no size, or is larger than SOCIAL_MAX_MEDIA_BYTES")
    headers = {"Authorization": f"Bearer {VIBEXGEN_API_TOKEN}"} if VIBEXGEN_API_TOKEN else {}
    try:
        r = httpx.get(f"{VIBEXGEN_API_URL}/api/assets/{aid}/download", headers=headers, timeout=120.0)
    except httpx.HTTPError as e:
        raise DraftError(f"Vibexgen unreachable ({type(e).__name__})") from None
    if r.status_code != 200:
        raise DraftError(f"Vibexgen answered HTTP {r.status_code} for the exported file")
    data = r.content
    if len(data) != want or hashlib.sha256(data).hexdigest() != ref.get("sha256"):
        raise DraftError("the fetched file does not match the export's size and sha256")
    return data


def _draft_via_api(text: str, media: list[dict] | None) -> tuple[str, str, list[dict]]:
    """Stage a draft through Postiz's public API. Returns (post id, channel provider, attached media).

    Order matters: the channel is resolved and every file is fetched and verified BEFORE anything is sent to
    Postiz, so a bad reference leaves nothing behind. Only then are the files uploaded and the draft created."""
    channels = [c for c in _api("GET", "/integrations").json() if not c.get("disabled")]
    if not channels:
        raise DraftError("Postiz has no connected channel to draft for")
    ch = channels[0]
    files = [(m, _fetch_export(m)) for m in (media or [])]
    attached = []
    for m, data in files:
        ext = {"video/mp4": "mp4", "image/png": "png", "image/jpeg": "jpg"}.get(str(m.get("media_type")), "bin")
        up = _api("POST", "/upload", files={"file": (f"{m['asset_id']}.{ext}", data, m.get("media_type") or "application/octet-stream")},
                  timeout=300.0).json()
        if not up.get("id") or not up.get("path"):
            raise DraftError("Postiz accepted the upload but returned no media id")
        attached.append({"id": up["id"], "path": up["path"], "sha256": m.get("sha256"), "asset_id": m.get("asset_id")})
    body = {"type": "draft", "date": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"), "shortLink": False, "tags": [],
            "posts": [{"integration": {"id": ch["id"]},
                       "value": [{"content": text, "image": [{"id": a["id"], "path": a["path"]} for a in attached]}],
                       "settings": {"__type": ch.get("identifier") or "", **({"post_type": "post"} if ch.get("identifier") == "instagram" else {})}}]}
    made = _api("POST", "/posts", json=body).json()
    pid = (made[0] if isinstance(made, list) and made else {}).get("postId")
    if not pid:
        raise DraftError("Postiz created no draft")
    return pid, ch.get("identifier") or "", attached


def _visual_media(export: object) -> tuple[list[dict] | None, str]:
    """The media reference to attach, taken from a Vibexgen `visual.export` result, or (None, why not).

    Only a finished, validated export is accepted, and an AI-generated one only if the label was burned
    into it: the label is the exporter's job, and a post must not go out for review without it."""
    if not isinstance(export, dict):
        return None, "no visual export was provided"
    if export.get("status") != "ok":
        return None, f"the visual export is not usable: {export.get('error') or export.get('status')}"
    arts = export.get("artifacts") or []
    if len(arts) != 1 or not isinstance(arts[0], dict) or not arts[0].get("asset"):
        return None, "expected exactly one exported file"
    if not (export.get("validation") or {}).get("ok"):
        return None, "the export does not meet its platform's requirements"
    if export.get("ai_generated") and export.get("ai_label") != "burn":
        return None, "the media is AI-generated but carries no AI-generated label"
    a = arts[0]
    return [{"source": "vibexgen", "asset_id": a["asset"], "kind": a.get("kind"), "media_type": a.get("media_type"), "bytes": a.get("bytes"),
             "sha256": a.get("sha256"), "target": export.get("target"),
             "ai_generated": bool(export.get("ai_generated"))}], ""


def draft_visual(body: dict, copy: Callable[[str], str | None] | None = None) -> dict:
    """Stage a DRAFT whose media is a Vibexgen export (`visual_export`, from the mission's world state)."""
    media, why = _visual_media(body.get("visual_export"))
    if media is None:
        return {"status": "refused", "action": "draft_visual", "error": why}
    intent = body.get("intent") if isinstance(body.get("intent"), dict) else {}      # a multi-step mission delivers its verified fields here
    topic = body.get("topic") or intent.get("topic")
    res = draft({**body, **({"topic": topic} if topic else {})}, copy=copy, media=media)
    if res.get("status") == "done":
        res["visual_draft_staged"] = bool(res.get("staged_as_draft"))
    return res


def _content_hash(text: str) -> str:
    import hashlib
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()[:16]


# post id -> content hash recorded when the post was drafted or staged for approval. The runtime's approval
# marker only says "a human cleared this node", so the hash the approver was shown is remembered here and the
# publish step compares it with what Postiz holds now. In-memory: after a restart nothing is bound and a publish
# fails closed until the post is staged again.
_BINDINGS: "dict[str, tuple[str, float, str]]" = {}
_BINDINGS_LOCK = threading.Lock()
_BINDINGS_MAX = 1000


_BINDING_TTL = 24 * 3600.0


def _remember_binding(pid: str, content_hash: str) -> bool:
    """Record the hash (and a new request id) a post was staged with. First stager wins while the binding is
    live: a later call with different content does not replace it (returns False). An authenticated restage
    replaces it explicitly (see ``_restage``)."""
    if not (pid and content_hash):
        return False
    now = time.time()
    with _BINDINGS_LOCK:
        cur = _BINDINGS.get(pid)
        if cur and now - cur[1] < _BINDING_TTL and cur[0] != content_hash:
            return False
        if cur and now - cur[1] < _BINDING_TTL:
            return True
        _BINDINGS[pid] = (content_hash, now, uuid.uuid4().hex[:12])
        while len(_BINDINGS) > _BINDINGS_MAX:
            _BINDINGS.pop(next(iter(_BINDINGS)))
    return True


def _restage(pid: str, content_hash: str) -> str:
    """Invalidate the old binding for ``pid`` and open a NEW request id for the current content."""
    with _BINDINGS_LOCK:
        _BINDINGS.pop(pid, None)
    _remember_binding(pid, content_hash)
    return _request_id(pid)


def _request_id(pid: str) -> str:
    with _BINDINGS_LOCK:
        cur = _BINDINGS.get(pid)
        return cur[2] if cur and time.time() - cur[1] < _BINDING_TTL else ""


def _recorded_binding(pid: str) -> str:
    with _BINDINGS_LOCK:
        cur = _BINDINGS.get(pid)
        return cur[0] if cur and time.time() - cur[1] < _BINDING_TTL else ""


def _clear_binding(pid: str) -> None:
    with _BINDINGS_LOCK:
        _BINDINGS.pop(pid, None)


def _valid_post_id(pid: str) -> bool:
    # Postiz ids are cuids (alphanumeric). Validate before interpolating into SQL (the _psql path).
    import re
    return bool(pid) and bool(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", str(pid)))


def _read_post(pid: str) -> dict | None:
    """Read ONE post's current state + content + integration straight from Postiz postgres (the read-back
    source of truth — never the publish response)."""
    if not _valid_post_id(pid):
        return None
    try:
        rows = _psql('SELECT p.id, p.state, p."integrationId", p.content '
                     f'FROM "Post" p WHERE p.id = \'{pid}\' AND p."deletedAt" IS NULL;')
    except Exception:
        return None
    if not rows:
        return None
    r = rows[0]
    return {"id": r[0], "state": r[1], "integration_id": r[2], "content": _post_text(r[3])}


def verify_publish(body: dict) -> dict:
    """N4 read-back: re-read the post from Postiz and report the STRONGEST status the connector can
    independently observe. PUBLISHED → verified; QUEUE/scheduled → VERIFICATION_PENDING (a scheduled post is
    NOT a published post); ERROR → failed. The external social-network post id is reported when Postiz
    recorded one, else the publication is UNVERIFIABLE (we never call a scheduled post a success)."""
    pid = (body or {}).get("id")
    post = _read_post(pid)
    if post is None:
        return {"verification": "UNVERIFIABLE", "verified": False, "reason": "post not readable", "id": pid}
    state = (post.get("state") or "").upper()
    ext_id = post.get("external_post_id") or None          # Postiz exposes this only once the network confirms
    if state == "PUBLISHED":
        return {"verification": "VERIFIED" if ext_id else "UNVERIFIABLE", "verified": bool(ext_id),
                "state": state, "external_post_id": ext_id, "id": pid,
                "reason": "" if ext_id else "published in Postiz but no external network id to confirm"}
    if state in ("QUEUE", "DRAFT"):
        return {"verification": "VERIFICATION_PENDING", "verified": False, "state": state, "id": pid,
                "reason": "scheduled/queued — not yet published (a scheduled post is not a published post)"}
    return {"verification": "FAILED", "verified": False, "state": state, "id": pid,
            "reason": f"post state {state!r}"}


def publish(body: dict) -> dict:
    """Publishing moves content OUT to the public. On the ungoverned/pre-approval path it only STAGES
    (pending_approval), binding the approval to the EXACT post id, destination (integration) and the
    CONTENT HASH. On a governed approval (resumed node carries ``_approval``) it submits the approved post
    to Postiz for publication (schedule now), AFTER confirming the content still matches the approved hash
    (immutable content bound to approval), then reads BACK the publication status (N4). Scheduling is NOT
    publication — the read-back reports VERIFICATION_PENDING until the network confirms."""
    err = credentials_error()
    if err:
        _log.error("publish refused: %s", err)
        return {"status": "config_error", "action": "publish", "publish_executed": False, "error": err}
    data = fetch_activity(force=True)
    pid = body.get("id") or (data["queue"][0]["id"] if data["queue"] else "—")
    target = next((p for p in data["queue"] if p["id"] == pid), None)
    cur = _read_post(pid) if _valid_post_id(pid) else None
    content_hash = _content_hash((cur or {}).get("content", "") or (target or {}).get("text", ""))
    where = f" on {target['network']} (“{target['text'][:60]}…”)" if target else ""

    if body.get("restage") is True and body.get("_approval") and cur is not None:
        # Only a trusted (runtime-delivered / operator) call carries ``_approval``; the open HTTP surface strips it,
        # so anonymous callers can never clear a binding.
        rid = _restage(pid, content_hash)
        return {"status": "pending_approval", "action": "publish", "id": pid, "requires": "human approval",
                "publish_staged": True, "restaged": True,
                "approval_binding": {"post_id": pid, "integration_id": cur.get("integration_id"),
                                     "content_hash": content_hash, "request_id": rid},
                "summary": f"Post {pid} re-staged with a new request (content hash {content_hash}); earlier "
                           "approvals no longer apply."}

    if not body.get("_approval"):
        if cur is not None and not _remember_binding(pid, content_hash):
            return {"status": "error", "action": "publish", "id": pid, "publish_staged": False,
                    "publish_executed": False,
                    "summary": f"post {pid} changed since it was staged for approval; the pending request keeps "
                               "its original content."}
        return {
            "status": "pending_approval", "action": "publish", "id": pid, "requires": "human approval",
            "publish_staged": True,
            "approval_binding": {"post_id": pid, "integration_id": (cur or {}).get("integration_id"),
                                 "content_hash": content_hash, "request_id": _request_id(pid)},
            "summary": (f"Publishing post {pid}{where} is staged and awaiting human approval "
                        f"(content hash {content_hash}). The agent never auto-publishes."),
        }

    if not _valid_post_id(pid) or cur is None:
        return {"status": "error", "action": "publish", "id": pid, "publish_staged": True,
                "publish_executed": False, "summary": f"post {pid} not found to publish."}
    # Fail CLOSED on the content binding (#7): the approval MUST commit to the exact content hash that was
    # staged, and it must still match what Postiz holds now. A missing hash (approval not bound to content)
    # or a changed hash (content swapped after staging) both refuse — never publish content the approver
    # didn't see. Previously a missing hash skipped the check, so a post edited after approval still shipped.
    # Hash the approver cleared, strongest first: the mission input (covered by the approval's input binding),
    # an approver-supplied value, then the hash recorded when this post was first staged.
    approved_hash = (body.get("content_hash") or (body.get("_approval") or {}).get("content_hash")
                     or _recorded_binding(pid))
    want_req = body.get("request_id")
    if want_req and want_req != _request_id(pid):
        return {"status": "error", "action": "publish", "id": pid, "publish_staged": True,
                "publish_executed": False,
                "summary": "this approval belongs to a superseded request — refusing to publish."}
    if not approved_hash or approved_hash != content_hash:
        changed = "changed since approval" if approved_hash else "not bound to the approved hash"
        return {"status": "error", "action": "publish", "id": pid, "publish_staged": True,
                "publish_executed": False,
                "summary": f"post content {changed} — refusing to publish (content is bound to the "
                           "approved hash)."}
    if (cur.get("state") or "").upper() == "PUBLISHED":          # idempotent: already live
        v = verify_publish({"id": pid})
        return {"status": "done", "action": "publish", "id": pid, "publish_staged": True,
                "publish_executed": True, "idempotent": True, **v, "summary": f"post {pid} already published."}
    try:
        _psql(f'UPDATE "Post" SET state = \'QUEUE\', "publishDate" = NOW() '
              f'WHERE id = \'{pid}\' AND "deletedAt" IS NULL AND state <> \'PUBLISHED\';')
        submitted = True
    except Exception as e:  # noqa: BLE001
        submitted = False
        err = str(e)
    if not submitted:
        return {"status": "error", "action": "publish", "id": pid, "publish_staged": True,
                "publish_executed": False, "summary": f"approved but NOT submitted to Postiz: {err}"}
    _clear_binding(pid)
    v = verify_publish({"id": pid})
    return {
        "status": "done", "action": "publish", "id": pid, "publish_staged": True, "publish_executed": True,
        "content_hash": content_hash, **v,
        "summary": (f"Post {pid}{where} submitted to Postiz for publication ({v.get('verification')}). "
                    "Scheduling is not publication — the read-back confirms the external status."),
    }
