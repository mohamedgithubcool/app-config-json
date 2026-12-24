import concurrent.futures as cf
import json, os, base64, time
from pathlib import Path
from email.message import EmailMessage
from urllib.parse import urlsplit
import requests

STATE = Path(".monitor-state/state.json")
DAILY = os.getenv("DAILY_BROWSER", "").lower() == "true"

# GitHub-hosted probes can be blocked or slowed by a remote server.
# Never represent an uncertain result as a healthy URL.

def http(url):
    for attempt in range(2):
        try:
            with requests.get(url, stream=True, timeout=(10, 20),
                              headers={"User-Agent": "SmartSoft-URL-Monitor/1.0"}, allow_redirects=True) as r:
                if 200 <= r.status_code < 300:
                    return ""
                error = f"HTTP {r.status_code} {r.reason}; final URL: {r.url}"
                if r.status_code in (401, 403, 404, 410, 429):
                    return error + " (no immediate retry)"
        except requests.RequestException as e:
            error = f"{type(e).__name__}: {e}"
        if attempt < 1:
            time.sleep(10)
    return error

def browser(url):
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            try:
                page = b.new_page()
                page.set_default_timeout(8000)
                # "commit" avoids waiting for a long-running game initialization.
                response = page.goto(url, wait_until="commit", timeout=60000)
                if response and response.status >= 400:
                    return f"Browser HTTP {response.status}"
                # Wait for actual content, not the DOMContentLoaded event or innerText
                # (which can force a layout and stall on an expensive canvas/game).
                page.wait_for_function("""() => {
                    const b = document.body;
                    if (!b) return false;
                    if (b.querySelector("canvas,iframe,video,svg,img")) return true;
                    const walker = document.createTreeWalker(b, NodeFilter.SHOW_TEXT);
                    for (let node, i = 0; i < 2000 && (node = walker.nextNode()); i++) {
                        if (node.textContent.trim() && node.parentElement &&
                            !node.parentElement.closest("script,style,noscript,template,[hidden]")) return true;
                    }
                    return false;
                }""", timeout=15000)
                return ""
            finally:
                b.close()
    except Exception as e:
        # Timeouts are inconclusive, not evidence that the application is broken.
        return f"Browser: {type(e).__name__}: {str(e).splitlines()[0]}"

def status_code(error):
    import re
    match = re.search(r"\bHTTP (\d{3})\b", error or "")
    return int(match.group(1)) if match else None

def classify(http_error, browser_error, browser_checked):
    """Return (observed status, evidence). Never hide an ambiguous result."""
    h, b = status_code(http_error), status_code(browser_error)
    detail = " | ".join(filter(None, [http_error, browser_error]))
    if browser_checked and not browser_error:
        return "OK", ("HTTP probe warning: " + http_error) if http_error else ""
    if h in (404, 410) and browser_checked and b in (404, 410):
        return "DOWN", detail
    if h in (500, 502, 503, 504) and (not browser_checked or b in (500, 502, 503, 504)):
        return "DOWN", detail
    if http_error or (browser_checked and browser_error):
        return "INCONCLUSIVE", detail
    return "OK (HTTP only)", ""

def safe_oauth_error(response):
    # Only log an allow-listed OAuth error code; never log credentials or response bodies.
    try:
        code = response.json().get("error")
    except (ValueError, AttributeError):
        code = None
    known = {"invalid_client", "invalid_grant", "unauthorized_client", "invalid_request",
             "unsupported_grant_type", "invalid_scope", "access_denied", "deleted_client",
             "temporarily_unavailable"}
    return code if isinstance(code, str) and code in known else "unclassified"

def notify(lines):
    if not lines:
        return
    keys = ["GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_REFRESH_TOKEN"]
    if not all(os.getenv(k) for k in keys):
        raise RuntimeError("Configure Gmail OAuth secrets")
    token = requests.post("https://oauth2.googleapis.com/token", data={
        "client_id": os.environ[keys[0]], "client_secret": os.environ[keys[1]],
        "refresh_token": os.environ[keys[2]], "grant_type": "refresh_token"}, timeout=30)
    if not token.ok:
        raise RuntimeError(f"Gmail OAuth HTTP {token.status_code} ({safe_oauth_error(token)}). Verify the matching OAuth client and refresh token in GitHub Actions secrets.")
    msg = EmailMessage()
    msg["Subject"] = "Smart Soft — URL Monitor"
    msg["From"] = os.environ["ALERT_TO"]
    msg["To"] = os.environ["ALERT_TO"]
    msg.set_content("\n\n".join(lines))
    result = requests.post("https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
        headers={"Authorization": "Bearer " + token.json()["access_token"]},
        json={"raw": base64.urlsafe_b64encode(msg.as_bytes()).decode()}, timeout=30)
    if not result.ok:
        raise RuntimeError(f"Gmail send HTTP {result.status_code}")
    print("Gmail API alert sent", flush=True)

