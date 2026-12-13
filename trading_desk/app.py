"""Trading Desk: web UI, scheduler and notifier around TradingAgents v0.7.1.

One process: a web server for the phone, a scheduler thread, and one worker
thread that runs analyses one at a time (each run is dozens of LLM calls).
"""

import base64
import html
import urllib.parse
import json
import os
import queue
import re
import smtplib
import threading
import time
import traceback
import warnings
from datetime import datetime
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse
from zoneinfo import ZoneInfo

import requests
import yfinance as yf

DATA = Path(os.environ.get("DESK_DATA", "/data"))
RUNS = DATA / "runs"
WATCHLIST = DATA / "watchlist.json"
TICKER_RE = re.compile(r"^[A-Z0-9][A-Z0-9.\-=^]{0,14}$")
RUN_ID_RE = re.compile(r"^[A-Z0-9-]+_\d{8}_\d{6}$")
APPROVE = {"Buy", "Overweight"}
# TradingAgents v0.7.1's model list predates newer models; it only warns and carries on.
warnings.filterwarnings("ignore", message=r"Model '.*' is not in the known model list")


def load_options() -> dict:
    path = DATA / "options.json"
    return json.loads(path.read_text()) if path.exists() else {}


OPT = load_options()
TZ = ZoneInfo(OPT.get("timezone") or "Asia/Jerusalem")


# ---------- pure helpers (covered by test_app.py) ----------

def clean_ticker(raw: str) -> str | None:
    t = (raw or "").strip().upper()
    return t if TICKER_RE.match(t) else None


def ticker_known(t: str) -> bool:
    """Yahoo has recent prices for it. Without them the whole desk runs blind, as the GOOGLE run did."""
    try:
        return not yf.Ticker(t).history(period="1mo").empty
    except Exception:
        return False


def ticker_matches(query: str) -> list[tuple[str, str]]:
    """Up to 5 stocks or funds Yahoo finds for a name or near-miss symbol: (symbol, "name · exchange")."""
    try:
        quotes = yf.Search(query, max_results=10, news_count=0).quotes
    except Exception:
        return []
    out = []
    for q in quotes:
        sym = clean_ticker(q.get("symbol", ""))
        if sym and q.get("quoteType") in ("EQUITY", "ETF"):
            name = " ".join((q.get("shortname") or q.get("longname") or "").split())
            out.append((sym, f"{name} · {q.get('exchDisp', '')}"))
    return out[:5]


def verdict(rating: str) -> str:
    """The desk answers one question, 'buy now?': only Buy/Overweight is an approval."""
    if rating in APPROVE:
        return "APPROVED"
    return "REVIEW" if rating == "REVIEW" else "REJECTED"


def field(text: str, label: str) -> str:
    """A '**Label**: value' line from an agent's rendered markdown."""
    m = re.search(rf"\*\*{re.escape(label)}\*\*:\s*(.+)", text or "")
    return m.group(1).strip() if m else ""


DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
WEEKDAYS = list(DAYS[:5])


def is_due(now: datetime, run_times: list[str], fired: set, run_days: list[str] = WEEKDAYS) -> str | None:
    """The slot key to fire now, or None."""
    # shortcut: market holidays still run (wasted tokens, same data); add a holiday calendar if that costs real money.
    hm = now.strftime("%H:%M")
    key = f"{now.date()} {hm}"
    if DAYS[now.weekday()] in run_days and hm in run_times and key not in fired:
        return key
    return None


def pct(value: str | None) -> float | None:
    m = re.search(r"[-+]?\d+(?:\.\d+)?", value or "")
    return float(m.group()) if m else None


# ---------- Cloudflare Access JWT check ----------

def _b64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


_KEYS: dict = {}


def _access_key(team: str, kid: str):
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers

    if kid not in _KEYS:
        certs = requests.get(f"https://{team}/cdn-cgi/access/certs", timeout=10).json()
        for k in certs.get("keys", []):
            n, e = (int.from_bytes(_b64(k[x]), "big") for x in ("n", "e"))
            _KEYS[k["kid"]] = RSAPublicNumbers(e, n).public_key()
    return _KEYS[kid]


