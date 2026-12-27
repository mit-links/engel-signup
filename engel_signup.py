#!/usr/bin/env python3
"""Fast auto-signup script for CCC Engelsystem shifts.

Usage:
    python3 engel_signup.py <shift_id_or_url>
    python3 engel_signup.py 6472 --dry-run
    python3 engel_signup.py 6472 --angeltype 1 --comment "see you there"

    # Keep Linux laptop awake until the shift opens:
    systemd-inhibit --what=sleep python3 engel_signup.py 6472
"""

import argparse
import re
import sys
import time
from datetime import datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# CONFIGURATION
# Put your browser's Cookie header (e.g. "session=abc123...") or just the
# value of the "session" cookie inside cookie.txt next to this script.
# ---------------------------------------------------------------------------
DEFAULT_COOKIE_FILE = Path(__file__).resolve().parent / "cookie.txt"

BASE_URL = "https://engel.events.ccc.de"
EVENT_TZ = ZoneInfo("Europe/Berlin")
KEEPALIVE_INTERVAL_SEC = 15 * 60  # refresh session every 15 minutes while waiting
PREWARM_LEAD_SEC = 5.0            # warm up TLS + refresh CSRF token 5s before unlock
MAX_ATTEMPTS = 12


def parse_shift_id(raw: str) -> int:
    """Accept either a numeric shift_id or a full Engelsystem shift URL."""
    if raw.isdigit():
        return int(raw)
    qs = parse_qs(urlparse(raw).query)
    if "shift_id" in qs and qs["shift_id"][0].isdigit():
        return int(qs["shift_id"][0])
    raise ValueError(f"Could not extract a numeric shift_id from: {raw!r}")


def load_cookie_file(cookie_file: Path) -> str:
    """Read the cookie string from cookie_file, skipping blank lines and # comments."""
    if not cookie_file.is_file():
        sys.exit(
            f"Error: Cookie file not found at {cookie_file}.\n"
            f"Create it (see cookie.txt.example) or pass --cookie-file <path>."
        )

    lines = [
        line.strip()
        for line in cookie_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
    ]
    cookie_str = "; ".join(lines)
    if not cookie_str or cookie_str == "PASTE_YOUR_COOKIE_HERE":
        sys.exit(f"Error: Please put your session cookie into {cookie_file} first.")
    return cookie_str


def build_session(cookie_str: str) -> requests.Session:
    raw = cookie_str.strip()
    if not raw or raw == "PASTE_YOUR_COOKIE_HERE":
        sys.exit("Error: Cookie is empty. Please put your session cookie into cookie.txt.")

    # Strip accidental leading "Cookie:" if copied as a full header line
    raw = re.sub(r"(?i)^cookie:\s*", "", raw).strip()

    session = requests.Session()
    session.headers.update(
        {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) EngelsystemAutoSignup/1.0",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
        }
    )

    domain = urlparse(BASE_URL).hostname
    if "=" not in raw:
        # User pasted just the raw value of the session cookie
        session.cookies.set("session", raw, domain=domain)
    else:
        for part in raw.split(";"):
            part = part.strip()
            if "=" in part:
                name, value = part.split("=", 1)
                session.cookies.set(name.strip(), value.strip(), domain=domain)

    return session


def extract_csrf(soup: BeautifulSoup, signup_form_only: bool = False) -> str | None:
    if signup_form_only:
        form = soup.select_one('form[action*="shift-entries"]')
        if form:
            inp = form.select_one('input[name="_token"]')
            if inp and inp.get("value"):
                return inp["value"]
        return None

    meta = soup.select_one('meta[name="csrf-token"]')
    if meta and meta.get("content"):
        return meta["content"]
    form = soup.select_one('form[action*="shift-entries"]')
    if form:
        inp = form.select_one('input[name="_token"]')
        if inp and inp.get("value"):
            return inp["value"]
    return None


