"""Self-checks: python -m pytest trading_desk/test_app.py"""

import base64
import json
import os
import tempfile
import threading
import time
import urllib.request
from datetime import datetime
from http.server import ThreadingHTTPServer

os.environ["DESK_DATA"] = tempfile.mkdtemp()

from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import padding, rsa  # noqa: E402

import app  # noqa: E402

# No Yahoo calls in tests: every well-formed symbol is known except GOOGLE.
REAL_MATCHES = app.ticker_matches
app.ticker_known = lambda t: t != "GOOGLE"
app.ticker_matches = lambda q: [("GOOG", "Alphabet Inc. · NASDAQ")] if q.lower() == "google" else []


def test_clean_ticker():
    assert app.clean_ticker(" nvda ") == "NVDA"
    assert app.clean_ticker("teva.ta") == "TEVA.TA"
    assert app.clean_ticker("BTC-USD") == "BTC-USD"
    for bad in ("", "../etc", "A B", "<script>", "X" * 16):
        assert app.clean_ticker(bad) is None


def test_verdict():
    assert app.verdict("Buy") == app.verdict("Overweight") == "APPROVED"
    assert app.verdict("Hold") == app.verdict("Sell") == app.verdict("Underweight") == "REJECTED"
    assert app.verdict("REVIEW") == "REVIEW"


def test_field():
    plan = "**Action**: Buy\n\n**Entry Price**: 189.5\n\n**Stop Loss**: not provided"
    assert app.field(plan, "Entry Price") == "189.5"
    assert app.field(plan, "Stop Loss") == "not provided"
    assert app.field(plan, "Position Sizing") == ""


def test_is_due():
    fired = set()
    mon = datetime(2026, 12, 14, 16, 45)
    key = app.is_due(mon, ["16:45"], fired)
    assert key == "2026-12-14 16:45"
    fired.add(key)
    assert app.is_due(mon, ["16:45"], fired) is None  # fires once per slot
    assert app.is_due(datetime(2026, 12, 13, 16, 45), ["16:45"], set()) is None  # Sunday
    assert app.is_due(datetime(2026, 12, 14, 16, 46), ["16:45"], set()) is None
    assert app.is_due(datetime(2026, 12, 14, 14, 30), ["14:30"], set(), ["mon"])  # Monday-only
    assert app.is_due(datetime(2026, 12, 15, 14, 30), ["14:30"], set(), ["mon"]) is None  # Tuesday


def test_pct():
    assert app.pct("+2.3%") == 2.3
    assert app.pct("-0.5%") == -0.5
    assert app.pct(None) is None


def _jwt(key, claims, kid="k1"):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()  # noqa: E731
    head = enc({"alg": "RS256", "kid": kid})
    body = enc(claims)
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}." + base64.urlsafe_b64encode(sig).rstrip(b"=").decode()


def test_access_ok():
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    keys = lambda team, kid: key.public_key()  # noqa: E731
    team, aud = "gil.cloudflareaccess.com", "aud123"
    good = {"aud": [aud], "iss": f"https://{team}", "exp": time.time() + 60}
    assert app.access_ok(_jwt(key, good), team, aud, key_for=keys)
    assert not app.access_ok(_jwt(other, good), team, aud, key_for=keys)  # wrong signer
    assert not app.access_ok(_jwt(key, {**good, "aud": ["x"]}), team, aud, key_for=keys)
    assert not app.access_ok(_jwt(key, {**good, "exp": time.time() - 1}), team, aud, key_for=keys)
    assert not app.access_ok(_jwt(key, {**good, "iss": "https://evil"}), team, aud, key_for=keys)
    assert not app.access_ok("garbage", team, aud, key_for=keys)


def test_web_smoke():
    app.RUNS.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    post = lambda p, d: urllib.request.urlopen(base + p, data=d.encode())  # noqa: E731
    assert b"Trading Desk" in urllib.request.urlopen(base + "/").read()
    post("/watchlist/add", "ticker=nvda")
    assert app.get_watchlist() == ["NVDA"]
    r = post("/run", "ticker=aapl")  # queued; no worker thread in tests
    assert "/run/AAPL_" in r.url and b"queued" in r.read()
    assert app.JOBS.qsize() == 1
    try:
        post("/run", "ticker=../x")
        raise AssertionError("bad ticker accepted")
    except urllib.error.HTTPError as e:
        assert e.code == 400
    assert b"Track record" in urllib.request.urlopen(base + "/track").read()
    try:
        urllib.request.urlopen(base + "/run/..%2F..%2Fetc")
        raise AssertionError("path escape served")
    except urllib.error.HTTPError as e:
        assert e.code == 404
    app.recover()
    assert all(r["status"] == "failed" for r in app.all_runs())
    srv.shutdown()


def test_readability_helpers():
    text = "Reduce exposure. For holders, trim to 50%; keep a stop at 123.88. Time horizon: 4-8 weeks."
    assert app.paragraphs(text) == ["Reduce exposure.", "For holders, trim to 50%; keep a stop at 123.88.",
                                    "Time horizon: 4-8 weeks."]
    assert app.to_plain_text("### The call\n**Hold** for now") == "The call\nHold for now"