def access_ok(token: str, team: str, aud: str, key_for=_access_key, now=None) -> bool:
    """Verify a Cf-Access-Jwt-Assertion: RS256 signature, audience, issuer, expiry."""
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        h, p, s = token.split(".")
        header, claims = json.loads(_b64(h)), json.loads(_b64(p))
        if header.get("alg") != "RS256":
            return False
        key_for(team, header["kid"]).verify(_b64(s), f"{h}.{p}".encode(), padding.PKCS1v15(), hashes.SHA256())
        auds = claims.get("aud")
        auds = auds if isinstance(auds, list) else [auds]
        return (aud in auds and claims.get("iss") == f"https://{team}"
                and claims.get("exp", 0) > (now or time.time()))
    except Exception:
        return False


# ---------- runs on disk ----------

def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def save_meta(run: dict) -> None:
    write_json(RUNS / run["id"] / "meta.json", run)


def load_run(run_id: str) -> dict | None:
    if not RUN_ID_RE.match(run_id or ""):
        return None
    path = RUNS / run_id / "meta.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def all_runs(limit: int = 60) -> list[dict]:
    if not RUNS.exists():
        return []
    metas = []
    for d in RUNS.iterdir():
        try:
            metas.append(json.loads((d / "meta.json").read_text(encoding="utf-8")))
        except (OSError, ValueError):
            continue
    return sorted(metas, key=lambda r: r["created"], reverse=True)[:limit]


def get_watchlist() -> list[str]:
    return json.loads(WATCHLIST.read_text()) if WATCHLIST.exists() else []


JOBS: queue.Queue = queue.Queue()


def enqueue(ticker: str, source: str, telegram: bool = False) -> dict:
    now = datetime.now(TZ)
    run = {
        "id": f"{re.sub(r'[^A-Z0-9]', '-', ticker)}_{now:%Y%m%d_%H%M%S}",
        "ticker": ticker, "source": source, "status": "queued", "telegram": telegram,
        "created": now.isoformat(timespec="seconds"),
    }
    while (RUNS / run["id"]).exists():  # two clicks in the same second
        time.sleep(1)
        now = datetime.now(TZ)
        run["id"] = f"{re.sub(r'[^A-Z0-9]', '-', ticker)}_{now:%Y%m%d_%H%M%S}"
        run["created"] = now.isoformat(timespec="seconds")
    (RUNS / run["id"]).mkdir(parents=True)
    save_meta(run)
    JOBS.put(run["id"])
    return run


# ---------- TradingAgents ----------

def desk_config() -> dict:
    from tradingagents.default_config import DEFAULT_CONFIG

    cfg = DEFAULT_CONFIG.copy()
    cfg.update({
        "results_dir": str(DATA / "results"),
        "data_cache_dir": str(DATA / "cache"),
        "memory_log_path": str(DATA / "memory" / "trading_memory.md"),
        "llm_provider": OPT.get("llm_provider", "anthropic"),
        "deep_think_llm": OPT.get("deep_model", "claude-sonnet-5"),
        "quick_think_llm": OPT.get("quick_model", "claude-haiku-4-5"),
        "max_debate_rounds": int(OPT.get("debate_rounds", 3)),
        "max_risk_discuss_rounds": int(OPT.get("risk_rounds", 2)),
        "output_language": OPT.get("output_language") or "English",
    })
    return cfg


def export_keys() -> None:
    from tradingagents.llm_clients.api_key_env import get_api_key_env

    env = get_api_key_env(OPT.get("llm_provider", "anthropic"))
    for name, value in ((env, OPT.get("api_key")),
                        ("FRED_API_KEY", OPT.get("fred_api_key"))):
        if name and value:
            os.environ[name] = value


# Social analyst off: Reddit and StockTwits block anonymous access, and an analyst with no
# posts adds noise to the debate. Put "social" back once there is a licensed source.
ANALYSTS = ("market", "news", "fundamentals")