def extract_alerts(soup: BeautifulSoup) -> list[tuple[str, str]]:
    """Return list of (level, text) for Bootstrap alerts inside #content."""
    alerts = []
    for div in soup.select("#content .alert"):
        classes = div.get("class", [])
        level = "info"
        for lvl in ("success", "danger", "warning", "info"):
            if f"alert-{lvl}" in classes:
                level = lvl
                break
        alerts.append((level, " ".join(div.get_text(" ", strip=True).split())))
    return alerts


def parse_shift_page(html: str, url: str) -> dict:
    soup = BeautifulSoup(html, "html.parser")

    logged_in = ("/login" not in url) and bool(soup.select_one('a[href*="/logout"]'))
    user_el = soup.select_one(".dropdown-user-menu .dropdown-toggle")
    username = user_el.get_text(strip=True) if user_el else None

    title_tag = soup.title.get_text(strip=True) if soup.title else ""
    title = title_tag.removesuffix(" - Engelsystem").strip()

    csrf = extract_csrf(soup)

    # Extract all angel types listed on this shift
    angeltypes: dict[int, str] = {}
    for link in soup.select('#content .list-group h3 a[href*="angeltype_id="]'):
        qs = parse_qs(urlparse(link["href"]).query)
        if "angeltype_id" in qs and qs["angeltype_id"][0].isdigit():
            aid = int(qs["angeltype_id"][0])
            angeltypes[aid] = link.get_text(strip=True)

    # Check which angeltype_ids currently have an active "Sign up" button
    open_angeltypes: set[int] = set()
    for link in soup.select('#content a[href*="shift-entries"][href*="action=create"]'):
        qs = parse_qs(urlparse(link["href"]).query)
        if "angeltype_id" in qs and qs["angeltype_id"][0].isdigit():
            open_angeltypes.add(int(qs["angeltype_id"][0]))

    # Parse future unlock timestamp from #content .alert-info (works in EN & DE)
    unlock_dt = None
    alerts = extract_alerts(soup)
    for level, text in alerts:
        if level == "info":
            for pattern, fmt in (
                (r"(\d{4}-\d{2}-\d{2})\s+(\d{2}:\d{2})", "%Y-%m-%d %H:%M"),
                (r"(\d{2}\.\d{2}\.\d{4})\s+(\d{2}:\d{2})", "%d.%m.%Y %H:%M"),
            ):
                m = re.search(pattern, text)
                if m:
                    unlock_dt = datetime.strptime(
                        f"{m.group(1)} {m.group(2)}", fmt
                    ).replace(tzinfo=EVENT_TZ)
                    break
            if unlock_dt:
                break

    return {
        "logged_in": logged_in,
        "username": username,
        "title": title,
        "csrf": csrf,
        "angeltypes": angeltypes,
        "open_angeltypes": open_angeltypes,
        "unlock_dt": unlock_dt,
        "alerts": alerts,
    }


def fetch_with_clock(session: requests.Session, url: str) -> tuple[requests.Response, float, float]:
    """GET url and return (response, server_clock_offset_sec, rtt_sec).

    server_clock_offset_sec ~= server_time - local_time.
    """
    t0 = time.time()
    resp = session.get(url, timeout=10)
    t1 = time.time()
    rtt = t1 - t0

    offset = 0.0
    date_hdr = resp.headers.get("Date")
    if date_hdr:
        try:
            server_ts = parsedate_to_datetime(date_hdr).timestamp()
            # HTTP Date has 1-second resolution (truncated), so midpoint is +0.5s
            offset = (server_ts + 0.5) - ((t0 + t1) / 2.0)
        except Exception:
            offset = 0.0

    return resp, offset, rtt


