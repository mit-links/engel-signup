# engel-signup

Fast auto-signup script for CCC Engelsystem shifts (`https://engel.events.ccc.de`).

Instead of clicking through pages in a browser, it reads the shift's unlock time, keeps your session alive, pre-warms the TLS connection and CSRF token just before unlock, aligns timing against the server's HTTP `Date` header, and fires a single `POST` directly to the shift signup endpoint.

## Prerequisites

- Python 3.10+

## Install

Create a virtual environment and install dependencies from `requirements.txt`:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

*(If `python3-requests` and `python3-bs4` are already installed system-wide, you can skip the venv and run `python3 engel_signup.py` directly.)*

## Cookie Setup

1. Copy the example cookie file:
   ```bash
   cp cookie.txt.example cookie.txt
   chmod 600 cookie.txt
   ```
2. Log in to `https://engel.events.ccc.de` in your browser, open DevTools (`Ctrl+Shift+I`), and copy either:
   - the value of the `Cookie:` request header from the **Network** tab, or
   - the value of the `session` cookie from **Application → Cookies → `https://engel.events.ccc.de`**.
3. Paste it into `cookie.txt` (ignored by `.gitignore` — never commit it).

## Usage

Check your login, shift details, unlock time, and server clock offset without signing up:

```bash
python3 engel_signup.py <shift_id_or_url> --dry-run
```

Wait for unlock and sign up automatically:

```bash
python3 engel_signup.py <shift_id_or_url>
```

Keep a Linux laptop awake until the shift opens:

```bash
systemd-inhibit --what=sleep python3 engel_signup.py <shift_id>
```

### Optional flags

- `-a, --angeltype <id>` — specify the angel type ID (auto-detected if the shift has only one role)
- `-c, --comment "<text>"` — attach an optional private comment
- `--cookie-file <path>` — use a different cookie file instead of `cookie.txt`
- `--dry-run` — verify login, shift info, unlock time, and clock offset without signing up