PLAIN_PROMPT = """Rewrite this trading desk decision for a private investor who is smart but not a finance professional.

Write in {language}. Be brief: at most 120 words in total, not counting "?" lines. Use exactly these
headings, each followed by one or two short bullets ("- ", one line each):
### 🎯 The call
### 💼 If you own it
### 🛒 If you don't own it
### 📍 Key prices
### 🔄 What would change the call

The reader is new to investing and only buys and sells shares. Write every bullet the way you would explain it
to a friend: say what to do and when, in everyday words. No trading jargon in the bullets. Turn terms into plain
actions: not "stop at $128.5" but "if it climbs above $128.5, the bet was wrong, get out"; not "a close above
$128.27 on heavy volume pauses selling" but "if it ends a day above $128.27 with lots of buyers, hold off selling";
"trim 25%" is "sell a quarter of your shares". If the source suggests something only experienced traders do
(options, shorting, betting on a fall), say so in plain words and that the simple choice is to skip it.
Bold every number, price, percentage and date with **double asterisks**. Keep the numbers that matter (prices,
amounts, dates). Add nothing that is not in the source. No preamble, no closing remarks.

Directly after a bullet that a beginner could still find unclear or misread, add one line starting with "? " that
explains why it matters or what it means for the reader, with a tiny example if useful. At most 40 words.
Skip the "?" line when the bullet is already obvious.

PORTFOLIO MANAGER DECISION:
{decision}

TRADER PROPOSAL:
{trader}"""


def plain_summary(llm, state: dict) -> str:
    msg = llm.invoke(PLAIN_PROMPT.format(
        language=OPT.get("output_language") or "English",
        decision=state.get("final_trade_decision", ""),
        trader=state.get("trader_investment_plan", ""),
    ))
    return msg.text.strip()


def execute(run: dict) -> None:
    from cli.stats_handler import StatsCallbackHandler
    from tradingagents.dataflows.date_window import get_current_date
    from tradingagents.graph.trading_graph import TradingAgentsGraph

    stats = StatsCallbackHandler()
    ta = TradingAgentsGraph(selected_analysts=ANALYSTS, config=desk_config(), callbacks=[stats])
    state, rating = ta.propagate(run["ticker"], get_current_date())
    ta.save_reports(state, run["ticker"], save_path=RUNS / run["id"] / "report")
    trader = state.get("trader_investment_plan", "")
    run.update({
        "rating": rating,
        "verdict": verdict(rating),
        "summary": field(state.get("final_trade_decision", ""), "Executive Summary"),
        "entry": field(trader, "Entry Price"),
        "stop": field(trader, "Stop Loss"),
        "sizing": field(trader, "Position Sizing"),
    })
    try:  # one cheap extra call; the run's result stands without it
        run["plain"] = plain_summary(ta.quick_thinking_llm, state)
    except Exception as exc:
        print(f"Plain-language summary failed: {type(exc).__name__}: {exc}", flush=True)
    run["stats"] = stats.get_stats()


def worker() -> None:
    while True:
        run = load_run(JOBS.get())
        if not run:
            continue
        run["status"] = "running"
        save_meta(run)
        try:
            execute(run)
            run["status"] = "done"
        except Exception as exc:
            traceback.print_exc()
            run.update(status="failed", error=f"{type(exc).__name__}: {exc}"[:500])
        run["finished"] = datetime.now(TZ).isoformat(timespec="seconds")
        save_meta(run)
        if run["status"] == "done":
            notify(run, telegram=run.get("telegram", False), email=OPT.get("email_auto", False))


def scheduler() -> None:
    fired: set = set()
    while True:
        key = is_due(datetime.now(TZ), OPT.get("run_times", []), fired, OPT.get("run_days") or WEEKDAYS)
        if key:
            fired.add(key)
            for t in get_watchlist():
                enqueue(t, "schedule", telegram=OPT.get("telegram_auto", False))
        time.sleep(20)


# ---------- notifications ----------

def paragraphs(text: str) -> list[str]:
    """Fallback for runs without a plain summary: one sentence per paragraph."""
    return [s for s in re.split(r"(?<=[.;])\s+(?=[A-Z])", text or "") if s]


def inline_html(s: str) -> str:
    return re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", html.escape(s, quote=False))


def explain(text: str) -> str:
    return (f'<details class="q"><summary title="Explain" aria-label="Explain">?</summary>'
            f'<div>{text}</div></details>')


