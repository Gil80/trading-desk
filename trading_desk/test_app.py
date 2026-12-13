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
