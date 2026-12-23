#!/usr/bin/env python3
"""
Thesis-Based Market Research Agent

Reads a Markdown file of investment theses and research topics and, for each
thesis, produces a short for / against read plus a "names to watch" table of
indexes and stocks that would move if the thesis plays out, each with its live
price and one-week change. It is a research agent, not a trading agent: it
builds no portfolios and gives no sizing. A closing "research suggestions"
section surfaces developments you are not yet tracking.

Drives Claude via the local Claude Code CLI (`claude -p`) with WebSearch
enabled, so research is grounded in current information rather than the
model's training cutoff. No Anthropic API credits used — billed against your
Claude Code subscription.

Designed to be safely public: never reads or references portfolio positions.
Inputs are beliefs; outputs are research notes.

Usage:
    python thesis_research.py                          # all theses + topics + research suggestions
    python thesis_research.py --theses path/to/x.md    # override input path
    python thesis_research.py --skip-new-thesis-scan   # only refresh existing
    python thesis_research.py --thesis "AI infra"      # filter by title substring
    python thesis_research.py --test                   # print, don't save
    python thesis_research.py --no-web                 # disable WebSearch

Weekend-batch mode (spreads the Claude calls across many scheduled runs so a
single 5-hour quota window is never spiked):
    python thesis_research.py --research-next          # research ONE pending unit
    python thesis_research.py --assemble               # stitch the batch into a report
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import Counter
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml
import yfinance as yf

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ── Config ──────────────────────────────────────────────────────────────────
SCRIPT_DIR = Path(__file__).parent
DEFAULT_THESES_FILE = SCRIPT_DIR / "theses.md"
EXAMPLE_THESES_FILE = SCRIPT_DIR / "theses.example.md"
REPORTS_DIR = SCRIPT_DIR / "reports"
# Weekend-batch state: one manifest per upcoming-Monday batch lives here.
PARTIAL_DIR = REPORTS_DIR / "partial"
ARCHIVE_DIR = PARTIAL_DIR / "archive"
# A unit that keeps failing is dropped after this many attempts so weekend
# slots don't burn forever retrying a genuinely broken thesis.
MAX_ATTEMPTS = 3
ET = ZoneInfo("America/New_York")


def _load_dotenv(path: Path) -> None:
    """Minimal .env loader (KEY=VALUE lines, # comments, optional quotes).
    Values already present in the environment win, so a shell-exported key
    overrides the file. Scheduled-task runs don't inherit user shell exports,
    so without this the Alpaca keys were never seen by unattended runs."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip("'\"")
        if key and value and key not in os.environ:
            os.environ[key] = value


_load_dotenv(SCRIPT_DIR / ".env")

ALPACA_KEY = os.environ.get("ALPACA_API_KEY")
ALPACA_SECRET = os.environ.get("ALPACA_API_SECRET")
ALPACA_FEED = os.environ.get("ALPACA_FEED", "iex").lower()

# Preferred model, with a fallback for when it isn't available on the
# subscription (Fable 5 comes and goes week to week). Every call tries the
# preferred model first and retries once on the fallback — see call_claude.
CLAUDE_MODEL = "claude-fable-5"
CLAUDE_FALLBACK_MODEL = "claude-opus-4-8"
# Web research is materially slower than the price-only brief — give it room.
CLAUDE_TIMEOUT_SEC = 900

# Optional Obsidian delivery: when OBSIDIAN_VAULT_DIR is set (usually via .env),
# every saved report is also written into the vault. Plain file write — Obsidian
# indexes disk changes itself, so this works unattended with no plugins/API.
OBSIDIAN_VAULT_DIR = os.environ.get("OBSIDIAN_VAULT_DIR")
OBSIDIAN_REPORTS_SUBDIR = "claude reports/market research agent"

# ── Auth health & alerting ──────────────────────────────────────────────────
# The weekend worker strips ANTHROPIC_API_KEY (see call_claude), so every call
# rides on the Claude Code *subscription* OAuth token stored here. When that
# token expires or is revoked the CLI returns HTTP 401 and the only fix is an
# interactive `claude` → /login. Path is overridable via env for tests.
CREDENTIALS_PATH = Path(os.environ.get(
    "CLAUDE_CREDENTIALS_PATH", Path.home() / ".claude" / ".credentials.json"))
# Optional push channels — set either in .env to get phone/desktop pushes.
# NOTIFY_NTFY_TOPIC: a private, random ntfy.sh topic (or a full URL); install the
# ntfy app and subscribe to it. NOTIFY_WEBHOOK_URL: a Slack/Discord/generic webhook.
NOTIFY_NTFY_TOPIC = os.environ.get("NOTIFY_NTFY_TOPIC")
NOTIFY_WEBHOOK_URL = os.environ.get("NOTIFY_WEBHOOK_URL")
# Written when an auth alert fires so the ~16 weekend slots don't each re-push;
# cleared automatically by the next successful Claude call.
AUTH_ALERT_SENTINEL = PARTIAL_DIR / "_auth_alert.flag"
# The long-lived `claude setup-token` token is opaque (no embedded expiry), so
# record its expiry date by hand (YYYY-MM-DD via CLAUDE_CODE_OAUTH_TOKEN_EXPIRES
# in .env) when you generate it. Reports count down to it; the pre-flight warns
# once it's within this many days.
TOKEN_WARN_DAYS = 30


# ── Claude Code CLI plumbing ────────────────────────────────────────────────

def find_claude_exe() -> str:
    """Locate the Claude Code CLI. Try PATH first, then scan known Windows
    install dirs for the highest-versioned claude.exe so updates don't break."""
    on_path = shutil.which("claude")
    if on_path:
        return on_path
    candidates = [
        Path(os.environ.get("LOCALAPPDATA", "")) / "Packages" / "Claude_pzs8sxrjxfjjc" / "LocalCache" / "Roaming" / "Claude" / "claude-code",
        Path(os.environ.get("APPDATA", "")) / "Claude" / "claude-code",
    ]
    for base in candidates:
        if not base.exists():
            continue
        versions = sorted(
            (p for p in base.iterdir() if p.is_dir() and (p / "claude.exe").exists()),
            key=lambda p: tuple(int(x) for x in p.name.split(".") if x.isdigit()),
            reverse=True,
        )
        if versions:
            return str(versions[0] / "claude.exe")
    raise RuntimeError("Could not find claude.exe. Install Claude Code or add it to PATH.")


class AuthError(RuntimeError):
    """A Claude CLI call failed authentication (HTTP 401). Unlike a transient
    error this won't self-heal on retry — the subscription token is expired or
    revoked and needs an interactive `claude` → /login to refresh."""


def _looks_like_auth_failure(*chunks: str) -> bool:
    blob = "\n".join(c for c in chunks if c).lower()
    return ("401" in blob and "auth" in blob) or "invalid authentication" in blob \
        or "failed to authenticate" in blob


def _looks_like_model_unavailable(*chunks: str) -> bool:
    """The CLI rejected the requested model outright (pulled from the
    subscription, no access, bad ID) — as opposed to a transient failure.
    Heuristic; call_claude retries on the fallback for any non-auth error
    anyway, this only decides whether to stop trying the preferred model
    for the rest of the process."""
    blob = "\n".join(c for c in chunks if c).lower()
    return ("not_found" in blob or "404" in blob
            or "does not support this model" in blob   # CLI too old for the model
            or ("model" in blob and any(s in blob for s in (
                "not available", "no access", "does not exist",
                "invalid", "unknown", "not supported"))))


def _clear_auth_sentinel() -> None:
    """A successful call proves auth is healthy — drop any stale alert flag so
    the dedupe resets for next time."""
    try:
        AUTH_ALERT_SENTINEL.unlink(missing_ok=True)
    except OSError:
        pass


# Demoted to CLAUDE_FALLBACK_MODEL once the CLI rejects the preferred model,
# so later calls in the same process skip the doomed first attempt. Weekend
# slots are one call per process, so each slot re-probes the preferred model —
# exactly what we want when Fable's availability changes between weekends.
_active_model = CLAUDE_MODEL


def _run_claude(prompt: str, model: str, allow_web: bool) -> "subprocess.CompletedProcess[str]":
    exe = find_claude_exe()
    cmd = [exe, "-p", "--model", model]
    # --tools pins the built-in toolset to exactly what research needs.
    # Without it, `claude -p` exposes the full tool list (Task/Agent, Read,
    # Bash, ...) and honors the user-level ~/.claude/CLAUDE.md — whose
    # delegation policy made each weekend slot spawn 2-4 web-research
    # subagents (~5x the token burn of researching inline).
    if allow_web:
        cmd += ["--tools", "WebSearch,WebFetch",
                "--allowedTools", "WebSearch,WebFetch"]
    else:
        cmd += ["--tools", ""]
    child_env = os.environ.copy()
    child_env.pop("ANTHROPIC_API_KEY", None)
    return subprocess.run(
        cmd,
        input=prompt,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=CLAUDE_TIMEOUT_SEC,
        env=child_env,
    )


def call_claude(prompt: str, allow_web: bool = True) -> str:
    """Run prompt through `claude -p`. Prompt goes via stdin to dodge the
    8191-char Windows command-line limit.

    Tries CLAUDE_MODEL first and falls back to CLAUDE_FALLBACK_MODEL on any
    non-auth failure, so unattended slots still complete on weekends when the
    preferred model isn't available on the subscription.

    Strips ANTHROPIC_API_KEY from just the subprocess env so the CLI falls
    back to Claude Code subscription auth (no API credits used). The parent
    shell keeps the key for whatever else needs it."""
    global _active_model
    model = _active_model
    result = _run_claude(prompt, model, allow_web)

    if result.returncode != 0 and model != CLAUDE_FALLBACK_MODEL:
        if _looks_like_auth_failure(result.stdout, result.stderr):
            pass  # fall through — a model switch won't fix a dead token
        else:
            # Surface why the preferred model failed — the CLI often reports
            # the reason on stdout, and a bare exit code hid a stale-CLI
            # version error for months.
            reason = " | ".join(
                s.strip() for s in (result.stderr, result.stdout) if s and s.strip())
            if reason:
                print(f"[{_ts()}] {model} error: {reason[:500]}")
            if _looks_like_model_unavailable(result.stdout, result.stderr):
                # Preferred model is gone — stop probing it for this process.
                _active_model = CLAUDE_FALLBACK_MODEL
                print(f"[{_ts()}] Model {model} unavailable — using "
                      f"{CLAUDE_FALLBACK_MODEL} for the rest of this run.")
            else:
                print(f"[{_ts()}] {model} call failed (exit "
                      f"{result.returncode}) — retrying once on "
                      f"{CLAUDE_FALLBACK_MODEL}.")
            model = CLAUDE_FALLBACK_MODEL
            result = _run_claude(prompt, model, allow_web)

    if result.returncode != 0:
        detail = (f"model: {model}\n"
                  f"stdout:\n{result.stdout}\n"
                  f"stderr:\n{result.stderr}")
        if _looks_like_auth_failure(result.stdout, result.stderr):
            raise AuthError(
                "Claude CLI authentication failed (HTTP 401) — the subscription "
                "token is expired or revoked. Run `claude` then /login to refresh.\n"
                + detail)
        raise RuntimeError(f"claude -p exited {result.returncode}\n" + detail)
    _clear_auth_sentinel()   # success ⇒ auth is healthy
    return result.stdout.strip()


# ── Alerting & auth pre-flight ──────────────────────────────────────────────

def _push_ntfy(title: str, message: str) -> None:
    if not NOTIFY_NTFY_TOPIC:
        return
    url = (NOTIFY_NTFY_TOPIC if NOTIFY_NTFY_TOPIC.startswith("http")
           else f"https://ntfy.sh/{NOTIFY_NTFY_TOPIC}")
    try:
        req = urllib.request.Request(
            url, data=message.encode("utf-8"),
            headers={"Title": title, "Priority": "high", "Tags": "warning"})
        urllib.request.urlopen(req, timeout=15)
        print(f"[{_ts()}] Alert pushed via ntfy.")
    except Exception as e:
        print(f"[{_ts()}] ntfy push failed: {e}")


def _push_webhook(title: str, message: str) -> None:
    if not NOTIFY_WEBHOOK_URL:
        return
    text = f"{title}: {message}"
    # Slack reads {"text"}, Discord reads {"content"} — send both; each ignores the other.
    payload = json.dumps({"text": text, "content": text}).encode("utf-8")
    try:
        req = urllib.request.Request(
            NOTIFY_WEBHOOK_URL, data=payload,
            headers={"Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15)
        print(f"[{_ts()}] Alert pushed via webhook.")
    except Exception as e:
        print(f"[{_ts()}] webhook push failed: {e}")


def _desktop_toast(title: str, message: str) -> None:
    """Best-effort Windows balloon — handy for the Friday pre-flight when you're
    likely at the machine. Non-blocking; silently no-ops if it can't render."""
    if os.name != "nt":
        return
    t, m = title.replace("'", "''"), message.replace("'", "''")
    ps = (
        "[reflection.assembly]::loadwithpartialname('System.Windows.Forms')|Out-Null;"
        "$n=New-Object System.Windows.Forms.NotifyIcon;"
        "$n.Icon=[System.Drawing.SystemIcons]::Warning;$n.Visible=$true;"
        f"$n.ShowBalloonTip(20000,'{t}','{m}',"
        "[System.Windows.Forms.ToolTipIcon]::Warning);Start-Sleep -Seconds 6;$n.Dispose()"
    )
    try:
        subprocess.Popen(
            ["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        pass


def notify(title: str, message: str, *, dedupe: bool = False) -> None:
    """Best-effort alert across every configured channel. Never raises — a
    failed alert must not take down the run. With dedupe=True it fires at most
    once per cycle (sentinel-guarded), so the ~16 weekend slots don't each push;
    the sentinel clears on the next successful Claude call."""
    print(f"[{_ts()}] ALERT: {title} — {message}")
    if dedupe:
        if AUTH_ALERT_SENTINEL.exists():
            print(f"[{_ts()}] (already alerted this cycle — suppressing push.)")
            return
        try:
            AUTH_ALERT_SENTINEL.parent.mkdir(parents=True, exist_ok=True)
            AUTH_ALERT_SENTINEL.write_text(
                f"{_ts()}  {title} — {message}\n", encoding="utf-8")
        except OSError:
            pass
    _push_ntfy(title, message)
    _push_webhook(title, message)
    _desktop_toast(title, message)


def _read_token_expiry() -> tuple[datetime | None, float | None]:
    """Best-effort (expiry_datetime, days_remaining) from the stored OAuth
    creds, or (None, None). Reads ONLY the timestamp — never token material.
    Caveat: this is whatever Claude Code persists as `expiresAt`; if that
    tracks the short-lived access token it reads near-future every time, so
    treat the live check in run_preflight as the authoritative signal."""
    try:
        data = json.loads(CREDENTIALS_PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, None
    oauth = data.get("claudeAiOauth", data) if isinstance(data, dict) else {}
    exp = oauth.get("expiresAt") or oauth.get("expires_at")
    if not isinstance(exp, (int, float)):
        return None, None
    ts = exp / 1000 if exp > 1e11 else exp     # ms vs s epoch
    try:
        when = datetime.fromtimestamp(ts, ET)
    except (OverflowError, OSError, ValueError):
        return None, None
    return when, (when - datetime.now(ET)).total_seconds() / 86400


def token_expiry() -> tuple[date | None, int | None]:
    """Parse CLAUDE_CODE_OAUTH_TOKEN_EXPIRES (YYYY-MM-DD) → (date, days_left), or
    (None, None) if unset/malformed. This is the recorded expiry of the opaque
    long-lived setup-token, not anything read from the credential store."""
    raw = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN_EXPIRES", "").strip()
    if not raw:
        return None, None
    try:
        d = date.fromisoformat(raw)
    except ValueError:
        return None, None
    return d, (d - datetime.now(ET).date()).days


def token_countdown_line() -> str:
    """One-line report footer for the long-lived auth token's countdown, or ""
    when no expiry is configured (so reports are unchanged without it)."""
    d, days = token_expiry()
    if d is None:
        return ""
    warn = (" ⚠ regenerate soon with `claude setup-token`"
            if days is not None and days <= TOKEN_WARN_DAYS else "")
    return f"_Auth token expires {d.isoformat()} ({days} day(s) left){warn}_\n"


def run_preflight(args) -> None:
    """Manual, on-demand auth check — handy right after `claude setup-token` to
    confirm the new long-lived token authenticates (key stripped, same model as
    the weekend run) and to print its recorded expiry. Not scheduled: the weekend
    run's in-run AuthError backstop and the assembly task's expiry countdown cover
    the unattended path. Exits 0 if healthy, 1 if it raised an alert."""
    # Logged purely as a breadcrumb. The stored `expiresAt` tracks the SHORT-LIVED
    # access token (reads only hours out and refreshes on every call), so it can't
    # forewarn the refresh-token expiry that actually forces a re-login — hence no
    # alert keys off it. Over time this line still shows the access token rolling.
    when, days = _read_token_expiry()
    if when is not None:
        print(f"[{_ts()}] Stored access-token expiresAt: {when.isoformat()} "
              f"({days:+.1f} day(s) from now; informational only).")
    else:
        print(f"[{_ts()}] Token expiry not readable — relying on the live check.")

    # The authoritative test: mirror the weekend worker exactly (key stripped,
    # same model) so a pass here means the weekend run will authenticate too.
    status, err = "ok", None
    try:
        call_claude("Reply with the single word: OK", allow_web=False)
        print(f"[{_ts()}] Live auth check passed — token is valid.")
    except AuthError as e:
        status, err = "dead", e
    except Exception as e:                       # exe missing, timeout, etc.
        status, err = "error", e

    if status == "dead":
        print(f"[{_ts()}] Live auth check FAILED (401).")
        notify("Thesis agent: re-login needed",
               "Subscription auth is DEAD (401). Run `claude` then /login before "
               "the weekend, or the run will produce no report.")
        sys.exit(1)
    if status == "error":
        print(f"[{_ts()}] Pre-flight inconclusive (non-auth error): {err}")
        sys.exit(1)

    # Long-lived token countdown. Unlike the access-token field above this is a
    # real ~1-year expiry, so warning off it is meaningful — regenerate before
    # it lapses and the weekend run loses its fallback auth.
    exp_date, days_left = token_expiry()
    if exp_date is not None:
        print(f"[{_ts()}] Long-lived auth token expires {exp_date.isoformat()} "
              f"({days_left} day(s) left).")
        if days_left is not None and days_left <= TOKEN_WARN_DAYS:
            notify("Thesis agent: auth token expiring",
                   f"The long-lived token expires in {days_left} day(s) "
                   f"({exp_date.isoformat()}). Regenerate with `claude setup-token` "
                   "and update CLAUDE_CODE_OAUTH_TOKEN(_EXPIRES) in .env.")
            sys.exit(1)
    else:
        print(f"[{_ts()}] No CLAUDE_CODE_OAUTH_TOKEN_EXPIRES set — skipping token countdown.")
    print(f"[{_ts()}] Pre-flight OK — token authenticates.")
    sys.exit(0)


# ── Theses parsing ──────────────────────────────────────────────────────────

# A `## Thesis:` heading may be followed by an optional yaml control block giving
# the thesis a STABLE identity (`id`) plus `aliases` — history keys it was tracked
# under before it was renamed. Continuity and the catalyst resolutions all
# resolve through those keys instead of the title slug, so a thesis can
# be renamed or reframed without orphaning its history. An optional trailing
# `### Amendments` list records why the framing changed. Both are stripped from the
# body so only the investor's actual framing reaches the prompts; a file with
# neither parses to defaults and behaves exactly as it did before the schema.

THESIS_HEADING_RE = re.compile(r"^##\s*Thesis:\s*(.+?)\s*$", re.IGNORECASE | re.MULTILINE)
CONTROL_BLOCK_RE = re.compile(r"\A\s*```yaml\s*\n(.*?)\n```[ \t]*\n?", re.DOTALL)
AMENDMENTS_RE = re.compile(r"^###[ \t]*Amendments[ \t]*$\n(.*?)(?=^#{1,3}[ \t]|\Z)",
                           re.MULTILINE | re.DOTALL | re.IGNORECASE)
AMENDMENT_ITEM_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[ \t]*(?:\(v(\d+)\))?[ \t]*[:\-\u2014]?[ \t]*(.*)$")
AMENDMENT_BULLET_RE = re.compile(r"^[ \t]*[-*][ \t]+")

THESIS_STATUSES = {"active", "watch", "retired"}
THESIS_MODES = {"standard", "residual"}
CONTROL_DEFAULTS = {"id": None, "aliases": [], "status": "active", "mode": "standard",
                    "version": 1, "spent": [], "retired_on": None, "retired_note": None}


def _str_list(value) -> list[str]:
    """Coerce a control-block scalar or sequence into a clean list of strings."""
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [str(v).strip() for v in value if str(v).strip()]


def _parse_amendments(region: str) -> list[dict]:
    """Parse an `### Amendments` region into [{date, version, text}], newest
    first. Bullets may wrap across lines; continuations fold into the bullet
    above them. A bullet that does not lead with a date is kept as free text."""
    raws: list[str] = []
    for line in region.splitlines():
        if AMENDMENT_BULLET_RE.match(line):
            raws.append(AMENDMENT_BULLET_RE.sub("", line).strip())
        elif raws and line.strip():
            raws[-1] += " " + line.strip()
    out = []
    for raw in raws:
        m = AMENDMENT_ITEM_RE.match(raw)
        if m:
            out.append({"date": m.group(1),
                        "version": int(m.group(2)) if m.group(2) else None,
                        "text": m.group(3).strip()})
        else:
            out.append({"date": "", "version": None, "text": raw})
    out.sort(key=lambda a: a["date"], reverse=True)
    return out


def parse_thesis_control(body: str, modes: set[str] = THESIS_MODES,
                         ) -> tuple[dict, str, list[dict]]:
    """Split a raw thesis body into (control, clean_body, amendments).

    `control` always carries every key (defaults when the block is absent),
    `clean_body` is the framing with the control block and amendments removed,
    and `amendments` is the parsed change log. Malformed control values are
    warned about and coerced, never fatal — a bad edit to theses.md must not
    take down an unattended weekend run."""
    control = {k: (list(v) if isinstance(v, list) else v)
               for k, v in CONTROL_DEFAULTS.items()}
    raw: dict = {}

    m = CONTROL_BLOCK_RE.match(body)
    if m:
        loaded = None
        try:
            loaded = yaml.safe_load(m.group(1))
        except yaml.YAMLError as e:
            print(f"[{_ts()}] Warning: unparseable thesis control block ({e}) — "
                  "using defaults and leaving the block in the body.")
        if isinstance(loaded, dict) and (set(loaded) & set(CONTROL_DEFAULTS)):
            raw = loaded
            body = body[m.end():]
        elif loaded is not None:
            print(f"[{_ts()}] Warning: leading yaml block has no known thesis control "
                  "keys — leaving it in the body.")

    unknown = sorted(set(raw) - set(CONTROL_DEFAULTS))
    if unknown:
        print(f"[{_ts()}] Warning: unknown thesis control key(s) {unknown} — ignored.")

    if raw.get("id"):
        control["id"] = thesis_key(str(raw["id"]))
    control["aliases"] = _str_list(raw.get("aliases"))
    control["spent"] = [t.upper() for t in _str_list(raw.get("spent"))]

    status = str(raw.get("status", CONTROL_DEFAULTS["status"])).strip().lower()
    if status not in THESIS_STATUSES:
        print(f"[{_ts()}] Warning: unknown thesis status {status!r} — treating as active.")
        status = "active"
    control["status"] = status

    mode = str(raw.get("mode", CONTROL_DEFAULTS["mode"])).strip().lower()
    if mode not in modes:
        print(f"[{_ts()}] Warning: unknown thesis mode {mode!r} — treating as standard.")
        mode = "standard"
    control["mode"] = mode

    try:
        control["version"] = max(1, int(raw.get("version", 1)))
    except (TypeError, ValueError):
        print(f"[{_ts()}] Warning: non-integer thesis version "
              f"{raw.get('version')!r} — using 1.")

    for key in ("retired_on", "retired_note"):
        if raw.get(key):
            control[key] = str(raw[key]).strip()

    amendments: list[dict] = []
    am = AMENDMENTS_RE.search(body)
    if am:
        amendments = _parse_amendments(am.group(1))
        body = body[: am.start()] + body[am.end():]

    return control, body.strip(), amendments


SECTION_HEADING_RE = re.compile(r"^##\s*(Thesis|Topic):\s*(.+?)\s*$",
                                re.IGNORECASE | re.MULTILINE)
TOPIC_STATUSES = {"active", "retired"}
TOPIC_MODES = {"standard", "listings"}


def parse_topic_control(body: str, title: str = "") -> dict:
    """Identity/lifecycle for a `## Topic:` block. Reuses the thesis control
    parser (same id/aliases/status semantics); only those three fields matter,
    plus `mode` (standard | listings), which picks the prompt and layout.
    `status: watch` has no meaning for a topic (every active topic already gets
    one lightweight call), so it is treated as active with a warning."""
    control, clean_body, _ = parse_thesis_control(body, TOPIC_MODES)
    status = control["status"]
    if status not in TOPIC_STATUSES:
        print(f"[{_ts()}] Warning: topic {title!r} has status {status!r} — "
              "topics are only active or retired; treating as active.")
        status = "active"
    return {"id": control["id"], "aliases": control["aliases"], "status": status,
            "mode": control["mode"],
            "retired_on": control["retired_on"], "retired_note": control["retired_note"],
            "body": clean_body}


def parse_research_file(path: Path) -> tuple[str, list[dict], list[dict]]:
    """Parse the input file into (strategy_preamble, theses, topics). The file is
    split on BOTH `## Thesis:` and `## Topic:` headings, so a topic can sit
    anywhere after the preamble without leaking into the thesis above it (or the
    reverse). The preamble is everything before the first heading of either kind."""
    text = path.read_text(encoding="utf-8")
    matches = list(SECTION_HEADING_RE.finditer(text))
    if not matches:
        raise ValueError(
            f"No '## Thesis:' or '## Topic:' headings found in {path}. "
            "See theses.example.md for the expected format."
        )
    preamble = text[: matches[0].start()].strip()
    theses, topics = [], []
    for i, m in enumerate(matches):
        kind, title = m.group(1).lower(), m.group(2).strip()
        body_end = matches[i + 1].start() if i + 1 < len(matches) else len(text)
        raw_body = text[m.end():body_end].strip()
        if kind == "topic":
            topic = parse_topic_control(raw_body, title)
            topic["id"] = topic["id"] or thesis_key(title)
            topic["title"] = title
            topics.append(topic)
            continue
        control, body, amendments = parse_thesis_control(raw_body)
        thesis = dict(control)
        thesis["id"] = control["id"] or thesis_key(title)
        thesis["title"] = title
        thesis["body"] = body
        thesis["amendments"] = amendments
        theses.append(thesis)
    return preamble, theses, topics


def parse_theses(path: Path) -> tuple[str, list[dict]]:
    """Parse a theses Markdown file into (strategy_preamble, [thesis, ...]).
    Thin wrapper over parse_research_file that drops topics; topic sections are
    still excluded from every thesis body and from the preamble."""
    preamble, theses, _ = parse_research_file(path)
    return preamble, theses


def _alpaca_invalid_symbol(error_text: str, symbols: list[str]) -> str | None:
    """Extract the symbol Alpaca rejected from an 'invalid symbol: X' error,
    but only if it's actually one we asked for (guards against misparsing)."""
    m = re.search(r"invalid symbol:?\s*([A-Za-z0-9.\-]+)", error_text, re.IGNORECASE)
    if m and m.group(1).upper() in symbols:
        return m.group(1).upper()
    return None


def _week_change(price, close_5d_ago) -> float | None:
    """Fractional move over the last five trading days, or None when there is
    not enough history (or a zero base) to compute one."""
    try:
        if close_5d_ago in (None, 0):
            return None
        change = float(price) / float(close_5d_ago) - 1.0
    except (TypeError, ValueError):
        return None
    return round(change, 4) if change == change else None


RECENT_CLOSES = 7   # daily closes kept per ticker: a trading week plus its base


def _fetch_alpaca_52w(tickers: list[str]) -> dict:
    """Pull ~1Y of daily bars from Alpaca for all tickers in one batched
    request. Returns {ticker: {price, low_52w, high_52w, chg_1w, source}} for
    tickers that came back with data."""
    out: dict[str, dict] = {}
    if not (ALPACA_KEY and ALPACA_SECRET):
        print("  Alpaca credentials not set (ALPACA_API_KEY / ALPACA_API_SECRET, "
              "via env or .env) — using yfinance for all tickers")
        return out
    try:
        from alpaca.data.historical import StockHistoricalDataClient
        from alpaca.data.requests import StockBarsRequest
        from alpaca.data.timeframe import TimeFrame
        from alpaca.data.enums import DataFeed
    except ImportError:
        print("alpaca-py not installed — skipping Alpaca, using yfinance for everything")
        return out

    client = StockHistoricalDataClient(ALPACA_KEY, ALPACA_SECRET)
    end = datetime.now(ET)
    # 380 calendar days buffers around weekends/holidays to guarantee 252 trading days.
    start = end - timedelta(days=380)
    feed = DataFeed.SIP if ALPACA_FEED == "sip" else DataFeed.IEX

    # One non-US symbol (e.g. SAAB-B.ST) makes Alpaca reject the ENTIRE batched
    # request, which would silently push every US ticker onto yfinance and invite
    # rate limiting. Alpaca names the offender in the error — drop it and retry
    # so the rest of the batch still gets served.
    symbols = list(tickers)
    bars = None
    while symbols:
        try:
            request = StockBarsRequest(
                symbol_or_symbols=symbols,
                timeframe=TimeFrame.Day,
                start=start,
                end=end,
                feed=feed,
            )
            bars = client.get_stock_bars(request)
            break
        except Exception as e:
            bad = _alpaca_invalid_symbol(str(e), symbols)
            if bad:
                print(f"  Alpaca rejected {bad} — retrying batch without it")
                symbols.remove(bad)
                continue
            print(f"Alpaca fetch failed: {e} — falling back to yfinance for all tickers")
            return out
    if bars is None:
        return out

    for symbol in symbols:
        bar_list = bars.data.get(symbol, [])
        if not bar_list:
            continue
        # Trim to last 252 trading days for a true rolling 52-week window.
        recent = bar_list[-252:]
        price = recent[-1].close
        high_52w = max(b.high for b in recent)
        low_52w = min(b.low for b in recent)
        out[symbol] = {
            "price": round(price, 4),
            "low_52w": round(low_52w, 4),
            "high_52w": round(high_52w, 4),
            "chg_1w": _week_change(price, recent[-6].close if len(recent) > 5 else None),
            "closes": {b.timestamp.astimezone(ET).date().isoformat(): round(b.close, 4)
                       for b in recent[-RECENT_CLOSES:]},
            "source": f"alpaca-{ALPACA_FEED}",
        }
    return out


YF_ATTEMPTS = 3          # per-ticker tries before recording an error
YF_BACKOFF_BASE_SEC = 2  # sleeps 2s, then 4s between retries


def _yf_history_1y(ticker: str):
    """Fetch ~1y of daily bars from yfinance with retry + backoff. Yahoo
    intermittently rate-limits or returns empty frames; a couple of spaced
    retries recovers most of those. Returns (history_df_or_None, error_or_None)."""
    last_err = None
    for attempt in range(YF_ATTEMPTS):
        try:
            hist = yf.Ticker(ticker).history(period="1y")
            # Yahoo adds a row with no close for a session still in progress.
            hist = hist.dropna(subset=["Close"]) if not hist.empty else hist
            if not hist.empty:
                return hist, None
            last_err = "no data (delisted, OTC, or invalid?)"
        except Exception as e:
            last_err = str(e)
        if attempt < YF_ATTEMPTS - 1:
            time.sleep(YF_BACKOFF_BASE_SEC * (attempt + 1))
    return None, last_err


def _fetch_yfinance_52w(tickers: list[str]) -> dict:
    """yfinance fallback. Slower (one request per ticker) but covers OTC,
    foreign, and anything Alpaca rejects."""
    out: dict[str, dict] = {}
    for ticker in tickers:
        hist, err = _yf_history_1y(ticker)
        if hist is None:
            out[ticker] = {"error": err}
            continue
        price = hist["Close"].iloc[-1]
        high_52w = hist["High"].max()
        low_52w = hist["Low"].min()
        out[ticker] = {
            "price": round(float(price), 4),
            "low_52w": round(float(low_52w), 4),
            "high_52w": round(float(high_52w), 4),
            "chg_1w": _week_change(price, hist["Close"].iloc[-6] if len(hist) > 5 else None),
            "closes": {ts.date().isoformat(): round(float(c), 4)
                       for ts, c in hist["Close"].iloc[-RECENT_CLOSES:].items()},
            "source": "yfinance",
        }
    failed = sorted(t for t, info in out.items() if "error" in info)
    if failed:
        print(f"  yfinance returned no usable data for: {', '.join(failed)}")
    return out


def enrich_tickers(tickers: list[str]) -> dict:
    """Enrich each ticker with live price + 52-week high/low. Alpaca primary,
    yfinance fallback for anything Alpaca didn't return."""
    if not tickers:
        return {}
    unique = sorted(set(t.strip().upper() for t in tickers if t and t.strip()))
    print(f"  Enriching {len(unique)} tickers: {', '.join(unique)}")
    data = _fetch_alpaca_52w(unique)
    missing = [t for t in unique if t not in data]
    if missing:
        print(f"  Falling back to yfinance for: {', '.join(missing)}")
        data.update(_fetch_yfinance_52w(missing))
    return data


def _is_priced(info: dict | None) -> bool:
    """True only if enrichment carries a usable, finite price. Filters out error
    entries and NaN prices (yfinance occasionally returns NaN for some listings)."""
    if not info or "error" in info:
        return False
    price = info.get("price")
    return isinstance(price, (int, float)) and price == price  # NaN != NaN


# ── Ticker extraction & rendering ───────────────────────────────────────────

YAML_BLOCK_RE = re.compile(r"```yaml\s*\n(.*?)\n```", re.DOTALL)
# US-style symbols start with a letter. Many Asian ones start with a digit
# (6324.T, 300124.SZ), and those need an exchange suffix to count, so dates and
# plain numbers are never mistaken for tickers.
TICKER_RE = re.compile(r"^(?:[A-Z][A-Z0-9.\-]{0,9}|\d[A-Z0-9]{0,5}\.[A-Z]{1,3})$")
SUGGESTION_HEADING_RE = re.compile(r"^###\s*(Thesis|Topic):\s*(.+?)\s*$",
                                   re.IGNORECASE | re.MULTILINE)


def extract_tickers_from_response(response: str) -> list[str]:
    """Pull every ticker symbol out of every yaml block in the response.
    Tolerates dict-of-lists ({upside: [...], downside: [...]}) and flat lists.
    Never run this on a research-suggestions response: its paste-ready
    theses.md entries carry their own yaml control blocks (id/status), whose
    words would be misread as tickers."""
    found: list[str] = []
    for m in YAML_BLOCK_RE.finditer(response):
        try:
            data = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            continue
        for ticker in _walk_strings(data):
            t = ticker.strip().upper()
            if t and TICKER_RE.match(t):
                found.append(t)
    return found


def parse_scan_suggestions(response: str) -> list[dict]:
    """Parse a research-suggestions response into [{title, kind}], one per
    '### Thesis:' / '### Topic:' heading (kind is "thesis" or "topic"). Only
    three-hash headings count, so the paste-ready `## Thesis:` entry nested in
    each suggestion's markdown block is never mistaken for a suggestion."""
    return [{"title": m.group(2).strip(), "kind": m.group(1).lower()}
            for m in SUGGESTION_HEADING_RE.finditer(response)]


def _walk_strings(node):
    """Yield every string leaf in an arbitrary nested dict/list structure."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, dict):
        for v in node.values():
            yield from _walk_strings(v)
    elif isinstance(node, list):
        for v in node:
            yield from _walk_strings(v)


NAMES_SECTION_RE = re.compile(
    r"^###[ \t]*(Indexes|Stocks|Notes)\b[^\n]*\n(.*?)(?=^###[ \t]|\Z)",
    re.DOTALL | re.MULTILINE | re.IGNORECASE)
NOTE_LINE_RE = re.compile(
    r"^[ \t]*(?:[-*][ \t]+)?\*\*[ \t]*([^*:]+?)[ \t]*:?[ \t]*\*\*[ \t]*:?[ \t]*(.*)$")


def _watch_rows(section_body: str) -> list[tuple[str, str]]:
    """(side, ticker) pairs from the yaml block of an Indexes/Stocks section."""
    rows: list[tuple[str, str]] = []
    for m in YAML_BLOCK_RE.finditer(section_body):
        try:
            data = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            continue
        if not isinstance(data, dict):
            continue
        for key, val in data.items():
            label = str(key).lower()
            side = "up" if label.startswith("up") else "down" if label.startswith("down") else label
            for t in (val if isinstance(val, list) else [val]):
                if isinstance(t, str) and t.strip():
                    rows.append((side, t.strip().upper()))
    return rows


def _fmt_change(value) -> str:
    if isinstance(value, (int, float)) and value == value:
        return f"{value * 100:+.1f}%"
    return "—"


# Trading currency by exchange suffix, so a yen price is never shown as dollars.
SUFFIX_CURRENCY = {
    "T": "JPY", "HK": "HKD", "SS": "CNY", "SZ": "CNY", "KS": "KRW", "KQ": "KRW",
    "TW": "TWD", "TWO": "TWD", "NS": "INR", "BO": "INR", "SI": "SGD", "AX": "AUD",
    "TO": "CAD", "V": "CAD", "NE": "CAD", "CN": "CAD", "L": "GBp", "SW": "CHF",
    "CO": "DKK", "ST": "SEK", "OL": "NOK", "DE": "EUR", "F": "EUR", "PA": "EUR",
    "AS": "EUR", "BR": "EUR", "MI": "EUR", "MC": "EUR", "HE": "EUR", "LS": "EUR",
    "VI": "EUR", "IR": "EUR",
}


def _fmt_price(ticker: str, price: float) -> str:
    """'$38.49' for a US symbol, '5,980.00 JPY' for a foreign listing."""
    _, dot, suffix = ticker.rpartition(".")
    if not dot or len(suffix) == 1 and suffix not in SUFFIX_CURRENCY:   # BRK.B
        return f"${price:,.2f}"
    return f"{price:,.2f} {SUFFIX_CURRENCY.get(suffix, '(local currency)')}"


# "NVO was about +3.5% to $40.99 on 12-18": a ticker, a percentage move, then
# the price it moved to, all in one sentence with a single percentage.
# Deliberately narrow, so list prices, analyst targets and revenue figures don't
# trigger it. The ticker itself is matched per priced name in check_price_claims.
PRICE_CLAIM_TAIL = (
    r"(?![\w.\-])(?P<gap>(?:(?!\.\s)[^$;|\n%]){0,60}?\d%(?:(?!\.\s)[^$;|\n%]){0,30}?)"
    r"\bto \$(?P<price>\d[\d,]*(?:\.\d+)?)(?![\d%/]|[.,]\d|\s?(?:[BMKT]|bn|billion|million)\b)"
    r"(?P<after>[^;|\n]{0,25})")
CLAIM_DATE_RE = re.compile(
    r"\bon (?:\d{4}-)?(?:(\d{2})-(\d{2})|"
    r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\.? (\d{1,2}))\b")
MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()
PRICE_CLAIM_TOLERANCE = 0.03


def check_price_claims(text: str, enrichment: dict) -> list[str]:
    """Warnings for prices the prose states that disagree with market data. A
    claim with a date is held to that day's close; one without a date only has
    to be near some recent close."""
    warnings: list[str] = []
    claims = [(t, m) for t in enrichment if _fmt_price(t, 1).startswith("$")
              for m in re.finditer(r"(?<![\w.\-])" + re.escape(t) + PRICE_CLAIM_TAIL, text)]
    for ticker, m in claims:
        closes = enrichment[ticker].get("closes") or {}
        # Another priced name in between means the price belongs to that one.
        named = set(re.findall(r"[A-Z][A-Z0-9.\-]*", m["gap"])) & set(enrichment)
        if not closes or named or re.search(r"target|revenue|EPS", m["gap"], re.IGNORECASE):
            continue
        claimed = float(m["price"].replace(",", ""))
        day = CLAIM_DATE_RE.search(m["after"]) or CLAIM_DATE_RE.search(m["gap"])
        if day:
            mm, dd = (day[1], day[2]) if day[1] else (
                f"{MONTHS.index(day[3]) + 1:02d}", f"{int(day[4]):02d}")
            closes = {d: c for d, c in closes.items() if d[5:] == f"{mm}-{dd}"}
            if not closes:      # not a session we hold data for
                continue
        when, actual = min(closes.items(), key=lambda kv: abs(kv[1] - claimed))
        # Under half or over double is some other dollar figure, not the share price.
        if not 0.5 < claimed / actual < 2:
            continue
        if abs(claimed / actual - 1) > PRICE_CLAIM_TOLERANCE:
            warnings.append(
                f"> ⚠ **Price check:** the text puts {ticker} at {_fmt_price(ticker, claimed)}, but "
                f"{'it closed' if day else 'the nearest recent close is'} "
                f"{_fmt_price(ticker, actual)} on {when}. Trust the table.")
    return list(dict.fromkeys(warnings))


def render_names_to_watch(analysis: str, enrichment: dict) -> str:
    """Collapse the model's Indexes + Stocks + Notes sections into one
    `### Names to watch` table (Ticker | Side | Price | 1w | Why): indexes
    first, then stocks, with each ticker's Notes line as its Why. Price and 1w
    come from enrichment; unpriced names show "—". Any price in the prose that
    disagrees with market data is flagged under the table. Text without any parseable
    ticker block (a watch-mode response, say) is returned untouched."""
    matches = list(NAMES_SECTION_RE.finditer(analysis))
    rows: list[tuple[str, str]] = []
    for kind in ("indexes", "stocks"):
        for m in matches:
            if m.group(1).lower() == kind:
                rows += _watch_rows(m.group(2))
    if not rows:
        return analysis
    notes: dict[str, str] = {}
    for m in matches:
        if m.group(1).lower() != "notes":
            continue
        for line in m.group(2).splitlines():
            nm = NOTE_LINE_RE.match(line)
            if nm:
                notes.setdefault(nm.group(1).strip().upper(), nm.group(2).strip())

    lines = ["### Names to watch", "",
             "| Ticker | Side | Price | 1w | Why |",
             "|--------|------|-------|----|-----|"]
    seen: set[tuple[str, str]] = set()
    for side, ticker in rows:
        if (ticker, side) in seen:
            continue
        seen.add((ticker, side))
        info = enrichment.get(ticker)
        price, week = (_fmt_price(ticker, info["price"]), _fmt_change(info.get("chg_1w"))) \
            if _is_priced(info) else ("—", "—")
        lines.append(f"| {ticker} | {side} | {price} | {week} | "
                     f"{_md_cell(notes.get(ticker, '')) or '—'} |")
    kept = NAMES_SECTION_RE.sub("", analysis).strip()
    table = "\n".join(lines)
    warnings = check_price_claims(kept, enrichment)
    if warnings:
        table += "\n\n" + "\n>\n".join(warnings)
    return f"{kept}\n\n{table}" if kept else table


# ── Prompt builders ─────────────────────────────────────────────────────────

def _catalyst_meta_spec(prior_context: str | None,
                        past_cats: list[dict] | None) -> tuple[str, str, str]:
    """The metadata contract shared by the analysis and watch prompts: the
    `direction` vocabulary and, when previously flagged catalysts have come due,
    the structured-verdict block plus its rule. Both prompts must state this
    identically — normalize_meta parses whichever one produced the response."""
    direction_values = ("up | down | flat (versus your prior conviction)"
                        if prior_context else "n/a")
    outcomes_block, outcomes_rule = "", ""
    if past_cats:
        listed = "; ".join(f"{c['date']} {c['what']}" for c in past_cats)
        outcomes_block = (
            "\ncatalyst_outcomes:       # one verdict per past-due catalyst from the continuity block\n"
            '  - {date: 2026-06-29, what: "the event as originally flagged", '
            'outcome: for, note: "one line on what actually happened"}'
        )
        outcomes_rule = (
            f"\n- `catalyst_outcomes` must contain exactly one entry per past-due catalyst "
            f"({listed}). `outcome` is exactly one of: for | against | mixed | pending. "
            "for/against = the event resolved in favor of / against the thesis; mixed = ambiguous; "
            "pending = postponed or hasn't actually happened yet — re-list pending events under "
            "`catalysts` with the new expected date."
        )
    return direction_values, outcomes_block, outcomes_rule


def build_analysis_prompt(strategy_preamble: str, thesis: dict, allow_web: bool,
                          prior_context: str | None = None,
                          past_cats: list[dict] | None = None) -> str:
    today = datetime.now(ET).strftime("%A, %B %d, %Y")
    web_instruction = (
        "Use WebSearch and WebFetch aggressively to ground your analysis in current "
        "news, filings, analyst notes, and price action from the last few weeks. "
        "Prefer primary sources (company filings, central bank statements, regulatory "
        "announcements) over commentary."
        if allow_web
        else "WebSearch is disabled for this run — work from your training knowledge "
             "and acknowledge any areas where current information would change the picture."
    )
    continuity = f"\n\n{prior_context}\n" if prior_context else ""
    since_section = (
        "### Since last week\n"
        "2-3 bullets, numbers and dates only: did the catalysts you flagged resolve "
        "(and how), did price action confirm or contradict the thesis, and what is the "
        "net effect on conviction. No narrative.\n\n"
        if prior_context else ""
    )
    direction_values, outcomes_block, outcomes_rule = _catalyst_meta_spec(
        prior_context, past_cats)

    # Residual mode: the investor thinks the headline trade is done but the
    # mechanism has not finished propagating. Re-pitching the names that already
    # worked is the failure mode here, so the prompt says so in as many words.
    residual_block = ""
    if thesis.get("mode") == "residual":
        spent = thesis.get("spent") or []
        spent_line = (
            f" The investor considers these names spent — their re-rating has already "
            f"happened, so do NOT put them forward again: {', '.join(spent)}."
            if spent else "")
        residual_block = (
            "\n\nRESIDUAL MODE — the investor believes the PRIMARY mispricing behind this "
            "thesis is largely priced in already. Do not re-argue the original trade and do "
            "not re-surface the names that already worked. What you are looking for this "
            "pass is whatever has NOT transmitted yet: second-order and adjacent exposure — "
            "suppliers, customers, input costs, competitors forced to respond, sectors that "
            "inherit the effect late, and names the mechanism has clearly reached where the "
            "market has not re-rated. For each name you do put forward, the Notes line must "
            "say why it has not moved yet." + spent_line +
            " A short list of genuinely un-re-rated names is worth far more than a padded "
            "one, and if the residual is empty, say that plainly instead of reaching."
        )

    return f"""You are an investment research analyst helping a sophisticated retail investor stress-test one of their investment theses. Today is {today}.

INVESTOR'S STRATEGY CONTEXT (use this to keep ticker suggestions aligned with how they actually invest):
{strategy_preamble or "(no strategy preamble provided)"}

THE THESIS UNDER REVIEW:
## Thesis: {thesis['title']}

{thesis['body']}{continuity}

YOUR JOB:
{web_instruction}{residual_block}

Stress-test this thesis. By definition the investor disagrees with the market, so expect more weight of evidence on the "against" side — that's fine; the goal is ammunition for both sides, kept brief. This report is skimmed, so no preamble and no padding.

OUTPUT FORMAT — follow exactly. Do not add a top-level header; the script wraps your output.

{since_section}### For
1-2 bullets, each at most 30 words: the single strongest argument(s) for the thesis. Be concrete — numbers, names, dates. If only one is genuinely strong, give one bullet; do not pad.

### Against
1-2 bullets, each at most 30 words: the strongest counter-arguments, not the easiest. Same standard; one bullet if only one is genuinely strong.

### Indexes
ETFs / index products that would have meaningful upside or downside if the thesis plays out. Keep it tight: 1-3 total. Use the `upside` and `downside` keys.

```yaml
upside: [TICKER1, TICKER2]
downside: [TICKER3]
```

### Stocks
Single names with concentrated exposure to the thesis outcome. Prefer ones with clear catalyst geometry (earnings dates, regulatory milestones). 2-5 total.

```yaml
upside: [TICKER4, TICKER5]
downside: [TICKER6]
```

### Notes
One line per ticker you listed above, at most 15 words each. Format: `**TICKER**: reason.`

Finally, end your output with a SINGLE fenced yaml metadata block — no heading, nothing after it. The script parses this, so keep it machine-clean:

```yaml
conviction: 3            # integer 1 (weak / would barely hold) to 5 (high conviction)
direction: {direction_values}
conviction_note: "one short line on your conviction and what moved it"
catalysts:
  - {{date: 2026-08-15, what: "what happens on/around then"}}{outcomes_block}
```

CRITICAL FORMATTING RULES:
- The Indexes/Stocks yaml blocks must use plain ASCII tickers (e.g. NVDA, SMH, TLRY). For non-US listings, use the full Yahoo-Finance-style symbol (e.g. TLRY.TO, SHOP.TO, ASML.AS).
- Do not put commentary inside the yaml blocks — only the ticker lists.
- If a side is empty (e.g. no clear downside indexes), use an empty list `[]`, do not omit the key.
- Only the Indexes/Stocks lists and the final metadata block use yaml. Do NOT output any portfolio, position sizing, scenario or trigger content.
- The metadata block must have an integer `conviction` and ISO-format (YYYY-MM-DD) `catalysts` dates.
- `catalysts` is forward-looking: upcoming events only — do not re-list catalysts that have already resolved.{outcomes_rule}
"""


def build_watch_prompt(strategy_preamble: str, thesis: dict, allow_web: bool,
                       prior_context: str | None = None,
                       past_cats: list[dict] | None = None) -> str:
    """Prompt for a thesis on WATCH: one cheap call, no ticker suggestions. The
    investor believes the primary mispricing is largely
    played out and wants a status check, not a work-up — so the honest answer
    "there is nothing left here, retire it" has to be an easy one to give."""
    today = datetime.now(ET).strftime("%A, %B %d, %Y")
    web_instruction = (
        "Use WebSearch to check what has actually happened since the prior take — "
        "news, filings, price action. Keep it focused; this is a status check."
        if allow_web
        else "WebSearch is disabled for this run — work from your training knowledge "
             "and flag where current information would change the picture."
    )
    continuity = f"\n\n{prior_context}\n" if prior_context else ""
    direction_values, outcomes_block, outcomes_rule = _catalyst_meta_spec(
        prior_context, past_cats)

    return f"""You are an investment research analyst helping a sophisticated retail investor keep an eye on a thesis they have moved to WATCH. Today is {today}.

A watched thesis is one whose primary mispricing the investor believes is largely played out. They are not looking for new names in it — they want to know whether anything has changed enough to bring it back, or whether it is finished. This is a short status check, NOT a full work-up.

INVESTOR'S STRATEGY CONTEXT:
{strategy_preamble or "(no strategy preamble provided)"}

THE THESIS UNDER WATCH:
## Thesis: {thesis['title']}

{thesis['body']}{continuity}

YOUR JOB:
{web_instruction}

OUTPUT FORMAT — follow exactly. Do not add a top-level header; the script wraps your output.

### Since last week
3-5 bullets on what actually changed: did flagged catalysts resolve (and how), did price action confirm or contradict the residual claim, is there anything new. Be specific — cite dates and numbers.

### Does this still deserve watching?
2-4 bullets. What residual claim is still live and not yet priced? What specifically would have to happen for this to be worth re-activating? If the answer is that nothing is left — the mispricing is closed and the story is over — say so plainly and recommend retirement. That is a useful answer, not a failure.

Finally, end your output with a SINGLE fenced yaml metadata block — no heading, nothing after it. The script parses this, so keep it machine-clean:

```yaml
conviction: 2            # integer 1 (weak / would barely hold) to 5 (high conviction)
direction: {direction_values}
conviction_note: "one short line on your conviction and what moved it"
catalysts:
  - {{date: 2026-08-15, what: "what happens on/around then"}}{outcomes_block}
```

CRITICAL FORMATTING RULES:
- Do NOT output an Indexes section, a Stocks section, or any ticker yaml list. No new names should be suggested for a watched thesis.
- The metadata block must have an integer `conviction` and ISO-format (YYYY-MM-DD) `catalysts` dates.
- `catalysts` is forward-looking: upcoming events only — do not re-list catalysts that have already resolved.{outcomes_rule}
"""


def warn_spent_suggestions(thesis: dict, tickers: list[str]) -> None:
    """Residual mode asks the analyst to leave the spent names alone. It stays
    guidance rather than a hard filter — the model may have a real reason to
    raise one again — so a reappearance is logged."""
    spent = {t.upper() for t in (thesis.get("spent") or [])}
    if not spent:
        return
    back = sorted(spent & {t.upper() for t in tickers})
    if back:
        print(f"[{_ts()}]   Note: {', '.join(back)} suggested again despite being "
              "listed spent — see the Notes for the stated reason.")


SCAN_PROMPT_SUGGESTION_LIMIT = 12  # most recent prior suggestions fed back for dedup


SUGGESTION_SNIPPET_CHARS = 300  # how much of each tracked thesis/topic body the prompt carries


def _snippet(body: str | None, limit: int = SUGGESTION_SNIPPET_CHARS) -> str:
    """Whitespace-collapsed first `limit` chars of a body, for prompt context."""
    text = " ".join((body or "").split())
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _tracked_lines(items: list[dict]) -> str:
    lines = []
    for it in items:
        snippet = _snippet(it.get("body"))
        lines.append(f"- {it.get('title', '')}" + (f" — {snippet}" if snippet else ""))
    return "\n".join(lines) or "(none)"


def build_suggestions_prompt(strategy_preamble: str, theses: list[dict], topics: list[dict],
                             allow_web: bool, prior_suggestions: list[dict] | None = None,
                             retired_theses: list[dict] | None = None) -> str:
    """Closing 'Research suggestions' pass: what is happening in the world that
    the investor plausibly cares about but is not tracking. `theses` and
    `topics` are the active ones (dicts with title + body)."""
    today = datetime.now(ET).strftime("%A, %B %d, %Y")
    # Retired ideas are not off-limits the way live ones are — the investor closed
    # them for a reason, so re-proposing one has to come with what changed since.
    retired_block = ""
    if retired_theses:
        listed = "\n".join(
            f"- {r.get('title', '')}"
            + (f" (retired {r['retired_on']})" if r.get("retired_on") else "")
            + (f" — {r['retired_note']}" if r.get("retired_note") else "")
            for r in retired_theses)
        retired_block = f"""

THESES THEY PREVIOUSLY HELD AND RETIRED (do not re-propose one unless something material has changed since it was closed — if you do, state explicitly what is different now):
{listed}"""
    prior_block = ""
    if prior_suggestions:
        recent = prior_suggestions[-SCAN_PROMPT_SUGGESTION_LIMIT:]
        listed = "\n".join(f"- {s.get('date', '?')}: {s.get('title', '')}" for s in recent)
        prior_block = f"""

IDEAS YOUR PREVIOUS SUGGESTION PASSES ALREADY OFFERED (the investor reviewed these and did not adopt them — do NOT re-suggest them or close variants; bring genuinely fresh angles):
{listed}"""
    web_instruction = (
        "Use WebSearch to scan recent news broadly — science, policy, technology, markets, "
        "local real estate, health research, wherever this investor's interests point — not "
        "just macro or market mispricing. Prefer primary sources and developments from the "
        "last few weeks."
        if allow_web
        else "WebSearch is disabled — work from your training knowledge, and flag that "
             "current news would refine the picks."
    )

    return f"""You are a research assistant for a sophisticated retail investor. They use this report to inform their OWN trading decisions, and they also follow a few non-market topics out of plain interest. Today is {today}.

INVESTOR'S STRATEGY CONTEXT:
{strategy_preamble or "(no strategy preamble provided)"}

THESES THEY ARE ALREADY TRACKING (do NOT re-suggest these or close variants):
{_tracked_lines(theses)}

TOPICS THEY ARE ALREADY FOLLOWING (same rule):
{_tracked_lines(topics)}{retired_block}{prior_block}

YOUR JOB:
{web_instruction}

Based on what they are keeping an eye on, surface 2-3 interesting developments happening in the world right now that they would plausibly care about but are NOT tracking. Stay adjacent to their interests; do not repeat anything above. Label each suggestion either:
- Thesis — it has a market or investment angle worth forming a view on.
- Topic — worth following, but there is no trade in it.
Two strong suggestions beat three weak ones; don't pad.

OUTPUT FORMAT — follow exactly:

## Research suggestions

### Thesis: <title>        (or  ### Topic: <title>)

**Why you'd care:** 1-2 sentences tying it to something they already track.

**Why now:** 1 sentence on the recent development.

Then a ready-to-paste entry for their theses.md file, in a fenced block that opens with FOUR backticks (the entry holds its own yaml fence) and is tagged markdown, in exactly this shape:

````markdown
## Thesis: <same title>

```yaml
id: short-kebab-case-id
status: active
version: 1
```

One paragraph: the claim, where you think consensus is off, and what would confirm or break it.
````

For a Topic suggestion, the entry starts `## Topic: <same title>`, its yaml block carries only `id` and `status: active` (no version), and the paragraph says what to watch for and what counts as meaningful versus noise.

CRITICAL FORMATTING RULES:
- The `###` suggestion heading must be exactly `### Thesis: ` or `### Topic: ` followed by the title; the nested entry uses `##` so the two are never confused.
- Do not add ticker lists, price targets or position sizing — this is research, not a trade recommendation.
"""


# ── History & catalyst tracking ─────────────────────────────────────────────
#
# Each report writes a structured sidecar (reports/{date}_research.json) capturing,
# per thesis: conviction (1-5) + direction, catalysts (plus structured verdicts on
# catalysts that came due) and its lifecycle (version, inception). This single
# store powers week-over-week continuity, the catalyst calendar and the catalyst
# resolutions section. Sidecars written by older versions of the tool carry extra
# per-thesis fields (mock-portfolio and performance data); nothing reads them.
# Theses are matched across weeks by a normalized title key.

# Structured verdicts on past-due catalysts (see build_analysis_prompt). Anything
# else the model emits is coerced to "unscored" rather than polluting the stats.
CATALYST_OUTCOMES = {"for", "against", "mixed", "pending"}


def thesis_key(title: str) -> str:
    """Normalize a thesis title into a stable key for week-over-week matching."""
    return re.sub(r"[^a-z0-9]+", "-", (title or "").lower()).strip("-")


def resolve_keys(thesis: dict) -> list[str]:
    """Every history key a thesis answers to, most-canonical first: its stable
    id, then any aliases (keys it was tracked under before a rename). Callers
    hand this to load_prior_state so renaming never orphans a track record."""
    keys = [thesis.get("id") or thesis_key(thesis.get("title", ""))]
    for alias in thesis.get("aliases") or []:
        k = thesis_key(alias)
        if k and k not in keys:
            keys.append(k)
    return [k for k in keys if k]


def build_alias_map(theses: list[dict]) -> dict[str, str]:
    """Map every historical key onto its thesis's canonical id, so the
    resolutions fold a renamed thesis's past records into one timeline instead
    of leaving them under a title that no longer appears in the report."""
    out: dict[str, str] = {}
    for t in theses:
        keys = resolve_keys(t)
        for k in keys:
            out[k] = keys[0]
    return out


def split_meta_block(response: str) -> tuple[dict | None, str]:
    """Find the ```yaml block carrying conviction metadata (the one with a
    'conviction' key), parse it, and strip it from the text. Returns
    (meta_or_None, cleaned_text). Run BEFORE ticker extraction/rendering so the
    metadata never pollutes ticker parsing or the visible report."""
    for m in YAML_BLOCK_RE.finditer(response):
        try:
            data = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            continue
        if isinstance(data, dict) and "conviction" in data:
            cleaned = (response[: m.start()] + response[m.end():]).strip()
            return data, cleaned
    return None, response


def normalize_meta(meta: dict | None) -> dict:
    """Coerce a raw meta block into a clean, JSON-safe record."""
    meta = meta or {}
    try:
        conv = int(meta.get("conviction"))
    except (TypeError, ValueError):
        conv = None
    cats = []
    for c in (meta.get("catalysts") or []):
        if isinstance(c, dict):
            cats.append({"date": str(c.get("date", "")), "what": str(c.get("what", ""))})
    outcomes = []
    for c in (meta.get("catalyst_outcomes") or []):
        if isinstance(c, dict):
            verdict = str(c.get("outcome", "")).strip().lower()
            outcomes.append({
                "date": str(c.get("date", "")),
                "what": str(c.get("what", "")),
                "outcome": verdict if verdict in CATALYST_OUTCOMES else "unscored",
                "note": str(c.get("note", "") or ""),
            })
    return {
        "conviction": conv,
        "direction": str(meta.get("direction", "n/a")).lower(),
        "conviction_note": str(meta.get("conviction_note", "") or ""),
        "catalysts": cats,
        "catalyst_outcomes": outcomes,
    }


def past_catalysts(rec: dict, today: str) -> list[dict]:
    """Prior-flagged catalysts whose date has come due (date <= today) — the ones
    the next analysis pass must deliver a structured verdict on."""
    out = []
    for c in (rec.get("catalysts") or []):
        d = str(c.get("date", ""))
        if d and d <= today:
            out.append({"date": d, "what": str(c.get("what", ""))})
    return out


def _to_int(value, default: int) -> int:
    """Lenient int coercion for values that arrive from yaml or old sidecars."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def amendments_since(thesis: dict, prior_version: int) -> list[dict]:
    """The amendments the prior week's take has not seen: those tagged with a
    version above it. Falls back to the newest entry when the log is not
    version-tagged — only ever called once a version bump is already detected."""
    ams = thesis.get("amendments") or []
    tagged = [a for a in ams if isinstance(a.get("version"), int)]
    if tagged:
        return [a for a in tagged if a["version"] > prior_version]
    return ams[:1]


def detect_amendment(thesis: dict, prior_rec: dict | None) -> dict | None:
    """A version bump since the prior week's record means the investor reframed
    the thesis. Returns {from, to, entries} or None. Sidecars written before the
    schema carry no version, so they read as v1 and never trigger a false bump."""
    if not prior_rec:
        return None
    prior_version = _to_int(prior_rec.get("version"), 1)
    version = _to_int(thesis.get("version"), 1)
    if version <= prior_version:
        return None
    return {"from": prior_version, "to": version,
            "entries": amendments_since(thesis, prior_version)}


def load_prior_state(keys: str | list[str], before_date: str) -> tuple[str, dict] | None:
    """Most recent sidecar (date < before_date) containing this thesis. `keys` is
    its id plus any aliases (see resolve_keys), so a renamed thesis still finds
    the history it accrued under its old title slug; within a single sidecar the
    earliest key listed wins. Returns (prior_report_date, thesis_record) or None."""
    if isinstance(keys, str):
        keys = [keys]
    dated = sorted(
        (p.name[:10], p) for p in REPORTS_DIR.glob("*_research.json")
        if len(p.name[:10]) == 10 and p.name[:10] < before_date
    )
    for d, p in reversed(dated):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        by_key = {rec["key"]: rec for rec in data.get("theses", []) if rec.get("key")}
        for k in keys:
            if k in by_key:
                return d, by_key[k]
    return None


def load_scan_suggestions(before_date: str) -> list[dict]:
    """Every past research suggestion from sidecars dated < before_date, oldest
    first, deduped by normalized title (the original suggestion wins). Older
    records may carry tickers/prices from the retired basket track record;
    they pass through untouched."""
    seen: set[str] = set()
    out: list[dict] = []
    for p in sorted(REPORTS_DIR.glob("*_research.json")):
        d = p.name[:10]
        if not (len(d) == 10 and d < before_date):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        for s in data.get("scan_suggestions", []):
            key = s.get("key") or thesis_key(s.get("title", ""))
            if key and key not in seen:
                seen.add(key)
                out.append({**s, "key": key, "date": s.get("date") or d})
    return out


def build_suggestion_records(suggestions: list[dict], report_date: str) -> list[dict]:
    """Sidecar records for this run's suggestions — what was offered and when,
    so later runs can avoid re-suggesting it."""
    return [{"key": thesis_key(s["title"]), "title": s["title"],
             "kind": s.get("kind", "thesis"), "date": report_date}
            for s in suggestions]


def build_prior_context(prior_date: str, rec: dict, today: str,
                       amendment: dict | None = None) -> str:
    """Compact continuity block injected into the analysis prompt. When
    `amendment` is set the investor has reframed the thesis since that prior
    take, so the block says so explicitly — otherwise the model would keep
    arguing a framing its own reader has already moved on from."""
    lines = [f"CONTINUITY — your prior take on this thesis (from {prior_date}):",
             f"- Prior conviction: {rec.get('conviction')}/5 — \"{rec.get('conviction_note') or ''}\""]
    cats = rec.get("catalysts") or []
    if cats:
        parts = []
        for c in cats:
            d, what = str(c.get("date", "")), c.get("what", "")
            tag = " (NOW PAST — assess what happened)" if d and d <= today else " (upcoming)"
            parts.append(f"{d} {what}{tag}".strip())
        lines.append("- Catalysts you flagged: " + "; ".join(parts))
    if amendment:
        lines.append("")
        lines.append(f"AMENDED SINCE THAT TAKE (v{amendment['from']} -> v{amendment['to']}) "
                     "— the investor rewrote this thesis:")
        for a in amendment["entries"]:
            stamp = f"{a['date']}: " if a.get("date") else ""
            lines.append(f"- {stamp}{a.get('text', '')}")
        lines.append(
            "The prior take above was written under the OLD framing. Assess the thesis "
            "AS IT NOW STANDS — do not relitigate the framing the investor has already "
            "dropped. In 'Since last week', say plainly what the reframe means for the "
            "prior take.")
        lines.append("")
    lines.append("Use WebSearch to determine what actually changed since then.")
    return "\n".join(lines)


def prior_tickers(prior: tuple[str, dict] | None) -> list[str]:
    """The names last week's take put forward. Sidecars written before the
    `tickers` field existed fall back to that week's Names to watch table."""
    if not prior:
        return []
    prior_date, rec = prior
    if "tickers" in rec:
        return list(rec["tickers"] or [])
    try:
        report = (REPORTS_DIR / f"{prior_date}_research.md").read_text(encoding="utf-8")
    except OSError:
        return []
    _, found, rest = report.partition(f"## Thesis: {rec.get('title')}\n")
    if not found:
        return []
    section = re.split(r"^## ", rest, maxsplit=1, flags=re.MULTILINE)[0]
    cells = re.findall(r"^\| ([^|\s]+) \| (?:up|down) \|", section, re.MULTILINE)
    return [t for t in dict.fromkeys(cells) if TICKER_RE.match(t)]


def build_price_context(tickers: list[str]) -> str:
    """Market data for last week's names, fetched before the call so the
    analysis argues from real closes rather than whatever a web page says.
    Best-effort: a data outage must not cost the week's research."""
    if not tickers:
        return ""
    try:
        enrichment = enrich_tickers(tickers)
    except Exception as e:
        print(f"[{_ts()}]   Price lookup failed ({e}) — researching without it.")
        return ""
    lines = []
    for t in tickers:
        info = enrichment.get(t)
        if not _is_priced(info):
            continue
        closes = ", ".join(f"{d} {c:,.2f}" for d, c in (info.get("closes") or {}).items())
        lines.append(f"- {t}: {_fmt_price(t, info['price'])}, 1w {_fmt_change(info.get('chg_1w'))}"
                     + (f" (daily closes: {closes})" if closes else ""))
    if not lines:
        return ""
    return ("MARKET DATA — real prices for the names you listed last time:\n" + "\n".join(lines)
            + "\nThese are authoritative. Where a web page disagrees, use these, and work out any "
              "daily or weekly move from these closes. For a name not listed here, state a price "
              "or move only if a source gives it for that exact date.")


def _md_cell(text: str) -> str:
    """Make free text safe for a markdown table cell (pipes would split it)."""
    return str(text).replace("|", "/").replace("\n", " ").strip()


def render_catalyst_calendar(records: list[dict], report_date: str) -> str | None:
    """Aggregate every thesis's upcoming catalysts into one forward-looking
    timeline, nearest first. Returns None when there's nothing to show."""
    try:
        anchor = date.fromisoformat(report_date)
    except ValueError:
        return None
    rows = []
    for rec in records:
        for c in (rec.get("catalysts") or []):
            try:
                d = date.fromisoformat(str(c.get("date", "")))
            except ValueError:
                continue  # unparseable date — already visible in the thesis section
            if d >= anchor:
                rows.append((d, rec.get("title", ""), str(c.get("what", ""))))
    if not rows:
        return None
    rows.sort(key=lambda r: (r[0], r[1]))
    lines = ["## Catalyst Calendar", "",
             "_Every upcoming catalyst across the book, nearest first._", "",
             "| Date | In | Thesis | Catalyst |",
             "|------|-----|--------|----------|"]
    for d, title, what in rows:
        days = (d - anchor).days
        when = "today" if days == 0 else f"{days}d"
        lines.append(f"| {d.isoformat()} | {when} | {_md_cell(title)} | {_md_cell(what)} |")
    return "\n".join(lines)


GLANCE_DAYS = 14           # how far ahead the opening summary looks
GLANCE_MAX_CATALYSTS = 8
LOW_CONVICTION = 2         # at or below this, a thesis is not earning its place...
LOW_CONVICTION_WEEKS = 4   # ...and after this many reports in a row, that needs a decision


def _short_title(title: str, limit: int = 45) -> str:
    """The part of a title before its dash, trimmed at a word if still long."""
    text = re.split(r"\s+[—–]\s+", " ".join(str(title).split()), maxsplit=1)[0]
    return text if len(text) <= limit else text[:limit].rsplit(" ", 1)[0].rstrip(",;:") + "…"


def low_conviction_weeks(keys: str | list[str], conviction: int | None, version: int,
                         report_date: str) -> int:
    """Reports in a row, this one included, at low conviction under the current
    framing. Amending a thesis restarts the count: that WAS the decision."""
    weeks, before = 0, report_date
    while isinstance(conviction, int) and conviction <= LOW_CONVICTION:
        weeks += 1
        prior = load_prior_state(keys, before)
        if not prior or _to_int(prior[1].get("version"), 1) != version:
            break
        before, conviction = prior[0], prior[1].get("conviction")
    return weeks


def render_at_a_glance(records: list[dict], topic_results: list[dict],
                       scan_records: list[dict], report_date: str,
                       missing: list[str] | None = None,
                       thesis_sections: list[str] | None = None) -> str | None:
    """The opening half page: what changed, what needs a decision, and what is
    due soon. Built only from data the report already holds, so it costs no
    model call and cannot disagree with the sections below it. `thesis_sections`
    (aligned to `records`) lets it point at sections carrying a price warning."""
    anchor = date.fromisoformat(report_date)
    changed, decide, due = [], [], []

    for i, rec in enumerate(records):
        name = _short_title(rec["title"])
        line = render_conviction_line(rec, rec.get("prior_conviction"))
        line = f"- **{name}:** " + line.replace("**", "").replace("Conviction ", "", 1)
        if thesis_sections and "**Price check:**" in thesis_sections[i]:
            line += " _(⚠ a price in this section looks wrong; see its Price check)_"
        changed.append(line)

        upcoming = 0
        for c in rec.get("catalysts") or []:
            try:
                d = date.fromisoformat(str(c.get("date", "")))
            except ValueError:
                continue
            if d >= anchor:
                upcoming += 1
                if (d - anchor).days <= GLANCE_DAYS:
                    due.append((d, name, str(c.get("what", ""))))
        if rec.get("status") == "watch":
            continue        # already parked, so neither nudge applies
        weeks = rec.get("low_conviction_weeks") or 0
        if weeks >= LOW_CONVICTION_WEEKS:
            decide.append(f"- **{name}:** conviction has been {LOW_CONVICTION} or lower for "
                          f"{weeks} reports in a row. Amend it, move it to watch, or retire it?")
        if not upcoming:
            decide.append(f"- **{name}:** no upcoming catalysts left. Is there still a trade here?")

    for title in missing or []:
        changed.append(f"- **{_short_title(title)}:** ⚠ not researched this week")
    quiet = []
    for r in topic_results:
        name, items = _short_title(r["title"]), r["meta"]["items"]
        if r.get("failed"):
            changed.append(f"- **{name}:** ⚠ research failed this week")
        elif not r["meta"]["changed"]:
            quiet.append(name)
        elif "listings" in r.get("extra", {}):
            changed.append(f"- **{name}:** " + (f"{len(items)} new on the shortlist" if items
                                                else "units came off the shortlist"))
        else:
            more = f" (+{len(items) - 1} more)" if len(items) > 1 else ""
            changed.append(f"- **{name}:** "
                           + (f"{items[0]['headline']}{more}" if items else "updated"))
    if quiet:
        changed.append(f"- _No real updates: {', '.join(quiet)}_")
    if scan_records:
        decide.append("- **New ideas to adopt or pass on:** "
                      + "; ".join(_short_title(s["title"], 90) for s in scan_records))
    if not changed and not decide:
        return None

    due.sort()
    soon = [f"- **{d:%a} {d:%b} {d.day}** · {name}: {what}"
            for d, name, what in due[:GLANCE_MAX_CATALYSTS]]
    if len(due) > GLANCE_MAX_CATALYSTS:
        soon.append(f"- _…and {len(due) - GLANCE_MAX_CATALYSTS} more in the Catalyst Calendar_")
    return "\n\n".join([
        "## At a glance",
        "### What changed\n" + "\n".join(changed or ["- Nothing to report."]),
        "### Needs a decision\n" + "\n".join(decide or ["- Nothing this week."]),
        f"### Next {GLANCE_DAYS} days\n" + "\n".join(soon or ["- No catalysts due."])])


OUTCOME_MARKS = {"for": "✓", "against": "✗", "mixed": "~", "pending": "⏳", "unscored": "?"}


def render_outcome_scorecard(outcomes: list[dict]) -> str:
    """Compact one-liner of this week's catalyst verdicts for a thesis section."""
    parts = []
    for o in outcomes:
        mark = OUTCOME_MARKS.get(o["outcome"], "?")
        part = f"{mark} {o['what']} ({o['date']}) — **{o['outcome']}**"
        if o["note"]:
            part += f": _{o['note']}_"
        parts.append(part)
    return "**Catalyst verdicts:** " + " · ".join(parts)


def render_amendment_banner(amendment: dict | None) -> str:
    """Notice above the conviction line when the investor reframed the thesis
    since the last report. The reframe is part of the story the report tells,
    not a silent break in it — so it gets stated, dated and versioned."""
    if not amendment:
        return ""
    lines = [f"> **⚑ Amended (v{amendment['from']} → v{amendment['to']})** — "
             "_the thesis below was reframed since the last report._"]
    for a in amendment.get("entries") or []:
        stamp = f"{a['date']}: " if a.get("date") else ""
        lines.append(f">")
        lines.append(f"> {stamp}{a.get('text', '')}")
    return "\n".join(lines)


def render_next_catalyst(catalysts: list[dict], report_date: str) -> str:
    """`**Next catalyst:** YYYY-MM-DD — what` for the earliest catalyst on or
    after the report date, or "" when none is dated in the future."""
    anchor = date.fromisoformat(report_date)
    upcoming = []
    for c in catalysts or []:
        try:
            d = date.fromisoformat(str(c.get("date", "")))
        except ValueError:
            continue
        if d >= anchor:
            upcoming.append((d, str(c.get("what", "")).strip()))
    if not upcoming:
        return ""
    d, what = min(upcoming)
    return f"**Next catalyst:** {d.isoformat()} — {what}" if what else f"**Next catalyst:** {d.isoformat()}"


def render_conviction_line(meta: dict, prior_conv: int | None) -> str:
    """`**Conviction n/5 ↑** — note`; the arrow compares with last week's
    conviction and is omitted when there is no prior week to compare."""
    conv = meta.get("conviction")
    if conv is None:
        head = "**Conviction n/a**"
    else:
        arrow = ""
        if isinstance(prior_conv, int):
            arrow = " ↑" if conv > prior_conv else " ↓" if conv < prior_conv else " →"
        head = f"**Conviction {conv}/5{arrow}**"
    note = meta.get("conviction_note") or ""
    return f"{head} — {note}" if note else head


def compute_and_render(results: list[dict], report_date: str) -> tuple[list[str], list[dict]]:
    """Shared post-processing for both flows. For each normalized thesis result
    {key, keys, title, meta, rendered_analysis, ...lifecycle}, look up last
    week's record (for the conviction arrow, amendment detection and lifecycle
    stamps), render the full section and build the sidecar record. `keys` is
    the thesis's id plus aliases (resolve_keys) and defaults to `key` alone —
    without it a renamed thesis would lose its history.
    Returns (sections aligned to results, sidecar records)."""
    sections, records = [], []
    for r in results:
        key, title, meta = r["key"], r["title"], r["meta"]
        prior = load_prior_state(r.get("keys") or key, report_date)
        if prior:
            prior_date, prec = prior
            amendment = detect_amendment(r, prec)
            prior_version = _to_int(prec.get("version"), 1)
            version = max(prior_version, _to_int(r.get("version"), 1))
            # A reframe starts a new chapter of the same thesis: we stamp when
            # the current framing began so it can be read per-framing.
            version_started = (report_date if amendment
                               else prec.get("version_started") or prec.get("inception_date")
                               or prior_date)
            inception_date = prec.get("inception_date") or prior_date
            prior_conv = prec.get("conviction")
        else:
            prior_date, inception_date, prior_conv = None, report_date, None
            amendment = None
            version = _to_int(r.get("version"), 1)
            version_started = report_date

        banner = render_amendment_banner(amendment)
        if (r.get("status") or "active") == "watch":
            badge = ("_◔ **Watch** — monitoring only; no new names are suggested._")
        elif r.get("mode") == "residual":
            badge = ("_⌕ **Residual** — the primary mispricing is treated as priced; this "
                     "pass looks for second-order effects that have not transmitted yet._")
        else:
            badge = ""
        verdicts = (render_outcome_scorecard(meta["catalyst_outcomes"])
                    if meta["catalyst_outcomes"] else "")
        parts = [f"## Thesis: {title}", render_conviction_line(meta, prior_conv),
                 badge, banner, verdicts, r["rendered_analysis"],
                 render_next_catalyst(meta["catalysts"], report_date)]
        sections.append("\n\n".join(p for p in parts if p))
        records.append({
            "key": key, "title": title, "inception_date": inception_date,
            "status": r.get("status") or "active",
            "mode": r.get("mode") or "standard",
            "version": version, "version_started": version_started,
            "conviction": meta["conviction"], "direction": meta["direction"],
            "conviction_note": meta["conviction_note"], "catalysts": meta["catalysts"],
            "prior_conviction": prior_conv,
            "low_conviction_weeks": low_conviction_weeks(
                r.get("keys") or key, meta["conviction"], version, report_date),
            "catalyst_outcomes": meta["catalyst_outcomes"],
            # A watch pass lists no names, so it keeps the last known ones.
            "tickers": r.get("tickers") or prior_tickers(prior),
            "prior_report_date": prior_date,
        })
    return sections, records


def render_catalyst_resolutions(current_records: list[dict], report_date: str,
                                alias_map: dict[str, str] | None = None) -> str | None:
    """`## Catalyst resolutions`: the structured verdicts on past-due catalysts
    across all history (all past sidecars plus this run's in-memory records).
    `alias_map` (see build_alias_map) folds records written under a thesis's
    old key into its current timeline, so a rename keeps one continuous history.
    Returns None when no catalyst has been scored yet."""
    amap = alias_map or {}
    timeline: dict[str, list[tuple[str, dict]]] = {}

    def _add(d, recs):
        for rec in recs:
            if rec.get("key"):
                timeline.setdefault(amap.get(rec["key"], rec["key"]), []).append((d, rec))

    for p in sorted(REPORTS_DIR.glob("*_research.json")):
        d = p.name[:10]
        if not (len(d) == 10 and d < report_date):
            continue
        try:
            _add(d, json.loads(p.read_text(encoding="utf-8")).get("theses", []))
        except (json.JSONDecodeError, OSError):
            continue
    _add(report_date, current_records)
    for items in timeline.values():
        items.sort(key=lambda t: t[0])

    # A verdict can be re-reported in a later week (the model re-assessing);
    # dedup on (thesis, event date, slugged event text) keeps the latest verdict
    # since reports are walked in date order.
    resolutions: dict[tuple, dict] = {}
    for k, items in timeline.items():
        # Label every verdict with the thesis's CURRENT title — a rename must not
        # leave half the report talking about a thesis under a name that no
        # longer appears anywhere else in it.
        current_title = items[-1][1].get("title") or k
        for d, rec in items:
            for o in (rec.get("catalyst_outcomes") or []):
                dedup = (k, o.get("date", ""), thesis_key(o.get("what", ""))[:40])
                resolutions[dedup] = {"thesis": current_title, "reported": d, **o}
    if not resolutions:
        return None

    res = sorted(resolutions.values(), key=lambda r: r.get("date", ""), reverse=True)
    counts = Counter(r["outcome"] for r in res)
    decided = counts["for"] + counts["against"] + counts["mixed"]
    rate = (f" — **{counts['for'] / decided * 100:.0f}%** broke the thesis's way"
            if decided else "")
    out = ["## Catalyst resolutions", "",
           f"{len(res)} verdict(s): {counts['for']} for · {counts['against']} against · "
           f"{counts['mixed']} mixed · {counts['pending']} pending{rate}", "",
           "| Event date | Thesis | Catalyst | Outcome | What happened |",
           "|-----------|--------|----------|---------|---------------|"]
    for r in res[:12]:
        out.append(f"| {r.get('date', '—')} | {_md_cell(r['thesis'])} | {_md_cell(r['what'])} | "
                   f"{r['outcome']} | {_md_cell(r['note']) or '—'} |")
    if len(res) > 12:
        out.append(f"\n_…and {len(res) - 12} earlier verdicts._")
    return "\n".join(out)


def write_sidecar(report_date: str, records: list[dict],
                  scan_suggestions: list[dict] | None = None,
                  topics: dict | None = None) -> None:
    """Persist the structured per-thesis history sidecar next to the report."""
    payload = {"report_date": report_date,
               "generated_at": datetime.now(ET).isoformat(),
               "theses": records,
               "scan_suggestions": scan_suggestions or [],
               "topics": topics or {}}
    _write_json_atomic(REPORTS_DIR / f"{report_date}_research.json", payload)


def deliver_to_obsidian(report_date: str, report_text: str) -> None:
    """Mirror a saved report into the Obsidian vault with minimal frontmatter.
    Best-effort: delivery problems are logged but never fail the run — the
    canonical copy in reports/ is already on disk by the time this runs."""
    if not OBSIDIAN_VAULT_DIR:
        return
    try:
        vault = Path(OBSIDIAN_VAULT_DIR)
        if not vault.exists():
            print(f"[{_ts()}] Obsidian vault not found at {vault} — skipping delivery.")
            return
        dest_dir = vault / OBSIDIAN_REPORTS_SUBDIR
        dest_dir.mkdir(parents=True, exist_ok=True)
        frontmatter = f"---\ndate: {report_date}\ntags: [market-research]\n---\n\n"
        dest = dest_dir / f"{report_date}_research.md"
        dest.write_text(frontmatter + report_text, encoding="utf-8")
        print(f"[{_ts()}] Report delivered to Obsidian → {dest}")
    except OSError as e:
        print(f"[{_ts()}] Obsidian delivery failed (report still saved locally): {e}")


# ── Research topics ─────────────────────────────────────────────────────────
#
# Topics are non-investment subjects the user keeps an eye on. Each active topic
# costs ONE web-enabled Claude call per week and renders as a terse, picky
# "What changed this week" list plus a "Sources & detail" section. They have no
# tickers and no enrichment — extract_tickers_from_response must never be
# applied to topic output — and the investment Strategy Context is deliberately
# NOT part of their prompt. Their history lives in the sidecar's separate
# top-level "topics" key, which the thesis records never read.

TOPIC_WINDOW_DAYS = 7
TOPIC_NO_UPDATES = "No real updates."
TOPIC_NO_SOURCES = "Nothing new to source this week."
TOPIC_CHANGED_HEADING = "#### What changed this week"
TOPIC_SOURCES_HEADING = "#### Sources & detail"


def topic_window(report_date: str) -> tuple[str, str]:
    """(window_start, window_end) ISO dates: the 7 days ending at report_date."""
    end = date.fromisoformat(report_date)
    return (end - timedelta(days=TOPIC_WINDOW_DAYS)).isoformat(), end.isoformat()


def build_topic_prompt(topic: dict, allow_web: bool, report_date: str,
                       prior: tuple[str, dict] | None = None) -> str:
    """One weekly research-update call for a topic. `prior` is the previous
    week's (date, topic_record) from load_prior_topic, used only so the model
    does not re-report an item it already surfaced."""
    start, end = topic_window(report_date)
    if allow_web:
        search = (f"Use WebSearch to find developments published or announced between "
                  f"{start} and {end} (inclusive). Search broadly and then read the "
                  "primary sources, not just the headlines.")
    else:
        search = ("Web search is DISABLED this run. Report only what you can state with "
                  f"confidence happened between {start} and {end}; if you cannot verify "
                  f"anything, the answer is '{TOPIC_NO_UPDATES}'.")

    continuity = ""
    if prior:
        prior_date, rec = prior
        lines = []
        for it in (rec.get("items") or []):
            lines.append(f"- {it.get('headline', '')} ({it.get('date', '')}) "
                         f"{it.get('url', '')}".rstrip())
        shown = "\n".join(lines) if lines else "- (nothing was reported)"
        continuity = (
            f"\nLAST WEEK'S REPORT ({prior_date}) surfaced:\n{shown}\n"
            "Do NOT report any of these again as new. Include one only if there is a "
            "genuinely NEW development on it inside the window, and then say what is new.\n")

    guidance = topic.get("body") or ("(no further guidance — use your judgment about "
                                     "what matters for this subject)")
    return f"""You are a research assistant producing one section of a weekly research digest. \
This is NOT investment analysis: do not mention tickers, stocks, portfolios, or trades.

TOPIC: {topic['title']}

WHAT THE READER CARES ABOUT:
{guidance}

TIME WINDOW: {start} to {end}. Only things that happened or were published in this window count. \
Anything dated before {start} is out of scope, even if it is interesting.
{search}
{continuity}
THE BAR FOR "MEANINGFUL" IS HIGH. If WHAT THE READER CARES ABOUT defines what counts \
as a meaningful item for this topic (e.g. new listings or price cuts matching criteria), \
follow that definition instead of the default list below — the strictness still applies. \
By default, report only:
- new peer-reviewed results or notable preprints
- regulatory or legal decisions
- official data releases
- major product or policy announcements
- materially new facts that change what is known
Do NOT report: opinion pieces or commentary, rehashes of already-known news, minor incremental \
coverage of an old story, speculation or rumor, or anything older than the window.
A short list is the expected outcome — often zero or one item. '{TOPIC_NO_UPDATES}' is a good, \
honest answer. Padding the list to look productive is a failure.

OUTPUT FORMAT (markdown, exactly these two sections, no preamble, no closing remarks):

{TOPIC_CHANGED_HEADING}
- One bullet per meaningful item, ONE line each, at most ~25 words, ending with an inline \
markdown link to its primary source, e.g. `... finding stated plainly. [Outlet](https://...)`.
- If nothing meaningful happened, write exactly `{TOPIC_NO_UPDATES}` and nothing else in this \
section (no bullets, no explanation).

{TOPIC_SOURCES_HEADING}
- Expand each bullet above in a short paragraph (what happened, why it matters, how solid the \
evidence is), followed by links to the relevant articles, studies, or primary source material. \
Give each link as: title, outlet or journal, date, URL.
- If there were no updates, write exactly one line: `{TOPIC_NO_SOURCES}`
- Optionally add an `Also seen (below the bar)` list of at most 5 links for minor items that \
did not clear the bar. Omit it if there is nothing worth listing.

LINKS: every URL must be one you actually found via search this run. NEVER invent, guess, or \
reconstruct a URL from memory. If you cannot find a link for an item, drop the item.

After the two sections, end with this machine-readable block (it is stripped from the report). \
`changed` is false when the section says '{TOPIC_NO_UPDATES}'; `items` lists the items from \
'What changed this week' only:

```yaml
changed: true   # or false
items:
  - headline: "short headline"
    date: "YYYY-MM-DD"
    url: "https://..."
```
"""


def split_topic_block(response: str) -> tuple[dict | None, str]:
    """Find the trailing ```yaml block carrying a `changed` key, parse it, and
    strip it from the text. Returns (meta_or_None, cleaned_text)."""
    for m in YAML_BLOCK_RE.finditer(response):
        try:
            data = yaml.safe_load(m.group(1))
        except yaml.YAMLError:
            continue
        if isinstance(data, dict) and "changed" in data:
            return data, (response[: m.start()] + response[m.end():]).strip()
    return None, response.strip()


def normalize_topic_meta(meta: dict | None) -> dict:
    """Coerce a raw topic meta block into {changed: bool, items: [{headline,date,url}]}."""
    meta = meta or {}
    raw_changed = meta.get("changed")
    changed = (raw_changed if isinstance(raw_changed, bool)
               else str(raw_changed).strip().lower() in ("true", "yes", "1"))
    items = []
    for it in (meta.get("items") or []):
        if isinstance(it, dict) and (it.get("headline") or it.get("url")):
            items.append({"headline": str(it.get("headline", "") or "").strip(),
                          "date": str(it.get("date", "") or "").strip(),
                          "url": str(it.get("url", "") or "").strip()})
    return {"changed": changed, "items": items if changed else []}


def unit_topic(unit: dict) -> dict:
    """The topic identity payload for a manifest unit, in parse_research_file's
    shape. Tolerates a missing payload by falling back to the title slug."""
    t = {"id": None, "aliases": [], "status": "active", "mode": "standard"}
    t.update(unit.get("topic") or {})
    t["title"] = unit.get("title")
    t["body"] = unit.get("body")
    t["id"] = t.get("id") or thesis_key(unit.get("title") or "")
    return t


def load_prior_topic(keys: str | list[str], before_date: str) -> tuple[str, dict] | None:
    """Most recent sidecar (date < before_date) holding a record for this topic
    under any of `keys` (id plus aliases). Returns (prior_date, record) or None.
    Old sidecars without a "topics" key are simply skipped."""
    if isinstance(keys, str):
        keys = [keys]
    dated = sorted(
        (p.name[:10], p) for p in REPORTS_DIR.glob("*_research.json")
        if len(p.name[:10]) == 10 and p.name[:10] < before_date
    )
    for d, p in reversed(dated):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        topics = data.get("topics")
        if not isinstance(topics, dict):
            continue
        for k in keys:
            if isinstance(topics.get(k), dict):
                return d, topics[k]
    return None


def _shape_topic_text(text: str) -> str:
    """Make sure the two expected headings exist so the layout is stable even if
    the model drifted: bare text becomes the 'What changed' body."""
    text = (text or "").strip() or TOPIC_NO_UPDATES
    if "what changed this week" not in text.lower():
        text = f"{TOPIC_CHANGED_HEADING}\n\n{text}"
    if "sources & detail" not in text.lower():
        text += f"\n\n{TOPIC_SOURCES_HEADING}\n\n{TOPIC_NO_SOURCES}"
    return text


def make_topic_result(topic: dict, raw: str | None, error: str | None = None,
                      report_date: str | None = None) -> dict:
    """Normalize one topic's raw response (or failure) into a render/record dict.
    `report_date` is only needed by listings topics, to diff against last week."""
    base = {"key": topic["id"], "keys": resolve_keys(topic), "title": topic["title"]}
    if raw is None:
        return {**base, "failed": True, "error": error, "text": None,
                "meta": {"changed": False, "items": []}}
    if topic.get("mode") == "listings":
        return make_listings_result(topic, base, raw, report_date or date.today().isoformat())
    meta, cleaned = split_topic_block(raw)
    return {**base, "failed": False, "error": None, "text": _shape_topic_text(cleaned),
            "meta": normalize_topic_meta(meta)}


def render_topic_section(result: dict) -> str:
    if result.get("failed"):
        why = f" ({result['error']})" if result.get("error") else ""
        return (f"### {result['title']}\n\n"
                f"> ⚠ Research failed this week{why} — it will be retried next run.")
    return f"### {result['title']}\n\n{result['text']}"


def render_research_updates(results: list[dict]) -> str | None:
    """The `## Research Updates` section, or None when there are no topics."""
    if not results:
        return None
    return "## Research Updates\n\n" + "\n\n".join(render_topic_section(r) for r in results)


def build_topic_records(results: list[dict], report_date: str) -> dict:
    """Sidecar records keyed by topic id. Failed topics write nothing, so next
    week's continuity still sees the last successful record."""
    return {r["key"]: {"key": r["key"], "title": r["title"], "date": report_date,
                       "changed": r["meta"]["changed"], "items": r["meta"]["items"],
                       **r.get("extra", {})}
            for r in results if not r.get("failed")}


# ── Listings topics (`mode: listings`) ──────────────────────────────────────
#
# A standard topic asks "what was published this week?", which is the wrong
# question when the reader is shopping: a good listing that has been up for a
# month is still a good listing. A listings topic instead returns a shortlist of
# things that can be acted on NOW (units for sale, buildings about to sell) as
# JSON. The model does the finding; the script does the arithmetic, the
# rendering, and the week-over-week tracking (new / price change / gone).

LISTING_LIVE = {"active", "unconfirmed"}
LISTING_GONE = {"in_contract", "sold", "off_market"}
BUILDING_STAGES = {"selling": "Selling now", "launching": "Launching soon",
                   "planned": "Planned"}
LISTINGS_MAX = 12
BUILDINGS_MAX = 10
LISTING_MAX_MISSES = 2   # weeks a tracked listing may go unchecked before it is dropped
JSON_BLOCK_RE = re.compile(r"```(?:json)?[ \t]*\n(.*?)\n[ \t]*```", re.DOTALL)


def _to_num(value) -> float | None:
    """'$1,395,000' / '1.4M' / '$1,300/mo' / 1395000 -> a positive number, else None."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if value > 0 else None
    m = re.search(r"(\d[\d,]*(?:\.\d+)?)\s*([kKmM]\b)?", str(value))
    if not m:
        return None
    n = float(m.group(1).replace(",", ""))
    n *= {"k": 1e3, "m": 1e6}.get((m.group(2) or "").lower(), 1)
    return n or None


def _http_url(value) -> str:
    url = str(value or "").strip()
    return url if re.match(r"https?://\S+$", url) else ""


def _money(value: float | None) -> str:
    return f"${value:,.0f}" if value else "?"


def listing_key(item: dict) -> str:
    """Identity of a unit across weeks: address plus unit number, slugged."""
    return thesis_key(f"{item.get('address') or ''} {item.get('unit') or ''}")


def parse_listings_response(response: str) -> dict | None:
    """Pull the {"listings": [...], "buildings": [...]} object out of a response.
    None when there isn't a usable one, which callers treat as a failed call."""
    candidates = [m.group(1) for m in JSON_BLOCK_RE.finditer(response or "")]
    start, end = (response or "").find("{"), (response or "").rfind("}")
    if 0 <= start < end:
        candidates.append(response[start:end + 1])
    data = None
    for text in candidates:
        try:
            obj = json.loads(text)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict) and isinstance(obj.get("listings"), list):
            data = obj
            break
    if data is None:
        return None

    def text(d: dict, key: str) -> str:
        return " ".join(str(d.get(key) or "").split())

    listings, seen = [], set()
    for it in data["listings"]:
        if not isinstance(it, dict):
            continue
        rec = {k: text(it, k) for k in ("address", "unit", "building", "area", "beds_baths",
                                        "listed_on", "why", "to_confirm")}
        rec["url"] = _http_url(it.get("url"))
        for k in ("price", "sqft", "common_charges", "taxes"):
            rec[k] = _to_num(it.get(k))
        status = text(it, "status").lower().replace(" ", "_")
        rec["status"] = status if status in LISTING_LIVE | LISTING_GONE else "unconfirmed"
        key = listing_key(rec)
        # Without an address and a link there is nothing to follow up on.
        if not rec["address"] or not rec["url"] or key in seen:
            continue
        seen.add(key)
        listings.append(rec)

    buildings = []
    for it in data.get("buildings") or []:
        if not isinstance(it, dict):
            continue
        rec = {k: text(it, k) for k in ("name", "address", "area", "timing",
                                        "two_bed_pricing", "next_step", "note")}
        rec["url"] = _http_url(it.get("url"))
        stage = text(it, "stage").lower()
        rec["stage"] = stage if stage in BUILDING_STAGES else "planned"
        if (rec["name"] or rec["address"]) and rec["url"]:
            buildings.append(rec)
    return {"listings": listings, "buildings": buildings[:BUILDINGS_MAX]}


def build_listings_prompt(topic: dict, allow_web: bool, report_date: str,
                          prior: tuple[str, dict] | None = None) -> str:
    """One weekly call that returns a shortlist of actionable listings and
    upcoming buildings as JSON. `prior` supplies last week's shortlist so each
    entry is rechecked rather than forgotten."""
    rec = prior[1] if prior else {}
    tracked = rec.get("listings") or []
    known = rec.get("buildings") or []
    recheck = ""
    if tracked:
        rows = "\n".join(
            f"- address: {x.get('address')} | unit: {x.get('unit')} | "
            f"last price: {_money(x.get('price'))} | {x.get('url')}" for x in tracked)
        recheck += (f"\nALREADY ON THE SHORTLIST (as of {prior[0]}):\n{rows}\n"
                    "Recheck each one first. Return every one of them in `listings` with the "
                    "same address and unit text, its current price, and its current status "
                    "(including in_contract / sold / off_market if it is gone).\n")
    if known:
        rows = "\n".join(f"- {x.get('name') or x.get('address')} ({x.get('stage')}; "
                         f"{x.get('timing')}) {x.get('url')}" for x in known)
        recheck += (f"\nBUILDINGS ALREADY TRACKED:\n{rows}\n"
                    "Return these again with updated stage, timing and pricing, unless they "
                    "have sold out or no longer fit.\n")
    search = ("Use WebSearch to find candidates and WebFetch to open each listing page. Run "
              "separate searches per area; one broad search will not surface enough."
              if allow_web else
              "Web search is DISABLED this run. Return empty lists rather than listings "
              "you cannot verify.")
    guidance = topic.get("body") or "(no further guidance)"
    return f"""You are finding real, currently available listings for someone who is shopping. \
The output is a shortlist they will follow up on by contacting the seller, agent or sales office. \
This is NOT a news digest: do not return market reports, rate news or commentary.

SEARCH: {topic['title']}
TODAY: {report_date}

WHAT THE READER WANTS:
{guidance}

{search}
{recheck}
RULES FOR `listings` (individual units for sale, up to {LISTINGS_MAX}, best value first):
- It does NOT need to be new this week. Anything on the market now that fits is in scope.
- Leave out anything that clearly fails a stated requirement. If a requirement is merely \
not mentioned on the page, keep the unit and name the gap in `to_confirm`.
- Search results are full of old listings. Check each candidate for evidence that it is on the \
market now (status, listing date, days on market). `status` is "active" only if a page you opened \
this run shows it as currently for sale; use "unconfirmed" if it looks current but you could not \
verify that. Leave out new candidates that are sold, in contract, off market, or show no sign \
of activity in roughly the past six months.
- `url` is the page for that specific unit, one you actually saw this run. NEVER invent, guess or \
reconstruct a URL. No unit page means no entry.
- Copy numbers from the page; use null for anything not shown. Never estimate. `common_charges` \
and `taxes` are both PER MONTH in dollars (divide annual taxes by 12).
- State what the page shows, not your explanation of it. If the history is odd (e.g. marked sold, \
then relisted), describe it that way in `to_confirm` instead of guessing why.

RULES FOR `buildings` (up to {BUILDINGS_MAX}): new developments in the wanted areas likely to have \
units that fit, which are selling now, launching soon, or planned with sales expected within \
about 18 months. Rental-only buildings do not count. `next_step` is concrete, e.g. join the \
interest list on the building site, or ask the named sales team for 2BR availability. Say in \
`timing` what the source actually states and its date; do not guess a launch date. Open the \
building's page and look for target sales and delivery dates before saying none is given.

Finding fewer than the maximum is fine. Do not pad with units that do not fit.

OUTPUT: only this JSON in a ```json fence, with no other text. `why` is one sentence of at most \
25 words on why the unit is worth a look, including any comparison that supports the price. \
`stage` is one of selling | launching | planned. `status` is one of active | unconfirmed | \
in_contract | sold | off_market.

```json
{{
  "listings": [
    {{"address": "123 Example Street", "unit": "4B", "building": "The Example", "area": "Neighborhood",
     "price": 1395000, "beds_baths": "2BR/2BA", "sqft": 1050, "common_charges": 1100, "taxes": 750,
     "status": "active", "listed_on": "YYYY-MM-DD or null", "url": "https://...",
     "why": "...", "to_confirm": "requirements the page does not settle, or null"}}
  ],
  "buildings": [
    {{"name": "The Example", "address": "123 Example Street", "area": "Neighborhood",
     "stage": "launching", "timing": "...", "two_bed_pricing": "... or null",
     "url": "https://...", "next_step": "...", "note": "..."}}
  ]
}}
```
"""


def merge_listings(found: list[dict], prior_rec: dict | None,
                   report_date: str) -> tuple[list[dict], list[dict], list[dict]]:
    """Fold this week's finds into last week's shortlist. Returns
    (live, gone, unchecked): `live` carries first_seen / first_price / prev_price,
    `gone` are tracked units that left the market, and `unchecked` are tracked
    units the model said nothing about (kept for a retry, then dropped)."""
    prior = {listing_key(x): x for x in ((prior_rec or {}).get("listings") or [])}
    live, gone, handled = [], [], set()
    for it in found:
        key = listing_key(it)
        old = prior.get(key)
        if old is None:   # same page, address typed differently
            key, old = next(((k, x) for k, x in prior.items()
                             if x.get("url") == it["url"] and k not in handled), (key, None))
        if old is not None:
            handled.add(key)
        if it["status"] in LISTING_GONE:
            if old:
                gone.append(it)
            continue
        old = old or {}
        price = it["price"] or old.get("price")
        live.append({**it, "price": price, "misses": 0,
                     "first_seen": old.get("first_seen") or report_date,
                     "first_price": old.get("first_price") or price,
                     "prev_price": old.get("price")})
    unchecked = []
    for key, x in prior.items():
        misses = (x.get("misses") or 0) + 1
        if key not in handled and misses < LISTING_MAX_MISSES:
            unchecked.append({**x, "misses": misses})
    return live[:LISTINGS_MAX], gone, unchecked


def _listing_name(x: dict) -> str:
    unit = str(x.get("unit") or "").lstrip("#")
    name = x.get("address", "") + (f" #{unit}" if unit else "")
    return _md_cell(name).replace("[", "(").replace("]", ")")


def _listing_tag(x: dict, report_date: str) -> str:
    if x["first_seen"] == report_date:
        return "**New**"
    price, prev = x.get("price"), x.get("prev_price")
    if price and prev and price != prev:
        arrow = "↓" if price < prev else "↑"
        return f"**{arrow} {_money(abs(price - prev))} ({(price / prev - 1) * 100:+.1f}%)**"
    return f"Since {x['first_seen']}"


def render_listings(live: list[dict], gone: list[dict], unchecked: list[dict],
                    buildings: list[dict], report_date: str) -> str:
    out = ["#### Listings to follow up on", ""]
    if live:
        out += ["| | Listing | Area | Price | Sq ft | $/sq ft | Monthly (charges + tax) | Status |",
                "|---|---|---|---|---|---|---|---|"]
        for x in live:
            price, sqft = x.get("price"), x.get("sqft")
            cc, tax = x.get("common_charges"), x.get("taxes")
            ppsf = _money(price / sqft) if price and sqft else "?"
            monthly = (f"{_money(cc + tax)} ({_money(cc)} + {_money(tax)})" if cc and tax
                       else f"{_money(cc)} + {_money(tax)}" if cc or tax else "?")
            status = "On market" if x["status"] == "active" else "Unverified"
            out.append(f"| {_listing_tag(x, report_date)} | [{_listing_name(x)}]({x['url']}) | "
                       f"{_md_cell(x.get('area', ''))} | {_money(price)} | "
                       f"{f'{sqft:,.0f}' if sqft else '?'} | {ppsf} | {monthly} | {status} |")
        out.append("")
        for x in live:
            line = f"- **{_listing_name(x)}**"
            if x.get("building"):
                line += f" ({x['building']})"
            line += f": {x.get('why') or 'fits the criteria.'}"
            if x.get("to_confirm"):
                line += f" _Ask about:_ {x['to_confirm']}"
            out.append(line)
    else:
        out.append("No matching units found this week.")
    if gone:
        out += ["", "**Off the list:** " + "; ".join(
            f"{_listing_name(x)} ({x['status'].replace('_', ' ')})" for x in gone)]
    if unchecked:
        out += ["", "**Not rechecked this week:** " + "; ".join(
            f"[{_listing_name(x)}]({x['url']})" for x in unchecked)]

    out += ["", "#### New buildings to watch", ""]
    if buildings:
        out += ["| Building | Area | Stage | Timing | 2BR pricing | Next step |",
                "|---|---|---|---|---|---|"]
        order = list(BUILDING_STAGES)
        for b in sorted(buildings, key=lambda b: order.index(b["stage"])):
            name = _md_cell(b["name"] or b["address"]).replace("[", "(").replace("]", ")")
            out.append(f"| [{name}]({b['url']}) | {_md_cell(b['area'])} | "
                       f"{BUILDING_STAGES[b['stage']]} | {_md_cell(b['timing']) or '?'} | "
                       f"{_md_cell(b['two_bed_pricing']) or '?'} | "
                       f"{_md_cell(b['next_step']) or '?'} |")
        notes = [b for b in buildings if b["note"]]
        if notes:
            out.append("")
            out += [f"- **{b['name'] or b['address']}**: {b['note']}" for b in notes]
    else:
        out.append("No upcoming or newly selling buildings found this week.")
    return "\n".join(out)


def make_listings_result(topic: dict, base: dict, raw: str, report_date: str) -> dict:
    data = parse_listings_response(raw)
    if data is None:
        return {**base, "failed": True, "error": "unreadable listings response", "text": None,
                "meta": {"changed": False, "items": []}}
    prior = load_prior_topic(resolve_keys(topic), report_date)
    live, gone, unchecked = merge_listings(data["listings"], prior[1] if prior else None,
                                           report_date)
    items = [{"headline": f"{_listing_name(x)} at {_money(x['price'])}",
              "date": report_date, "url": x["url"]}
             for x in live if x["first_seen"] == report_date]
    return {**base, "failed": False, "error": None,
            "text": render_listings(live, gone, unchecked, data["buildings"], report_date),
            "meta": {"changed": bool(items or gone), "items": items},
            "extra": {"listings": live + unchecked, "buildings": data["buildings"]}}


def call_topic(topic: dict, allow_web: bool, report_date: str) -> str:
    """Build the topic's prompt, call Claude, and return the raw response.
    Raises if a listings topic comes back without usable JSON, so a batch slot
    leaves the unit pending and retries it."""
    prior = load_prior_topic(resolve_keys(topic), report_date)
    listings = topic.get("mode") == "listings"
    build = build_listings_prompt if listings else build_topic_prompt
    raw = call_claude(build(topic, allow_web, report_date, prior), allow_web=allow_web)
    if listings and parse_listings_response(raw) is None:
        raise RuntimeError(f"listings response had no usable JSON: {raw[:300]!r}")
    return raw


def research_topic(topic: dict, allow_web: bool, report_date: str) -> dict:
    """Full-run path: one Claude call for one topic. A failed call becomes a
    'failed' result rather than a crash (auth failures still abort — every
    remaining call would fail the same way)."""
    try:
        raw = call_topic(topic, allow_web, report_date)
    except AuthError:
        raise
    except Exception as e:
        print(f"[{_ts()}]   Topic research failed: {str(e)[:200]}")
        return make_topic_result(topic, None, "call failed")
    return make_topic_result(topic, raw, report_date=report_date)


# ── Main flow ───────────────────────────────────────────────────────────────

SUGGESTIONS_HEADING = "## Research suggestions"


def render_suggestions_section(response: str) -> str:
    """The suggestions response as a report section. The model is asked to open
    with the `## Research suggestions` heading; if it did not, add it."""
    text = (response or "").strip()
    return text if text.startswith("## ") else f"{SUGGESTIONS_HEADING}\n\n{text}"


def run(args: argparse.Namespace) -> str:
    theses_path = Path(args.theses) if args.theses else DEFAULT_THESES_FILE
    if not theses_path.exists():
        if theses_path == DEFAULT_THESES_FILE and EXAMPLE_THESES_FILE.exists():
            print(
                f"No theses.md found. Copy theses.example.md to theses.md and edit it, "
                f"or pass --theses {EXAMPLE_THESES_FILE.name} to run against the example."
            )
            sys.exit(1)
        print(f"Theses file not found: {theses_path}")
        sys.exit(1)

    print(f"[{_ts()}] Parsing {theses_path.name}...")
    preamble, theses, topics = parse_research_file(theses_path)
    # The suggestions pass should know what is being followed even when this
    # run skips researching the topics.
    followed_topics = [t for t in topics if t["status"] != "retired"]
    if getattr(args, "skip_topics", False):
        topics = []
    print(f"[{_ts()}] Found {len(theses)} thesis/theses, {len(topics)} topic(s), "
          f"{len(preamble)} chars of strategy preamble.")

    if args.thesis:
        needle = args.thesis.lower()
        theses = [t for t in theses if needle in t["title"].lower()]
        topics = [t for t in topics if needle in t["title"].lower()]
        if not theses and not topics:
            print(f"No theses or topics matched filter: {args.thesis!r}")
            sys.exit(1)
        print(f"[{_ts()}] Filter matched {len(theses)} thesis/theses, {len(topics)} topic(s).")

    # Retired theses cost nothing: no prompt, no prices, no sidecar record. They
    # surface only as history the suggestions pass knows about.
    retired = [t for t in theses if t["status"] == "retired"]
    live = [t for t in theses if t["status"] != "retired"]
    if retired:
        print(f"[{_ts()}] {len(retired)} retired thesis/theses — skipped.")
    on_watch_count = sum(1 for t in live if t["status"] == "watch")
    if on_watch_count:
        print(f"[{_ts()}] {on_watch_count} thesis/theses on watch — status check only.")

    allow_web = not args.no_web
    report_date = date.today().isoformat()
    results: list[dict] = []

    for i, thesis in enumerate(live, 1):
        key = thesis["id"]
        on_watch = thesis["status"] == "watch"
        print(f"[{_ts()}] [{i}/{len(live)}] "
              f"{'Watching' if on_watch else 'Researching'}: {thesis['title']!r}")
        prior = load_prior_state(resolve_keys(thesis), report_date)
        amendment = detect_amendment(thesis, prior[1]) if prior else None
        prior_context = (build_prior_context(prior[0], prior[1], report_date, amendment)
                         if prior else None)
        if prior_context:
            prior_context = "\n\n".join(
                filter(None, [prior_context, build_price_context(prior_tickers(prior))]))
        past_cats = past_catalysts(prior[1], report_date) if prior else []
        if amendment:
            print(f"[{_ts()}]   Amended since {prior[0]}: "
                  f"v{amendment['from']} -> v{amendment['to']} "
                  f"({len(amendment['entries'])} entry/entries) — reframing the prompt.")
        if prior_context:
            print(f"[{_ts()}]   Continuity: threading in prior take from {prior[0]}"
                  + (f" ({len(past_cats)} catalyst(s) due a verdict)." if past_cats else "."))
        build_prompt = build_watch_prompt if on_watch else build_analysis_prompt
        analysis_raw = call_claude(
            build_prompt(preamble, thesis, allow_web, prior_context, past_cats),
            allow_web=allow_web)
        meta, analysis = split_meta_block(analysis_raw)
        # A watched thesis suggests no new names, so there is nothing to price.
        tickers = [] if on_watch else extract_tickers_from_response(analysis)
        warn_spent_suggestions(thesis, tickers)
        enrichment = enrich_tickers(tickers)
        results.append({
            "key": key, "keys": resolve_keys(thesis),
            "title": thesis["title"], "meta": normalize_meta(meta),
            "version": thesis["version"], "amendments": thesis["amendments"],
            "status": thesis["status"], "mode": thesis["mode"],
            "tickers": list(dict.fromkeys(tickers)),
            "rendered_analysis": render_names_to_watch(analysis, enrichment),
        })

    # Research topics: one web call each, no tickers or enrichment.
    live_topics = [t for t in topics if t["status"] != "retired"]
    topic_results: list[dict] = []
    for i, topic in enumerate(live_topics, 1):
        print(f"[{_ts()}] [{i}/{len(live_topics)}] Topic: {topic['title']!r}")
        topic_results.append(research_topic(topic, allow_web, report_date))

    sections, records = compute_and_render(results, report_date)
    thesis_sections = list(sections)
    updates = render_research_updates(topic_results)
    if updates:
        sections.insert(0, updates)

    scan_records: list[dict] = []
    if not args.skip_new_thesis_scan and not args.thesis:
        print(f"[{_ts()}] Running research suggestions...")
        prompt = build_suggestions_prompt(preamble, live, followed_topics, allow_web,
                                          load_scan_suggestions(report_date), retired)
        response = call_claude(prompt, allow_web=allow_web)
        sections.append(render_suggestions_section(response))
        scan_records = build_suggestion_records(parse_scan_suggestions(response), report_date)

    glance = render_at_a_glance(records, topic_results, scan_records, report_date,
                                thesis_sections=thesis_sections)
    if glance:
        sections.insert(0, glance)
    calendar = render_catalyst_calendar(records, report_date)
    if calendar:
        sections.append(calendar)
    resolutions = render_catalyst_resolutions(records, report_date, build_alias_map(theses))
    if resolutions:
        sections.append(resolutions)

    header = (f"# Weekly Research — {report_date}\n\n"
              f"_Generated {datetime.now(ET).strftime('%Y-%m-%d %H:%M %Z')} from {theses_path.name}_\n"
              f"{token_countdown_line()}")
    report = f"{header}\n" + "\n\n---\n\n".join(sections) + "\n"

    if args.test:
        print(f"[{_ts()}] Test mode — not saving.")
    else:
        REPORTS_DIR.mkdir(exist_ok=True)
        out = REPORTS_DIR / f"{report_date}_research.md"
        out.write_text(report, encoding="utf-8")
        if args.thesis:
            print(f"[{_ts()}] Report saved → {out} (filtered run — history sidecar not written).")
        else:
            write_sidecar(report_date, records, scan_records,
                          build_topic_records(topic_results, report_date))
            print(f"[{_ts()}] Report saved → {out} (+ history sidecar).")
        deliver_to_obsidian(report_date, report)

    return report


def _ts() -> str:
    return datetime.now(ET).strftime("%H:%M:%S")


# ── Weekend-batch mode ──────────────────────────────────────────────────────
#
# The default `run()` does every Claude call in one process, spiking the
# 5-hour subscription quota. Weekend-batch mode breaks the work into one
# Claude call per scheduled invocation, sharing state through a JSON manifest:
#
#   --research-next : research the next pending unit (one Claude call), persist
#   --assemble      : stitch all researched units into the Monday report
#
# A "unit" is one thesis, one topic, or the final research-suggestions pass. The manifest snapshots
# theses.md at batch creation, so editing theses.md mid-weekend can't corrupt
# an in-progress batch.

def upcoming_monday(d: date | None = None) -> date:
    """The Monday this batch belongs to — today if today is Monday, else the
    next Monday. Weekend research runs and the Monday assembly all resolve to
    the same date, so they share one manifest."""
    d = d or date.today()
    return d + timedelta(days=(0 - d.weekday()) % 7)


def manifest_path(monday: date) -> Path:
    return PARTIAL_DIR / f"batch_{monday.isoformat()}.json"


def load_manifest(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json_atomic(path: Path, obj) -> None:
    """Write JSON via temp file + os.replace so an interrupted run can't leave a
    half-written file behind."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / (path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=2), encoding="utf-8")
    os.replace(tmp, path)


def save_manifest(path: Path, manifest: dict) -> None:
    """Write the batch manifest atomically (see _write_json_atomic)."""
    _write_json_atomic(path, manifest)


THESIS_KINDS = ("thesis", "watch")   # units that carry a thesis, vs topics and the suggestions pass


def create_manifest(theses_path: Path, monday: date, include_topics: bool = True) -> dict:
    """Build a fresh batch manifest from theses.md. The research-suggestions
    pass (kind "scan") is always appended as the final unit so it runs after the
    user's own theses and topics. Retired theses get no unit at all — they cost
    no Claude call and are carried on the manifest only so the suggestions pass
    still knows about them."""
    preamble, theses, topics = parse_research_file(theses_path)
    units = []
    for i, t in enumerate([x for x in theses if x["status"] != "retired"], 1):
        units.append({
            "id": f"thesis-{i}",
            "kind": "watch" if t["status"] == "watch" else "thesis",
            "title": t["title"],
            "body": t["body"],
            # Identity/lifecycle payload, nested so it cannot collide with the
            # unit's own id/status (which track batch progress, not the thesis).
            "thesis": {**{k: t[k] for k in CONTROL_DEFAULTS if k in t},
                       "amendments": t.get("amendments", [])},
            "status": "pending",       # pending | done
            "attempts": 0,
            "last_error": None,
            "raw_response": None,        # legacy single-pass field; unused for theses now
            "analysis_response": None,   # for/against/indexes/stocks/notes + metadata block
            "researched_at": None,
        })
    # Topics are their own unit kind (NOT in THESIS_KINDS): one web call each,
    # raw response stored, no tickers. Retired ones get no unit.
    live_topics = [x for x in topics if x["status"] != "retired"] if include_topics else []
    for i, t in enumerate(live_topics, 1):
        units.append({
            "id": f"topic-{i}",
            "kind": "topic",
            "title": t["title"],
            "body": t["body"],
            "topic": {"id": t["id"], "aliases": t["aliases"], "status": t["status"],
                      "mode": t["mode"]},
            "status": "pending",
            "attempts": 0,
            "last_error": None,
            "raw_response": None,
            "researched_at": None,
        })
    units.append({
        "id": "new-thesis-scan",
        "kind": "scan",
        "title": None,
        "body": None,
        "status": "pending",
        "attempts": 0,
        "last_error": None,
        "raw_response": None,
        "researched_at": None,
    })
    return {
        "batch_date": monday.isoformat(),
        "created_at": datetime.now(ET).isoformat(),
        "theses_source": theses_path.name,
        "strategy_preamble": preamble,
        "retired": [{k: t.get(k) for k in
                     ("id", "title", "aliases", "retired_on", "retired_note")}
                    for t in theses if t["status"] == "retired"],
        "units": units,
    }


def unit_thesis(unit: dict) -> dict:
    """The thesis identity/lifecycle payload for a manifest unit, in the shape
    parse_theses produces. Tolerates manifests written before the schema carried
    one by falling back to the title slug."""
    t = {k: (list(v) if isinstance(v, list) else v)
         for k, v in CONTROL_DEFAULTS.items()}
    t["amendments"] = []
    t.update(unit.get("thesis") or {})
    t["title"] = unit.get("title")
    t["body"] = unit.get("body")
    t["id"] = t.get("id") or thesis_key(unit.get("title") or "")
    return t


def _next_unit(manifest: dict) -> dict | None:
    """First unit still worth working on: pending and under the attempt cap."""
    return next(
        (u for u in manifest["units"]
         if u["status"] == "pending" and u["attempts"] < MAX_ATTEMPTS),
        None,
    )


def run_research_next(args: argparse.Namespace) -> None:
    """Weekend worker. Researches exactly ONE pending unit, then exits — so
    each scheduled slot makes a single Claude call. Idempotent and retry-safe:
    a failed unit stays pending for a later slot; extra slots no-op cleanly."""
    theses_path = Path(args.theses) if args.theses else DEFAULT_THESES_FILE
    monday = upcoming_monday()
    mpath = manifest_path(monday)

    # Completion guard: once this week's report exists the batch is finished.
    # Auto-assembly (below) archives the manifest when the last unit completes,
    # so without this a later slot would create a fresh manifest and re-research
    # everything. This makes surplus weekend slots no-op after the report is out.
    report_out = REPORTS_DIR / f"{monday.isoformat()}_research.md"
    if report_out.exists():
        print(f"[{_ts()}] Report for {monday.isoformat()} already assembled — slot is a no-op.")
        return

    if mpath.exists():
        manifest = load_manifest(mpath)
        print(f"[{_ts()}] Resuming batch {manifest['batch_date']} ({mpath.name}).")
    else:
        if not theses_path.exists():
            print(f"[{_ts()}] Theses file not found: {theses_path} — cannot start a batch.")
            sys.exit(1)
        manifest = create_manifest(theses_path, monday,
                                   include_topics=not getattr(args, "skip_topics", False))
        save_manifest(mpath, manifest)
        print(f"[{_ts()}] Created batch {manifest['batch_date']} "
              f"with {len(manifest['units'])} units → {mpath.name}")

    unit = _next_unit(manifest)
    if unit is None:
        # Nothing left worth attempting but the report isn't out yet (e.g. a prior
        # slot finished the last unit but crashed before assembling). Recover by
        # assembling now instead of idling until Monday.
        done = sum(1 for u in manifest["units"] if u["status"] == "done")
        total = len(manifest["units"])
        if args.test:
            print(f"[{_ts()}] Nothing pending ({done}/{total} done) — slot is a no-op (test).")
        else:
            print(f"[{_ts()}] Nothing pending ({done}/{total} done) — assembling now.")
            run_assemble(args)
        return

    allow_web = not args.no_web
    label = unit["title"] or "research suggestions"
    print(f"[{_ts()}] Researching {unit['id']}: {label!r} "
          f"(attempt {unit['attempts'] + 1}/{MAX_ATTEMPTS})")

    unit["attempts"] += 1
    preamble = manifest["strategy_preamble"]
    report_date = manifest["batch_date"]
    try:
        if unit["kind"] in THESIS_KINDS:
            # One call with week-over-week continuity; tickers are priced at
            # assembly so the whole batch shares one price snapshot.
            watching = unit["kind"] == "watch"
            thesis = unit_thesis(unit)
            prior = load_prior_state(resolve_keys(thesis), report_date)
            amendment = detect_amendment(thesis, prior[1]) if prior else None
            prior_context = (build_prior_context(prior[0], prior[1], report_date, amendment)
                             if prior else None)
            if prior_context:
                prior_context = "\n\n".join(
                    filter(None, [prior_context, build_price_context(prior_tickers(prior))]))
            past_cats = past_catalysts(prior[1], report_date) if prior else []
            build_prompt = build_watch_prompt if watching else build_analysis_prompt
            analysis_raw = call_claude(
                build_prompt(preamble, thesis, allow_web, prior_context, past_cats),
                allow_web=allow_web)
            if not watching:
                _, analysis = split_meta_block(analysis_raw)
                warn_spent_suggestions(thesis, extract_tickers_from_response(analysis))
            unit["analysis_response"] = analysis_raw   # raw (incl. meta block); assemble re-splits
        elif unit["kind"] == "topic":
            unit["raw_response"] = call_topic(unit_topic(unit), allow_web, report_date)
        else:
            tracked = [unit_thesis(u) for u in manifest["units"] if u["kind"] in THESIS_KINDS]
            followed = [unit_topic(u) for u in manifest["units"] if u["kind"] == "topic"]
            unit["raw_response"] = call_claude(
                build_suggestions_prompt(preamble, tracked, followed, allow_web,
                                         load_scan_suggestions(report_date),
                                         manifest.get("retired")),
                allow_web=allow_web)
    except AuthError as e:
        # Global auth failure, not this thesis's fault — undo the attempt bump so
        # a dead token can't exhaust the per-thesis budget, and alert once.
        unit["attempts"] -= 1
        unit["last_error"] = str(e)[:1000]
        save_manifest(mpath, manifest)
        notify("Thesis agent: weekend run blocked",
               f"Auth died mid-batch (401) on {unit['id']}. Re-login with "
               "`claude` /login; the remaining slots will resume automatically.",
               dedupe=True)
        print(f"[{_ts()}] AUTH FAILURE — {unit['id']} left pending; attempt budget preserved.")
        print(f"[{_ts()}] {e}")
        sys.exit(1)
    except Exception as e:
        unit["last_error"] = str(e)[:1000]
        save_manifest(mpath, manifest)
        print(f"[{_ts()}] Claude call failed — {unit['id']} left pending for a later slot.")
        print(f"[{_ts()}] Error: {e}")
        sys.exit(1)

    unit["status"] = "done"
    unit["researched_at"] = datetime.now(ET).isoformat()
    unit["last_error"] = None
    save_manifest(mpath, manifest)
    remaining = sum(1 for u in manifest["units"] if u["status"] == "pending")
    print(f"[{_ts()}] {unit['id']} done. {remaining} unit(s) still pending.")

    # The suggestions pass is always the last unit, so finishing the batch means
    # the whole report is ready. Assemble immediately rather than waiting for the
    # Monday task — a 2-thesis book is done Saturday evening. (Monday stays a
    # fallback for batches a weekend slot never managed to complete.)
    if _next_unit(manifest) is None and not args.test:
        if all(u["status"] == "done" for u in manifest["units"]):
            print(f"[{_ts()}] Batch complete — assembling now (not waiting for Monday).")
        else:
            print(f"[{_ts()}] No retriable units left — assembling available units now.")
        run_assemble(args)


def run_assemble(args: argparse.Namespace) -> None:
    """Monday step. Stitches every researched unit in this week's batch into
    one report, with a single consistent ticker-price snapshot taken now.
    Units that never completed render as a clear placeholder rather than
    blocking the report."""
    monday = upcoming_monday()
    mpath = manifest_path(monday)
    if not mpath.exists():
        print(f"[{_ts()}] No batch manifest for {monday.isoformat()} ({mpath.name}). "
              "Nothing to assemble — did the weekend job run?")
        return

    manifest = load_manifest(mpath)
    units = manifest["units"]
    done = [u for u in units if u["status"] == "done"]
    print(f"[{_ts()}] Assembling batch {manifest['batch_date']}: "
          f"{len(done)}/{len(units)} units researched.")

    report_date = manifest["batch_date"]

    # Pass A — parse stored responses and gather every thesis ticker so the
    # whole batch shares one Monday price snapshot. (A unit file written before
    # the second pass was removed may still carry a `portfolio_response`; it is
    # simply never read.)
    all_tickers: list[str] = []
    parsed: dict[str, dict] = {}
    for u in done:
        if u["kind"] in THESIS_KINDS:
            meta, cleaned = split_meta_block(u.get("analysis_response") or u.get("raw_response") or "")
            parsed[u["id"]] = {"meta": meta, "cleaned": cleaned}
            all_tickers += extract_tickers_from_response(cleaned)
    enrichment = enrich_tickers(all_tickers)

    # Pass B — normalize done thesis units (unit order) and render their sections.
    results: list[dict] = []
    for u in units:
        if u["status"] == "done" and u["kind"] in THESIS_KINDS:
            p = parsed[u["id"]]
            ut = unit_thesis(u)
            results.append({
                "unit_id": u["id"], "key": ut["id"],
                "keys": resolve_keys(ut), "title": u["title"],
                "version": ut["version"], "amendments": ut["amendments"],
                "status": ut["status"], "mode": ut["mode"],
                "meta": normalize_meta(p["meta"]),
                "tickers": list(dict.fromkeys(extract_tickers_from_response(p["cleaned"]))),
                "rendered_analysis": render_names_to_watch(p["cleaned"], enrichment),
            })
    thesis_sections, records = compute_and_render(results, report_date)
    sec_by_id = {r["unit_id"]: s for r, s in zip(results, thesis_sections)}

    # Pass C — stitch in unit order, weaving placeholders + scan back in.
    sections: list[str] = []
    scan_records: list[dict] = []
    topic_results: list[dict] = []
    for u in units:
        if u["kind"] == "topic":
            tp = unit_topic(u)
            if u["status"] == "done":
                topic_results.append(make_topic_result(
                    tp, u.get("raw_response") or "", report_date=report_date))
            else:
                topic_results.append(make_topic_result(
                    tp, None, f"not researched this batch, {u['attempts']} attempt(s)"))
            continue
        if u["status"] == "done":
            if u["kind"] in THESIS_KINDS:
                sections.append(sec_by_id[u["id"]])
            else:
                raw = u.get("raw_response") or ""
                sections.append(render_suggestions_section(raw))
                scan_records = build_suggestion_records(parse_scan_suggestions(raw), report_date)
        else:
            err = f" Last error: {u['last_error']}" if u.get("last_error") else ""
            placeholder = f"> ⚠ Not researched this batch — {u['attempts']} attempt(s).{err}"
            if u["kind"] in THESIS_KINDS:
                sections.append(f"## Thesis: {u['title']}\n\n{placeholder}")
            else:
                sections.append(f"{SUGGESTIONS_HEADING}\n\n{placeholder}")

    updates = render_research_updates(topic_results)
    if updates:
        sections.insert(0, updates)
    missing = [u["title"] for u in units if u["kind"] in THESIS_KINDS and u["status"] != "done"]
    glance = render_at_a_glance(records, topic_results, scan_records, report_date,
                                missing, thesis_sections)
    if glance:
        sections.insert(0, glance)
    calendar = render_catalyst_calendar(records, report_date)
    if calendar:
        sections.append(calendar)

    retired = manifest.get("retired") or []
    resolutions = render_catalyst_resolutions(
        records, report_date,
        build_alias_map([unit_thesis(u) for u in units if u["kind"] in THESIS_KINDS]
                        + retired))
    if resolutions:
        sections.append(resolutions)

    header = (f"# Weekly Research — {report_date}\n\n"
              f"_Weekend batch assembled {datetime.now(ET).strftime('%Y-%m-%d %H:%M %Z')} "
              f"from {manifest['theses_source']} · "
              f"{len(done)}/{len(units)} units researched_\n"
              f"{token_countdown_line()}")
    report = f"{header}\n" + "\n\n---\n\n".join(sections) + "\n"

    if args.test:
        print(f"[{_ts()}] Test mode — not saving, manifest left in place.")
        print("\n" + "=" * 60)
        print(report)
        print("=" * 60 + "\n")
        return

    REPORTS_DIR.mkdir(exist_ok=True)
    out = REPORTS_DIR / f"{report_date}_research.md"
    out.write_text(report, encoding="utf-8")
    write_sidecar(report_date, records, scan_records,
                  build_topic_records(topic_results, report_date))
    print(f"[{_ts()}] Report saved → {out} (+ history sidecar).")
    deliver_to_obsidian(report_date, report)

    # Forward-looking auth warning, folded into the weekly assembly: the report
    # header already shows the countdown; push it when the long-lived token is
    # within TOKEN_WARN_DAYS so a yearly regen never sneaks up. Weekly cadence
    # means a few nudges before expiry — no dedupe (each is a fresh reminder).
    exp_date, days_left = token_expiry()
    if exp_date is not None and days_left is not None and days_left <= TOKEN_WARN_DAYS:
        notify("Thesis agent: auth token expiring",
               f"The long-lived token expires in {days_left} day(s) "
               f"({exp_date.isoformat()}). Regenerate with `claude setup-token` "
               "and update CLAUDE_CODE_OAUTH_TOKEN(_EXPIRES) in .env.")

    # Archive the manifest so next weekend starts a fresh batch.
    ARCHIVE_DIR.mkdir(parents=True, exist_ok=True)
    archived = ARCHIVE_DIR / mpath.name
    os.replace(mpath, archived)
    print(f"[{_ts()}] Manifest archived → {archived}")


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Thesis-Based Market Research Agent")
    parser.add_argument("--theses", help="Path to theses Markdown file (default: theses.md)")
    parser.add_argument("--thesis", help="Run only theses whose title contains this substring (case-insensitive)")
    parser.add_argument("--skip-new-thesis-scan", action="store_true", help="Skip the closing 'research suggestions' pass")
    parser.add_argument("--skip-topics", action="store_true", help="Skip research topics (`## Topic:` sections)")
    parser.add_argument("--test", action="store_true", help="Print report, don't save")
    parser.add_argument("--no-web", action="store_true", help="Disable WebSearch/WebFetch (faster, shallower)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--research-next", action="store_true",
                      help="Weekend worker: research the next pending unit in this week's batch, then exit")
    mode.add_argument("--assemble", action="store_true",
                      help="Stitch this week's researched batch into the Monday report")
    mode.add_argument("--preflight", action="store_true",
                      help="Manual auth check: verify the token authenticates and print its expiry (e.g. after `claude setup-token`)")
    args = parser.parse_args()

    print(f"\n{'=' * 60}")
    if args.preflight:
        print(f"  THESIS RESEARCH AGENT — AUTH PRE-FLIGHT")
    elif args.research_next:
        print(f"  THESIS RESEARCH AGENT — WEEKEND WORKER")
    elif args.assemble:
        print(f"  THESIS RESEARCH AGENT — ASSEMBLE BATCH")
    else:
        print(f"  THESIS RESEARCH AGENT")
    print(f"{'=' * 60}\n")

    if args.preflight:
        run_preflight(args)
    elif args.research_next:
        run_research_next(args)
    elif args.assemble:
        run_assemble(args)
    else:
        report = run(args)
        print("\n" + "=" * 60)
        print(report)
        print("=" * 60 + "\n")
