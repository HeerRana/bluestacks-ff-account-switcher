# Firearena Account Switcher

Manual BlueStacks ADB tool that switches between multiple Free Fire accounts using a strict **clean-state rule**:

> Whenever a user triggers a login, the tool **always logs out of the active Free Fire session first** (even if the requested account is already logged in), verifies the `LOGIN` screen is visible, and only then signs in with the selected Google account and verifies the active Lobby account.

Built with Python 3.11, ADB, OpenCV template matching, native Android UI XML matching (for Google's account picker), and a lightweight offline-ready Flask web UI.

---

## Features

- **Manual button UI** at `http://127.0.0.1:5000` (one button per account, live status phase, scrolling log feed, and JSON result viewer)
- **Auto-launch & auto-fullscreen** — launches Free Fire if closed/in background, and if BlueStacks Polaris opens it in a floating `mode=freeform` window, automatically opens the window menu and selects **Full screen**
- **Strict clean logout first** across Lobby, Settings, Logout confirmation, pre-lobby `G LOG OUT`, and interrupted `More` / Google picker states
- **Visible taps** — uses short stationary presses (`visible_tap`) paired with Android's `show_touches=1` so the tap dot and Google picker highlight ripple are clearly visible
- **Zero stored passwords** — uses Google accounts already signed into BlueStacks Android Settings and picks the exact email from Android's native account picker XML
- **Privacy by design** — emails are masked in the web UI and logs (`al***@gmail.com`); real account configs and nickname markers are git-ignored
- **Identity verification** — checks each account's local Settings nickname marker PNG after reaching the Lobby
- **Safety & recovery** — file lock prevents concurrent switches, capped retries with clear errors, and pauses with `NEEDS_HUMAN_ACTION` if any 2FA/password/verification prompt or missing account occurs (never bypasses security checks)
- **Does not wipe game data** — uses `am force-stop` instead of `pm clear`, keeping downloaded Free Fire maps and resource packs intact
- **Does not modify game code** — interacts only through standard ADB screenshots, taps, and UI dumps

---

## Project Structure

```text
Firearena/
├── .env.example                 # Non-secret configuration template
├── .gitignore                   # Blocks .env, accounts.json, markers, logs, .venv
├── requirements.txt             # opencv-python, numpy, flask, python-dotenv, pytest
├── README.md                    # Setup, usage, and template maintenance guide
├── TESTING.md                   # Automated + live BlueStacks test report
├── config/
│   └── accounts.example.json    # Safe placeholder account list (copy to accounts.json)
├── assets/
│   └── templates/               # Cropped 1280x720 reference PNGs
│       ├── lobby/               # settings_icon.png
│       ├── login/               # facebook_btn.png, guest_btn.png, more_btn.png,
│       │                        # google_btn.png, prelobby_logout_btn.png
│       ├── popups/              # info_confirm_btn.png, close_x_white.png
│       └── settings/            # logout_btn.png, logout_confirm_ok.png
├── src/
│   ├── main.py                  # CLI entry point (web, switch, check, capture-marker)
│   ├── config.py                # Loads and validates .env and accounts.json
│   ├── logger.py                # File + console logger with email/secret redaction
│   ├── lock.py                  # Cross-process file lock with stale-PID cleanup
│   ├── adb_client.py            # Safe ADB wrapper (no shell=True) + XML parser
│   ├── screen_detector.py       # OpenCV template matcher + screen state priorities
│   ├── account_switcher.py      # Clean-state switcher state machine + retries
│   ├── web_app.py               # Local Flask backend for manual button control
│   └── templates/index.html     # Offline single-page web UI
└── tests/
    ├── test_screen_detect.py    # Detector, priority, template loading, XML tests
    ├── test_state_machine.py    # All required account-switching scenarios (mocked)
    └── test_web_app.py          # API masking, 404, log redaction, 409 lock tests
```

---

## Prerequisites & BlueStacks Setup

1. **Python 3.10+** (verified on Python 3.11)
2. **BlueStacks** (tested on BlueStacks Polaris / `Baklava64`, Android 16)
   - Inside **BlueStacks Settings** *(NOT Windows Display Settings)*:
     - **Display:** `1280 × 720` (Landscape), DPI `240`
     - **Advanced:** Enable **Android Debug Bridge (ADB)** and note the port (e.g., `127.0.0.1:6610`)
     - Restart BlueStacks
3. Install **Free Fire India** (`com.garena.game.ffi`) inside BlueStacks *(or update `APP_PACKAGE` in `.env` for standard `com.dts.freefireth` / `com.dts.freefiremax`)*
4. Sign your Google accounts into **BlueStacks Android Settings → Accounts**
5. Open Free Fire once per account to finish setup and reach the Lobby *(make sure the Free Fire window is **maximized fullscreen** inside BlueStacks)*

---

## Installation & Configuration

```powershell
# 1. Create virtual environment and install dependencies
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# 2. Create local config files (git-ignored)
Copy-Item .env.example .env
Copy-Item config\accounts.example.json config\accounts.json
```

Edit `.env` to match your BlueStacks `ADB_PATH`, `ADB_SERIAL`, and `APP_PACKAGE`.  
Edit `config/accounts.json` with your real account IDs, labels, and Google emails (no passwords!).

---

## Usage

### 1. Check BlueStacks Connection
```powershell
.\.venv\Scripts\python.exe -m src.main check
```

### 2. Capture Each Account's Nickname Marker (One-Time Setup)
While signed into an account and sitting on the Lobby or Settings screen:
```powershell
.\.venv\Scripts\python.exe -m src.main capture-marker --account account_1
```
This saves a cropped nickname image to the git-ignored `config/markers/<id>_settings.png` folder for exact post-login identity verification (no OCR required).

### 3. Start the Local Web Button UI (Recommended)
```powershell
.\.venv\Scripts\python.exe -m src.main web
```
Open **http://127.0.0.1:5000** in Chrome and click **Switch / Login** for any account.

### 4. CLI Switch (Optional / Platform Integration)
```powershell
.\.venv\Scripts\python.exe -m src.main switch --account account_1
```
Outputs structured JSON to stdout. Exit codes:
- `0` — `SUCCESS`
- `2` — `NEEDS_HUMAN_ACTION` (verification/CAPTCHA/missing Google account)
- `1` — `FAILED` or `BUSY`

---

## Running Automated Tests

Unit tests run without BlueStacks open:
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

---

## Updating Templates After a Game Update

If a Free Fire patch changes button artwork:
1. Keep BlueStacks at `1280×720` with Free Fire maximized fullscreen.
2. Capture a fresh screenshot with `adb exec-out screencap -p > screen.png`.
3. Crop just the interior of the changed button (avoid background art where possible).
4. Replace the matching PNG under `assets/templates/`.

---

## Known Limitations & Fragile Areas

- **Fixed resolution (`1280×720`):** Changing BlueStacks display resolution or DPI will break template coordinates (the tool checks `wm size` and fails fast with a clear message).
- **BlueStacks Polaris freeform window quirk:** On this BlueStacks build (`Baklava64`), `am force-stop` followed by relaunch can open Free Fire inside a floating black freeform window until manually maximized/reopened inside BlueStacks.
- **Game updates & seasonal popups:** New popup styles without a white `X` close icon may require adding a cropped template under `assets/templates/popups/`.
- **Security checks (2FA / CAPTCHA / password re-auth):** Repeated account switches can trigger Google verification prompts. By design, the tool pauses and returns `NEEDS_HUMAN_ACTION` instead of attempting to bypass them.
- **Single-emulator design:** Assumes one BlueStacks instance and one switch at a time (protected by `logs/switcher.lock` and Flask `409` guard).

---

## Mentor Submission Checklist

- Real `.env`, `config/accounts.json`, `config/markers/`, `logs/`, and `.venv/` are excluded via `.gitignore`.
- Before pushing to GitHub, run `git status` to verify no personal emails or screenshots are staged.
- Attach a short 2–3 minute screen-recorded demo showing the web UI switching accounts (blur emails if preferred).