def main():
    old = json.loads(STATE.read_text()) if STATE.exists() else {}
    pending = old.pop("__pending__", [])
    try:
        config = json.loads(Path("config.json").read_text())
        if not isinstance(config, dict):
            raise ValueError("Expected JSON object")
        groups = {}
        for name, url in config.items():
            if not isinstance(url, str) or urlsplit(url).scheme not in ("http", "https") or not urlsplit(url).hostname:
                raise ValueError(f"Invalid URL for {name}: {url}")
            groups.setdefault(url, []).append(name)
    except Exception as e:
        print(f"::error title=Configuration::{e}", flush=True)
        try:
            notify([f"CONFIG ERROR: {e}"])
        except Exception as mail_error:
            print(f"::error title=Gmail notification::{mail_error}", flush=True)
        raise
    with cf.ThreadPoolExecutor(max_workers=3) as pool:
        results = dict(zip(groups, pool.map(http, groups)))
    # Reuse the same daily cadence but bound the runtime when several sites are slow.
    browser_results = {}
    if DAILY:
        with cf.ThreadPoolExecutor(max_workers=3) as pool:
            browser_results = dict(zip(groups, pool.map(browser, groups)))
    new, alerts = {}, []
    summary = {}
    for url, names in groups.items():
        previous = old.get(url, {})
        error = results[url]
        browser_error = previous.get("browser_error", "")
        checked = DAILY
        if checked:
            browser_error = browser_results[url]
        observed, detail = classify(error, browser_error if checked else "", checked)
        # A recent confirmed 404/410 can be re-confirmed by the current HTTP probe.
        if not checked and status_code(error) in (404, 410) and status_code(browser_error) in (404, 410):
            if time.time() - previous.get("browser_checked_at", 0) <= 26 * 3600:
                observed, detail = "DOWN", error + " | previous daily browser: " + browser_error
        previous_confirmed = previous.get("confirmed_status")
        if previous_confirmed not in ("OK", "DOWN"):
            # Migrate old state without treating old ambiguous results as confirmed outages.
            prior_problem = previous.get("problem", "")
            prior_h, prior_b = status_code(previous.get("http_error", "")), status_code(previous.get("browser_error", ""))
            previous_confirmed = "DOWN" if prior_problem and (
                prior_h in (500, 502, 503, 504) or
                (prior_h in (404, 410) and prior_b in (404, 410))
            ) else "OK"
        confirmed = previous_confirmed
        if observed == "DOWN":
            confirmed = "DOWN"
        elif observed == "OK" or (observed == "OK (HTTP only)" and not browser_error):
            confirmed = "OK"
        # Do not report HTTP-only success as recovery after a browser failure.
        if observed == "OK (HTTP only)" and browser_error:
            observed = "INCONCLUSIVE"
            detail = "HTTP OK; previous daily browser: " + browser_error
        if confirmed != previous_confirmed:
            alerts.append(f"{'ALERT' if confirmed == 'DOWN' else 'RECOVERED'}\nApps: {', '.join(names)}\nURL: {url}\nError: {detail or 'None'}")
        new[url] = {"problem": detail if confirmed == "DOWN" else "",
                    "confirmed_status": confirmed, "observed_status": observed,
                    "browser_error": browser_error, "http_error": error,
                    "browser_checked_at": time.time() if checked else previous.get("browser_checked_at", 0)}
        summary[observed] = summary.get(observed, 0) + len(names)
        print(f"{', '.join(names)}: {observed}" + (f" — {detail}" if detail else ""), flush=True)
    print("Summary: " + ", ".join(f"{k}={v}" for k, v in sorted(summary.items())), flush=True)
    STATE.parent.mkdir(exist_ok=True)
    new["__pending__"] = list(dict.fromkeys(pending + alerts))
    STATE.write_text(json.dumps(new, indent=2))
    try:
        notify(new["__pending__"])
    except Exception as e:
        # The cache save step runs even if this job fails, preserving unsent alerts.
        print(f"::error title=Gmail notification::{e}", flush=True)
        print(f"Monitoring finished; {len(new['__pending__'])} alerts pending. Gmail delivery failed.", flush=True)
        raise
    new["__pending__"] = []
    STATE.write_text(json.dumps(new, indent=2))

if __name__ == "__main__":
    if os.getenv("EMAIL_TEST") == "true":
        notify(["Gmail API test — Smart Soft URL Monitor"])
    else:
        main()