def summary_html(md: str) -> str:
    """Headings, bullets and bold; a "? " line becomes a tap-to-open explanation of the line above."""
    out, in_list = [], False
    for line in (md or "").splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("? ") and out and out[-1].endswith(("</li>", "</div>")):
            tag = "</li>" if out[-1].endswith("</li>") else "</div>"
            out[-1] = out[-1][: -len(tag)] + " " + explain(inline_html(s[2:])) + tag
            continue
        is_item = s[:2] in ("- ", "* ", "• ")
        if in_list and not is_item:
            out.append("</ul>")
            in_list = False
        if s.startswith("#"):
            out.append(f"<h3>{inline_html(s.lstrip('#').strip().replace('**', ''))}</h3>")
        elif is_item:
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline_html(s[2:])}</li>")
        else:
            out.append(f'<div class="p">{inline_html(s)}</div>')  # <p> cannot hold <details>
    if in_list:
        out.append("</ul>")
    return "".join(out)


def drop_explanations(md: str) -> str:
    """Telegram stays short: the "?" lines live on the run page."""
    return "\n".join(line for line in (md or "").splitlines() if not line.strip().startswith("? "))


def bullets(md: str) -> str:
    return re.sub(r"^[-*] ", "• ", md or "", flags=re.M)


def to_plain_text(md: str) -> str:
    """For email: drop markdown heading marks and bold."""
    return bullets(re.sub(r"^#+\s*|\*\*", "", md or "", flags=re.M))