def wait_until_unlock(
    session: requests.Session,
    shift_url: str,
    target_ts: float,
    initial_csrf: str,
    initial_offset: float,
    initial_rtt: float,
) -> tuple[str, float, float]:
    """Wait until unlock time with periodic session keepalives and final pre-warm."""
    csrf = initial_csrf
    offset = initial_offset
    rtt = initial_rtt
    last_keepalive = time.time()

    # Phase 1: long wait until T - PREWARM_LEAD_SEC
    while True:
        now = time.time()
        remaining = target_ts - (now + offset)
        if remaining <= PREWARM_LEAD_SEC:
            break

        if now - last_keepalive >= KEEPALIVE_INTERVAL_SEC and remaining > 60:
            resp, offset, rtt = fetch_with_clock(session, shift_url)
            info = parse_shift_page(resp.text, resp.url)
            if not info["logged_in"]:
                sys.exit("Error: Session expired while waiting! Update your cookie file and retry.")
            if info["csrf"]:
                csrf = info["csrf"]
            last_keepalive = time.time()
            print(
                f"[{datetime.now().strftime('%H:%M:%S')}] Keepalive OK "
                f"(remaining: {remaining / 60:.1f} min, clock offset: {offset:+.2f}s)",
                flush=True,
            )

        sleep_for = min(remaining - PREWARM_LEAD_SEC, 30.0)
        if sleep_for > 0:
            time.sleep(sleep_for)

    # Phase 2: pre-warm TCP/TLS connection, refresh CSRF token, measure server clock
    resp, offset, rtt = fetch_with_clock(session, shift_url)
    info = parse_shift_page(resp.text, resp.url)
    if not info["logged_in"]:
        sys.exit("Error: Session expired right before unlock! Update your cookie file and retry.")
    if info["csrf"]:
        csrf = info["csrf"]

    print(
        f"[{datetime.now().strftime('%H:%M:%S.%f')[:-3]}] Pre-warmed! "
        f"RTT={rtt * 1000:.0f}ms, clock_offset={offset:+.2f}s. Waiting for exact unlock...",
        flush=True,
    )

    # Phase 3: precision wait so our POST arrives right at target_ts server time
    # Subtract half-RTT so the packet reaches the server right as the second ticks over
    fire_local_ts = target_ts - offset - (rtt / 2.0)
    while True:
        left = fire_local_ts - time.time()
        if left <= 0:
            break
        time.sleep(min(left, 0.05) if left > 0.02 else left)

    return csrf, offset, rtt


