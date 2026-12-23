import concurrent.futures as cf
import json, os, base64, time
from pathlib import Path
from email.message import EmailMessage
from urllib.parse import urlsplit
import requests
from playwright.sync_api import sync_playwright

STATE = Path(".monitor-state/state.json")
DAILY = os.getenv("DAILY_BROWSER", "").lower() == "true"

def http(url):
    for attempt in range(3):
        try:
            with requests.get(url, stream=True, timeout=(10, 20),
                              headers={"User-Agent": "SmartSoft-URL-Monitor/1.0"}, allow_redirects=True) as r:
                if 200 <= r.status_code < 300:
                    return ""
                error = f"HTTP {r.status_code} {r.reason}; final URL: {r.url}"
                if r.status_code == 429:
                    return error + " (rate limited; no immediate retry)"
        except requests.RequestException as e:
            error = f"{type(e).__name__}: {e}"
        if attempt < 2:
            time.sleep(15 * (attempt + 1))
    return error

def browser(url):
    try:
        with sync_playwright() as p:
            b = p.chromium.launch(headless=True)
            page = b.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            response = page.goto(url, wait_until="domcontentloaded", timeout=30000)
            page.wait_for_timeout(5000)
            if response and response.status >= 400:
                return f"Browser HTTP {response.status}"
            visible = page.locator("body").evaluate("""b => !!(b.innerText.trim() || b.querySelector('canvas,iframe,video,svg,img'))""")
            if not visible:
                return "Browser: apparently blank page; " + "; ".join(errors[:3])
            return ""
    except Exception as e:
        return f"Browser: {type(e).__name__}: {e}"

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
        raise RuntimeError(f"Gmail OAuth HTTP {token.status_code}")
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
        notify([f"CONFIG ERROR: {e}"])
        raise
    with cf.ThreadPoolExecutor(max_workers=3) as pool:
        results = dict(zip(groups, pool.map(http, groups)))
    new, alerts = {}, []
    for url, names in groups.items():
        previous = old.get(url, {})
        error = results[url]
        browser_error = previous.get("browser_error", "")
        checked = DAILY or not previous or (error and not previous.get("http_error"))
        if checked:
            browser_error = browser(url)
            if browser_error:
                time.sleep(10)
                browser_error = browser(url)
                if browser_error:
                    time.sleep(20)
                    browser_error = browser(url)
        # A successful browser load can distinguish bot-blocked HTTP probes.
        if checked and error and not browser_error:
            print(f"HTTP probe warning (browser loaded): {url}: {error}")
            error = ""
        problem = " | ".join(filter(None, [error, browser_error]))
        ambiguous = any(x in problem for x in ("HTTP 403", "HTTP 429", "HTTP 404")) and not any(x in problem for x in ("HTTP 500", "HTTP 502", "HTTP 503", "HTTP 504"))
        if ambiguous:
            print(f"INCONCLUSIVE: {url}: {problem}", flush=True)
            problem = previous.get("problem", "")
        status = bool(problem)
        if status != bool(previous.get("problem")):
            alerts.append(f"{'ALERT' if status else 'RECOVERED'}\nApps: {', '.join(names)}\nURL: {url}\nError: {problem or 'None'}")
        new[url] = {"problem": problem, "browser_error": browser_error, "http_error": results[url]}
        print(f"{', '.join(names)}: {problem or 'OK'}", flush=True)
    STATE.parent.mkdir(exist_ok=True)
    new["__pending__"] = list(dict.fromkeys(pending + alerts))
    STATE.write_text(json.dumps(new, indent=2))
    notify(new["__pending__"])
    new["__pending__"] = []
    STATE.write_text(json.dumps(new, indent=2))

if __name__ == "__main__":
    if os.getenv("EMAIL_TEST") == "true":
        notify(["Gmail API test — Smart Soft URL Monitor"])
    else:
        main()