def telegram_html(md: str) -> str:
    """Telegram HTML mode: headings and **x** become bold; everything else is escaped."""
    s = html.escape(md or "", quote=False)
    s = re.sub(r"^#+\s*(.+)$", lambda m: "<b>" + m.group(1).replace("**", "") + "</b>", s, flags=re.M)
    return bullets(re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", s))


VERDICT_ICON = {"APPROVED": "✅", "REJECTED": "❌", "REVIEW": "⚠️"}


def message_text(run: dict, limit: int | None = None, telegram: bool = False) -> str:
    """Verdict and link first, so a length cut (Telegram) never loses them."""
    icon = VERDICT_ICON.get(run.get("verdict"), "")
    head = [f"{icon} **{run['ticker']}: {run.get('verdict')}** ({run.get('rating')})".strip()]
    if OPT.get("public_url"):
        head.append(f"{OPT['public_url'].rstrip('/')}/run/{run['id']}")
    if run.get("plain"):
        body = drop_explanations(run["plain"]) if telegram else run["plain"]
    else:
        body = "\n".join(paragraphs(run.get("summary", "")) + [
            "", f"Entry: {run.get('entry') or '-'}", f"Stop: {run.get('stop') or '-'}", f"Size: {run.get('sizing') or '-'}"])
    text = "\n".join(head) + "\n\n" + body
    if limit and len(text) > limit:
        note = "\n\n[Cut to fit Telegram. Full text in the app and the attached report.]"
        cut = text[:limit - len(note)]
        text = cut[:cut.rfind("\n")] + note
    return telegram_html(text) if telegram else to_plain_text(text)


def report_file(run: dict) -> Path:
    return RUNS / run["id"] / "report" / "complete_report.html"


def send_telegram(run: dict) -> None:
    token, chat = OPT.get("telegram_bot_token"), OPT.get("telegram_chat_id")
    if not (token and chat):
        raise RuntimeError("Telegram is not configured")
    api = f"https://api.telegram.org/bot{token}"
    r = requests.post(f"{api}/sendMessage", timeout=30,
                      data={"chat_id": chat, "text": message_text(run, limit=4000, telegram=True),
                            "parse_mode": "HTML", "disable_web_page_preview": "true"})
    telegram_check(r)
    with open(report_file(run), "rb") as f:
        r = requests.post(f"{api}/sendDocument", timeout=60, data={"chat_id": chat},
                          files={"document": (f"{run['id']}.html", f, "text/html")})
    telegram_check(r)


def telegram_check(r) -> None:
    """Raise with Telegram's own reason (e.g. 'chat not found'); it never contains the token."""
    if not r.ok:
        try:
            reason = r.json().get("description", "")
        except ValueError:
            reason = ""
        raise RuntimeError(f"HTTP {r.status_code} {reason}".strip())


def send_email(run: dict) -> None:
    if not (OPT.get("smtp_user") and OPT.get("smtp_password") and OPT.get("email_to")):
        raise RuntimeError("Email is not configured")
    msg = EmailMessage()
    msg["Subject"] = f"Trading desk: {run['ticker']} {run.get('verdict')} ({run.get('rating')})"
    msg["From"], msg["To"] = OPT["smtp_user"], OPT["email_to"]
    msg.set_content(message_text(run))
    msg.add_attachment(report_file(run).read_bytes(), maintype="text", subtype="html",
                       filename=f"{run['id']}.html")
    with smtplib.SMTP(OPT.get("smtp_host") or "smtp.gmail.com", int(OPT.get("smtp_port") or 587), timeout=30) as s:
        s.starttls()
        s.login(OPT["smtp_user"], OPT["smtp_password"])
        s.send_message(msg)


def notify(run: dict, telegram: bool = True, email: bool = False) -> list[str]:
    """Send what is configured; a failed channel is recorded, never fatal."""
    errors = []
    for wanted, send, name in ((telegram and OPT.get("telegram_bot_token"), send_telegram, "telegram"),
                               (email, send_email, "email")):
        if not wanted:
            continue
        try:
            send(run)
        except (RuntimeError, smtplib.SMTPException) as exc:  # our own and SMTP messages hold no secrets
            errors.append(f"{name}: {exc}"[:300])
        except Exception as exc:
            # requests puts the URL (with the bot token) in some errors; keep only the type.
            errors.append(f"{name}: {type(exc).__name__}")
    if errors:
        run["notify_error"] = "; ".join(errors)
        save_meta(run)
    return errors


# ---------- track record ----------

def track_record() -> tuple[list[dict], dict]:
    from tradingagents.memory.log import TradingMemoryLog

    entries = TradingMemoryLog(desk_config()).load_entries()
    resolved = [e for e in entries if not e["pending"]]
    approved = [pct(e["alpha"]) for e in resolved if e["rating"] in APPROVE and pct(e["alpha"]) is not None]
    rejected = [pct(e["alpha"]) for e in resolved if e["rating"] not in APPROVE and pct(e["alpha"]) is not None]
    summary = {
        "decisions": len(entries), "resolved": len(resolved),
        "approved_n": len(approved),
        "approved_avg_alpha": sum(approved) / len(approved) if approved else None,
        "approved_beat_market": sum(a > 0 for a in approved),
        "rejected_n": len(rejected),
        "rejected_avg_alpha": sum(rejected) / len(rejected) if rejected else None,
    }
    return sorted(entries, key=lambda e: e["date"], reverse=True), summary


# ---------- web ----------

FAVICON = 'data:image/svg+xml,' + urllib.parse.quote('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64"><rect width="64" height="64" rx="14" fill="#1a2129"/><rect x="11" y="38" width="10" height="16" rx="2" fill="#2b6cb0"/><rect x="27" y="28" width="10" height="26" rx="2" fill="#2b6cb0"/><rect x="43" y="18" width="10" height="36" rx="2" fill="#2b6cb0"/><path d="M10 32 26 20l10 6 16-14" fill="none" stroke="#7cc4ff" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/><path d="M42 10h12v12" fill="none" stroke="#7cc4ff" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/></svg>')

CSS = """
body{font:16px/1.45 system-ui,sans-serif;margin:0;background:#0f1419;color:#e6e6e6}
main{max-width:760px;margin:auto;padding:16px}
a{color:#7cc4ff}h1{font-size:1.4em}h2{font-size:1.1em;margin-top:1.6em}h3{font-size:1em;margin:1.3em 0 .3em;color:#9fd0ff}p{margin:.5em 0}
.card{background:#1a2129;border-radius:10px;padding:12px 14px;margin:10px 0}
.row{display:flex;gap:8px;flex-wrap:wrap;align-items:center}
input,button{font:inherit;padding:10px 12px;border-radius:8px;border:1px solid #33404d;background:#0f1419;color:inherit}
button{background:#2b6cb0;border:0;cursor:pointer}button.sec{background:#33404d}
.badge{font-weight:700;padding:2px 8px;border-radius:6px;font-size:.85em}
.APPROVED{background:#1f7a3f}.REJECTED{background:#a33}.REVIEW,.queued,.running{background:#8a6d1a}.failed{background:#555}
table{width:100%;border-collapse:collapse;font-size:.9em}td,th{padding:6px 4px;border-bottom:1px solid #26313b;text-align:left}
.muted{color:#93a1ad;font-size:.85em}
ul{padding-left:1.2em;margin:.3em 0}li{margin:.35em 0}
.p{margin:.5em 0}details.q{display:inline}details.q summary{display:inline-block;list-style:none;cursor:pointer;width:1.4em;height:1.4em;
line-height:1.4em;text-align:center;border-radius:50%;background:#2b6cb0;font-weight:700;font-size:.8em;margin-left:4px}
details.q summary::-webkit-details-marker{display:none}
details.q[open] div{display:block;background:#0f1419;border-left:3px solid #2b6cb0;padding:8px 10px;margin:6px 0;border-radius:6px}
"""


def page(title: str, body: str, refresh: bool = False) -> bytes:
    meta = '<meta http-equiv="refresh" content="15">' if refresh else ""
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8">'
            f'<meta name="viewport" content="width=device-width,initial-scale=1">{meta}'
            f'<link rel="icon" type="image/svg+xml" href="{FAVICON}">'
            f"<title>{html.escape(title)}</title><style>{CSS}</style></head><body><main>"
            f'<p class="muted"><a href="/">Desk</a> · <a href="/track">Track record</a></p>{body}</main></body></html>').encode()