def submit_signup(
    session: requests.Session,
    shift_id: int,
    angeltype_id: int,
    csrf: str,
    comment: str,
) -> bool:
    """Fire the direct POST to Engelsystem's shift-entries create endpoint."""
    signup_url = (
        f"{BASE_URL}/shift-entries?action=create"
        f"&shift_id={shift_id}&angeltype_id={angeltype_id}"
    )

    for attempt in range(1, MAX_ATTEMPTS + 1):
        t0 = time.perf_counter()
        # Use files= with (None, value) to send multipart/form-data just like the HTML form
        resp = session.post(
            signup_url,
            files={
                "comment": (None, comment),
                "submit": (None, ""),
                "_token": (None, csrf),
            },
            headers={"Referer": signup_url},
            timeout=10,
            allow_redirects=True,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000

        if "/login" in resp.url:
            print("Error: Redirected to /login — session cookie is invalid or expired.")
            return False

        soup = BeautifulSoup(resp.text, "html.parser")
        alerts = extract_alerts(soup)
        new_csrf = extract_csrf(soup)
        if new_csrf:
            csrf = new_csrf

        stamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        print(f"[{stamp}] Attempt {attempt} ({elapsed_ms:.0f}ms) -> {resp.url}")
        for level, text in alerts:
            print(f"  [{level.upper()}] {text}")

        # 1. Success!
        if any(level == "success" for level, _ in alerts):
            return True

        # 2. Check if the server returned a retryable "not open yet" or CSRF mismatch
        combined = " ".join(text.lower() for _, text in alerts)
        retryable_phrases = (
            "far future",
            "becomes available",
            "fernen zukunft",
            "in der zukunft",
            "kannst dich ab",
            "erst ab",
            "token",
            "csrf",
        )
        still_on_form = bool(soup.select_one('form[action*="shift-entries"]'))

        if any(p in combined for p in retryable_phrases) or still_on_form:
            # First few retries are quick (covers ±0.5s HTTP Date rounding), then back off
            delay = 0.25 if attempt <= 4 else 0.6
            time.sleep(delay)
            continue

        # 3. Otherwise likely a permanent refusal (e.g. shift full / colliding shift)
        if any(level in ("danger", "warning") for level, _ in alerts):
            return False

        time.sleep(0.4)

    print(f"Gave up after {MAX_ATTEMPTS} attempts.")
    return False


def main() -> None:
    parser = argparse.ArgumentParser(description="Auto-sign up for a CCC Engelsystem shift.")
    parser.add_argument("shift", help="Shift ID (e.g. 6472) or full shift URL")
    parser.add_argument(
        "-a", "--angeltype", type=int, default=None,
        help="Angeltype ID (auto-detected from the shift page if omitted)",
    )
    parser.add_argument("-c", "--comment", default="", help="Optional private comment")
    parser.add_argument(
        "--cookie-file", type=Path, default=DEFAULT_COOKIE_FILE,
        help=f"Path to file containing the session cookie (default: {DEFAULT_COOKIE_FILE.name})",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Verify login, shift info, unlock time, and clock offset without signing up",
    )
    args = parser.parse_args()

    try:
        shift_id = parse_shift_id(args.shift)
    except ValueError as exc:
        sys.exit(f"Error: {exc}")

    session = build_session(load_cookie_file(args.cookie_file))
    shift_url = f"{BASE_URL}/shifts?action=view&shift_id={shift_id}"

    print(f"Checking shift {shift_id}...", flush=True)
    resp, offset, rtt = fetch_with_clock(session, shift_url)
    info = parse_shift_page(resp.text, resp.url)

    if not info["logged_in"]:
        sys.exit(f"Error: Not logged in! Double-check the cookie in {args.cookie_file}.")

    if not info["csrf"]:
        sys.exit("Error: Could not find CSRF token on the shift page.")

    print(f"Logged in as : {info['username'] or '(unknown)'}")
    print(f"Shift        : {info['title']} (id={shift_id})")
    print(f"Server clock : offset={offset:+.2f}s, RTT={rtt * 1000:.0f}ms")

    # Resolve angeltype_id
    angeltype_id = args.angeltype
    if angeltype_id is None:
        if len(info["angeltypes"]) == 1:
            angeltype_id, name = next(iter(info["angeltypes"].items()))
            print(f"Angeltype    : {name} (id={angeltype_id}, auto-detected)")
        elif len(info["angeltypes"]) > 1:
            print("Multiple angel types on this shift — re-run with -a <id>:")
            for aid, name in info["angeltypes"].items():
                print(f"  -a {aid:<4} {name}")
            sys.exit(1)
        else:
            angeltype_id = 1
            print("Angeltype    : 1 (fallback default)")
    else:
        name = info["angeltypes"].get(angeltype_id, "custom")
        print(f"Angeltype    : {name} (id={angeltype_id})")

    is_open_now = angeltype_id in info["open_angeltypes"]
    unlock_dt = info["unlock_dt"]

    if unlock_dt:
        print(f"Unlocks at   : {unlock_dt.strftime('%Y-%m-%d %H:%M:%S %Z')}")
    elif is_open_now:
        print("Status       : OPEN NOW!")
    else:
        print("Status       : Not open and no future unlock time found.")
        for level, text in info["alerts"]:
            print(f"  [{level.upper()}] {text}")
        if not args.dry_run:
            sys.exit("Stopping (shift may already be full, already joined, or require another angel type).")

    if args.dry_run:
        print("\n[DRY RUN] Everything looks good — exiting without signing up.")
        return

    csrf = info["csrf"]
    if unlock_dt and not is_open_now:
        target_ts = unlock_dt.timestamp()
        if target_ts > time.time() + offset:
            csrf, offset, rtt = wait_until_unlock(
                session, shift_url, target_ts, csrf, offset, rtt
            )

    ok = submit_signup(session, shift_id, angeltype_id, csrf, args.comment)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
