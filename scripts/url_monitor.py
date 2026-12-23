import concurrent.futures as cf
import json, os, smtplib, ssl, time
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
    user, password = os.getenv("SMTP_USER"), os.getenv("SMTP_PASSWORD")
    if not user or not password:
        raise RuntimeError("Configure SMTP_USER and SMTP_PASSWORD in GitHub Actions Secrets")
    msg = EmailMessage()
    msg["Subject"] = "Smart Soft — URL Monitor"
    msg["From"] = user
    msg["To"] = os.environ["ALERT_TO"]
    msg.set_content("\n\n".join(lines))
    for port in (587, 465):
        try:
            context = ssl.create_default_context()
            client = smtplib.SMTP("smtp.gmail.com", port, timeout=30) if port == 587 else smtplib.SMTP_SSL("smtp.gmail.com", port, timeout=30, context=context)
            with client as smtp:
                if port == 587:
                    smtp.ehlo()
                    smtp.starttls(context=context)
                    smtp.ehlo()
                smtp.login(user.strip(), password.replace(" ", "").strip())
                smtp.send_message(msg)
                print("SMTP alert sent", flush=True)
                return
        except (OSError, smtplib.SMTPException) as e:
            print(f"SMTP port {port}: {type(e).__name__}: {e}", flush=True)
    raise RuntimeError("SMTP delivery failed on both ports")

def main():
    old = json.loads(STATE.read_text()) if STATE.exists() else {}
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
        if DAILY or not previous or (error and not previous.get("http_error")):
            browser_error = browser(url)
            if browser_error:
                time.sleep(10)
                browser_error = browser(url)
                if browser_error:
                    time.sleep(20)
                    browser_error = browser(url)
        # A successful browser load can distinguish bot-blocked HTTP probes.
        if error and not browser_error and not error.startswith("HTTP 429"):
            print(f"HTTP probe warning (browser loaded): {url}: {error}")
            error = ""
        problem = " | ".join(filter(None, [error, browser_error]))
        status = bool(problem)
        if status != bool(previous.get("problem")):
            alerts.append(f"{'ALERT' if status else 'RECOVERED'}\nApps: {', '.join(names)}\nURL: {url}\nError: {problem or 'None'}")
        new[url] = {"problem": problem, "browser_error": browser_error, "http_error": results[url]}
        print(f"{', '.join(names)}: {problem or 'OK'}", flush=True)
    notify(alerts)
    STATE.parent.mkdir(exist_ok=True)
    STATE.write_text(json.dumps(new, indent=2))

if __name__ == "__main__":
    main()