def badge(run: dict) -> str:
    label = run.get("verdict") if run["status"] == "done" else run["status"]
    return f'<span class="badge {html.escape(label)}">{html.escape(label)}</span>'


def home() -> bytes:
    runs = all_runs()
    wl = "".join(
        f'<form method="post" action="/watchlist/remove" style="display:inline">'
        f'<input type="hidden" name="ticker" value="{html.escape(t)}">'
        f'<button class="sec" title="Remove">{html.escape(t)} ✕</button></form> '
        for t in get_watchlist()) or '<span class="muted">empty</span>'
    rows = "".join(
        f'<tr><td><a href="/run/{r["id"]}">{html.escape(r["ticker"])}</a></td><td>{badge(r)}</td>'
        f'<td>{html.escape(r.get("rating", ""))}</td><td class="muted">{html.escape(r["created"][:16].replace("T", " "))}</td></tr>'
        for r in runs)
    busy = any(r["status"] in ("queued", "running") for r in runs)
    times = ", ".join(OPT.get("run_times", [])) or "none"
    days = ", ".join(d.title() for d in DAYS if d in (OPT.get("run_days") or WEEKDAYS))
    auto = "on" if OPT.get("telegram_auto") else "off"
    return page("Trading Desk", f"""
<h1>Trading Desk</h1>
<div class="card"><form method="post" action="/run" class="row">
<input name="ticker" placeholder="Ticker or company, e.g. NVDA or jfrog" required>
<button>Analyze now</button>{TG_BOX}</form></div>
<h2>Watchlist</h2>
<div class="card">{wl}
<form method="post" action="/watchlist/add" class="row" style="margin-top:10px">
<input name="ticker" placeholder="Add ticker or company" required><button class="sec">Add</button></form>
<form method="post" action="/run-watchlist" class="row" style="margin-top:10px"><button>Run whole watchlist</button>{TG_BOX}</form>
<p class="muted">Scheduled on {html.escape(days)} at {html.escape(times)} ({html.escape(str(TZ))}). Telegram for scheduled runs: {auto}. Change both in the add-on configuration.</p></div>
<h2>Runs</h2><div class="card"><table><tr><th>Ticker</th><th>Verdict</th><th>Rating</th><th>When</th></tr>{rows}</table></div>
<p class="muted">Research output from language models, not financial advice. Check every number before acting.</p>
""", refresh=busy)