def test_plain_summary_and_page():
    class Msg:
        text = " ### The call\nDon't buy yet. "

    class LLM:
        def invoke(self, prompt):
            assert "123.88" in prompt and "English" in prompt
            return Msg()

    state = {"final_trade_decision": "**Executive Summary**: stop at 123.88", "trader_investment_plan": ""}
    plain = app.plain_summary(LLM(), state)
    assert plain == "### The call\nDon't buy yet."
    run = {"id": "NVDA_20261213_184549", "ticker": "NVDA", "status": "done", "rating": "Hold",
           "verdict": "REJECTED", "plain": plain + "\n<script>x</script>", "created": "2026-12-13T18:45:49",
           "source": "manual"}
    html_page = app.run_page(run).decode()
    assert "<h3>The call</h3>" in html_page and "<script>x" not in html_page  # model output is escaped
    assert app.message_text(run).startswith("❌ NVDA: REJECTED (Hold)\n\nThe call\n")


def test_telegram_reason():
    class R:
        ok, status_code = False, 400

        def json(self):
            return {"ok": False, "description": "Bad Request: chat not found"}

    try:
        app.telegram_check(R())
        raise AssertionError("no error raised")
    except RuntimeError as e:
        assert str(e) == "HTTP 400 Bad Request: chat not found"


def test_telegram_cut_keeps_link():
    app.OPT["public_url"] = "https://trading.example.org"
    try:
        run = {"id": "NVDA_20261213_193151", "ticker": "NVDA", "verdict": "REJECTED", "rating": "Hold",
               "plain": "\n".join(f"line {i} " + "x" * 80 for i in range(100))}
        text = app.message_text(run, limit=4000)
        assert len(text) <= 4000
        assert text.splitlines()[1] == "https://trading.example.org/run/NVDA_20261213_193151"
        assert text.endswith("attached report.]") and "\nline 9 " in text
        assert len(app.message_text(run)) > 4000  # email gets the full text
    finally:
        app.OPT.pop("public_url")


def test_telegram_html():
    md = "### 🎯 The **call**\n- Buy below **$124.30** <now> & wait\n**NVDA: REJECTED**"
    out = app.telegram_html(md)
    assert out == "<b>🎯 The call</b>\n• Buy below <b>$124.30</b> &lt;now&gt; &amp; wait\n<b>NVDA: REJECTED</b>"
    run = {"id": "X_20261213_000000", "ticker": "X", "verdict": "APPROVED", "rating": "Buy", "plain": md}
    assert app.message_text(run, telegram=True).startswith("✅ <b>X: APPROVED</b> (Buy)")
    assert "**" not in app.message_text(run) and "<b>" not in app.message_text(run)  # email: plain


def test_explanations():
    md = ("### 📍 Key prices\n- Stop at **$128.5**.\n? If it rises to **$128.5**, you exit <now>.\n"
          "- Plain bullet.\n### 🔄 Next\nA paragraph.\n? Why it matters.")
    out = app.summary_html(md)
    assert out.startswith("<h3>📍 Key prices</h3><ul><li>Stop at <b>$128.5</b>. <details")
    assert "you exit &lt;now&gt;.</div></details></li><li>Plain bullet.</li></ul>" in out
    assert out.endswith('<div class="p">A paragraph. ' + app.explain("Why it matters.") + "</div>")
    run = {"id": "X_20261213_000000", "ticker": "X", "verdict": "REJECTED", "rating": "Sell", "plain": md}
    assert "you exit" not in app.message_text(run, telegram=True)   # Telegram stays short
    assert "you exit" in app.message_text(run)                      # email keeps it
    page = app.run_page({**run, "status": "done", "created": "2026-12-13T20:37:04", "source": "manual"}).decode()
    assert page.count('<details class="q">') == 5  # 2 from the summary + entry, stop, size


def test_telegram_checkbox():
    app.RUNS.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    on = urllib.request.urlopen(base + "/run", data=b"ticker=msft&telegram=on").url.rsplit("/", 1)[1]
    off = urllib.request.urlopen(base + "/run", data=b"ticker=aapl").url.rsplit("/", 1)[1]
    assert app.load_run(on)["telegram"] is True and app.load_run(off)["telegram"] is False
    assert b'name="telegram"' in urllib.request.urlopen(base + "/").read()
    srv.shutdown()


def test_ticker_suggestions():
    class FakeSearch:
        def __init__(self, q, **kw):
            self.quotes = [{"symbol": "NVDA", "shortname": "NVIDIA  Corporation ", "exchDisp": "NASDAQ", "quoteType": "EQUITY"},
                           {"symbol": "SNVDA=F", "shortname": "NVIDIA future", "quoteType": "FUTURE"},
                           {"symbol": "<bad>", "quoteType": "EQUITY"}]
    real, app.yf.Search = app.yf.Search, FakeSearch
    try:
        assert REAL_MATCHES("nvidia") == [("NVDA", "NVIDIA Corporation · NASDAQ")]
    finally:
        app.yf.Search = real
    app.RUNS.mkdir(parents=True, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), app.Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    r = urllib.request.urlopen(base + "/run", data=b"ticker=google&telegram=on")
    body = r.read().decode()
    assert r.status == 200 and "Did you mean" in body and 'value="GOOG"' in body and 'name="telegram"' in body
    assert not any(x["ticker"] == "GOOGLE" for x in app.all_runs())
    picked = urllib.request.urlopen(base + "/run", data=b"ticker=GOOG&telegram=on").url.rsplit("/", 1)[1]
    assert app.load_run(picked)["ticker"] == "GOOG" and app.load_run(picked)["telegram"] is True
    srv.shutdown()