def suggest_page(action: str, raw: str, matches: list, telegram: bool) -> bytes:
    e = html.escape
    if not matches:
        return page("Not found", f'<h1>Not found</h1><div class="card"><p>Nothing called <b>{e(raw)}</b> on Yahoo '
                    'Finance. Try the company name, e.g. <b>jfrog</b> or <b>nvidia</b>.</p><p><a href="/">Back</a></p></div>')
    tg = '<input type="hidden" name="telegram" value="on">' if telegram else ""
    rows = "".join(
        f'<form method="post" action="{e(action)}" class="row" style="margin:8px 0">'
        f'<input type="hidden" name="ticker" value="{e(sym)}">{tg}<button>{e(sym)}</button>'
        f'<span class="muted">{e(label)}</span></form>' for sym, label in matches)
    return page("Did you mean", f'<h1>Did you mean</h1><div class="card"><p><b>{e(raw)}</b> is not a ticker on Yahoo '
                f'Finance. Pick one:</p>{rows}<p><a href="/">Cancel</a></p></div>')


LEVELS = {
    "entry": "The price the trader suggests buying at (or selling at, if the call is to sell). "
             "If the stock is far from it right now, the advice is to wait.",
    "stop": "The price where you admit the trade was wrong and get out, so a small loss can't grow. "
            "Example: you buy at $100 with a stop at $92. If it drops to $92 you sell and lose about 8%, not more. "
            "When the call is to sell, the stop is above the price: if it climbs there, the sell call was wrong.",
    "size": "How much to buy or sell. \"Trim 25%\" means sell a quarter of the shares you own. "
            "Keeping each trade small means one wrong call can't hurt your whole portfolio.",
}

TG_BOX = ('<label class="muted" style="display:flex;gap:6px;align-items:center">'
          '<input type="checkbox" name="telegram"> Send to Telegram when done</label>')


def run_page(run: dict) -> bytes:
    e = html.escape
    body = f'<h1>{e(run["ticker"])} {badge(run)}</h1><div class="card">'
    if run["status"] == "done":
        s = run.get("stats", {})
        if run.get("plain"):
            summary = summary_html(run["plain"])
        else:
            summary = "".join(f"<p>{e(s)}</p>" for s in paragraphs(run.get("summary", "")))
        body += (f'<p><b>Rating:</b> {e(run["rating"])}</p>{summary}'
                 f'<h3>Trader\'s levels</h3><div class="p"><b>Entry:</b> {e(run.get("entry") or "-")} {explain(LEVELS["entry"])}</div>'
                 f'<div class="p"><b>Stop:</b> {e(run.get("stop") or "-")} {explain(LEVELS["stop"])}</div>'
                 f'<div class="p"><b>Size:</b> {e(run.get("sizing") or "-")} {explain(LEVELS["size"])}</div>'
                 f'<p><a href="/run/{run["id"]}/report.html"><b>Full report: analysts, debate, trader, risk team</b></a></p>'
                 f'<p class="muted">{s.get("llm_calls", 0)} LLM calls · {s.get("tokens_in", 0):,} tokens in · '
                 f'{s.get("tokens_out", 0):,} tokens out</p>'
                 f'<div class="row"><form method="post" action="/run/{run["id"]}/telegram"><button class="sec">Send to Telegram</button></form>'
                 f'<form method="post" action="/run/{run["id"]}/email"><button class="sec">Email it</button></form></div>')
    elif run["status"] == "failed":
        body += f'<p>Failed: {e(run.get("error", ""))}</p>'
    else:
        body += "<p>Working. A full run takes several minutes; this page refreshes itself.</p>"
    if run.get("notify_error"):
        body += f'<p class="muted">Last send failed: {e(run["notify_error"])}</p>'
    body += f'<p class="muted">Started {e(run["created"])} ({e(run["source"])})</p></div>'
    return page(run["ticker"], body, refresh=run["status"] in ("queued", "running"))


def track_page() -> bytes:
    entries, s = track_record()
    fmt = lambda v: "-" if v is None else f"{v:+.2f}%"  # noqa: E731
    rows = "".join(
        f'<tr><td>{html.escape(e["date"])}</td><td>{html.escape(e["ticker"])}</td><td>{html.escape(e["rating"])}</td>'
        f'<td>{html.escape(e["raw"] or "pending")}</td><td>{html.escape(e["alpha"] or "-")}</td></tr>' for e in entries)
    return page("Track record", f"""
<h1>Track record</h1>
<div class="card"><p>Each decision is scored after 5 trading days: its own return, and alpha (return minus the market index).</p>
<p><b>Approved calls:</b> {s['approved_n']} scored, average alpha {fmt(s['approved_avg_alpha'])}, beat the market {s['approved_beat_market']} times.</p>
<p><b>Rejected calls:</b> {s['rejected_n']} scored, average alpha {fmt(s['rejected_avg_alpha'])}.</p>
<p class="muted">{s['decisions']} decisions, {s['resolved']} scored. Under ~30 scored calls this is noise, not proof. One decision per ticker per day is recorded.</p></div>
<div class="card"><table><tr><th>Date</th><th>Ticker</th><th>Rating</th><th>Return</th><th>Alpha</th></tr>{rows}</table></div>""")


class Handler(BaseHTTPRequestHandler):
    def _send(self, code: int, body: bytes = b"", ctype: str = "text/html; charset=utf-8", location: str = ""):
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        team, aud = OPT.get("access_team_domain"), OPT.get("access_aud")
        if not (team and aud):
            return True  # no Access settings: rely on the port not being published (see README)
        token = self.headers.get("Cf-Access-Jwt-Assertion", "")
        return bool(token) and access_ok(token, team, aud)

    def do_GET(self):
        if not self._allowed():
            return self._send(403, b"Forbidden")
        path = unquote(urlparse(self.path).path)
        try:
            if path == "/":
                return self._send(200, home())
            if path == "/track":
                return self._send(200, track_page())
            m = re.match(r"^/run/([^/]+)(/report\.html)?$", path)
            run = load_run(m.group(1)) if m else None
            if run and m.group(2):
                f = report_file(run)
                return self._send(200, f.read_bytes()) if f.exists() else self._send(404, b"No report")
            if run:
                return self._send(200, run_page(run))
            self._send(404, b"Not found")
        except Exception:
            traceback.print_exc()
            self._send(500, b"Server error, see the add-on log")

    def do_POST(self):
        if not self._allowed():
            return self._send(403, b"Forbidden")
        path = urlparse(self.path).path
        length = min(int(self.headers.get("Content-Length") or 0), 10_000)
        form = parse_qs(self.rfile.read(length).decode("utf-8", "replace"))
        raw = form.get("ticker", [""])[0].strip()[:40]
        ticker = clean_ticker(raw)
        if path in ("/run", "/watchlist/add") and not (ticker and ticker_known(ticker)):
            matches = ticker_matches(raw) if raw else []
            return self._send(200 if matches else 400, suggest_page(path, raw, matches, "telegram" in form))
        back = "/"
        if path == "/run" and ticker:
            back = f"/run/{enqueue(ticker, 'manual', telegram='telegram' in form)['id']}"
        elif path == "/watchlist/add" and ticker:
            write_json(WATCHLIST, sorted(set(get_watchlist()) | {ticker}))
        elif path == "/watchlist/remove" and ticker:
            write_json(WATCHLIST, [t for t in get_watchlist() if t != ticker])
        elif path == "/run-watchlist":
            for t in get_watchlist():
                enqueue(t, "manual", telegram="telegram" in form)
        elif m := re.match(r"^/run/([^/]+)/(telegram|email)$", path):
            run = load_run(m.group(1))
            if run and run["status"] == "done":
                notify(run, telegram=m.group(2) == "telegram", email=m.group(2) == "email")
                back = f"/run/{run['id']}"
        elif path == "/watchlist/remove":
            return self._send(400, page("Bad ticker", "<p>Ticker: letters, digits and . - = ^ only, up to 15 characters.</p>"))
        self._send(303, location=back)

    def log_message(self, fmt, *args):  # keep the add-on log for errors, not every page view
        pass


def recover() -> None:
    """Runs cut off by a restart are marked failed, not left 'running' forever."""
    for r in all_runs(limit=10_000):
        if r["status"] in ("queued", "running"):
            r.update(status="failed", error="Interrupted by an add-on restart")
            save_meta(r)


def main() -> None:
    RUNS.mkdir(parents=True, exist_ok=True)
    export_keys()
    recover()
    threading.Thread(target=worker, daemon=True).start()
    threading.Thread(target=scheduler, daemon=True).start()
    print(f"Trading Desk on :8787, provider={OPT.get('llm_provider')}, schedule={OPT.get('run_times')}", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8787), Handler).serve_forever()


if __name__ == "__main__":
    main()
