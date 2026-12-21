# Firearena Account Switcher

Manual BlueStacks ADB tool that switches between multiple Free Fire accounts using a strict **clean-state rule**:

> Whenever a login is triggered, the system **always logs out of the active Free Fire session first** (even if the requested account is already logged in), verifies the `LOGIN` screen is visible, and only then signs in with the selected Google account and verifies the Lobby.

Built with **Python 3.11**, **ADB**, **OpenCV** template matching, **native Android UI XML** matching (for Google Sign-In / Accounts Settings), and a lightweight offline-ready **Flask** web UI.

---

## Key Features

- **Clean-state logout first:** Always logs out across Lobby, Settings, Logout confirm, pre-lobby `G LOG OUT`, and interrupted `More` / Google picker states before starting a new login.
- **Auto-launch & auto-fullscreen:** Automatically opens or brings Free Fire to front from the BlueStacks home screen. On BlueStacks Polaris (`Baklava64` / Android 16), detects `mode=freeform` floating windows, opens the window-mode dropdown, and selects **Full screen** automatically.
- **Two ways to log in (one UI):**
  1. **Saved account buttons** — one-click switching between accounts signed into BlueStacks, with local Settings nickname marker verification (`score >= 0.85`).
  2. **Fresh Google Login (Website / 2FA flow)** — dynamic email input (also exposed as `POST /api/login` for external website/backend integration), optional password held **strictly in RAM** (never saved, logged, or screenshotted), optional toggle to remove existing Google accounts from BlueStacks first (with Android 16 Settings scrolling), **auto-save** newly added accounts to local `config/accounts.json`, and **auto-refresh** account cards in the UI.
- **Human-in-the-loop pause (`WAITING_FOR_2FA`):** Never tries to bypass 2FA, OTP, or CAPTCHA. Pauses cleanly on 2FA, password prompts, age verification, or unrecognized screens (in interactive Web UI mode) with **auto-resume** plus **Continue / Cancel** buttons.
- **Brand-new Free Fire account onboarding:** Automatically handles first-time screens captured from live Free Fire India (random nickname dice / suggested unique name → `LET'S GO!` → `Inexperienced` → `START` → closes tutorial banner → exits tutorial → `QUIT` straight to Lobby), while pausing cleanly for the user at **Two-Step Age Verification**.
- **Visible taps:** Uses stationary short presses (`visible_tap`) paired with Android's `show_touches=1` so the tap dot and Google picker highlight ripple are clearly visible.
- **Privacy & safety:** Zero passwords stored anywhere, emails masked distinctly (`pl***57@example.com` / `pl***96@example.com`), file lock (`logs/switcher.lock`) + HTTP `409` prevent concurrent switches, and uses `am force-stop` instead of `pm clear` so downloaded Free Fire maps stay intact.
- **No game code modification:** Controls BlueStacks purely from the outside through standard ADB commands.

---

## Quick Walkthrough for Mentor / Reviewer

### Option A — Review Logic & Tests Immediately (No BlueStacks Needed)
```powershell
git clone https://github.com/HeerRana/bluestacks-ff-account-switcher.git
cd bluestacks-ff-account-switcher

py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt

# Runs 31 unit tests covering switching, same-account logout, auto-fullscreen,
# Fresh Login, 2FA pause/resume/cancel, Android 16 Settings scrolling, onboarding, and API guards
.\.venv\Scripts\python.exe -m pytest -v
```

### Option B — Run Live on BlueStacks + Free Fire

#### 1. BlueStacks Settings *(inside BlueStacks, NOT Windows Display Settings)*
- **Display:** `1280 × 720` (Landscape), DPI `240`
- **Advanced:** Enable **Android Debug Bridge (ADB)** and note the port (e.g., `127.0.0.1:6610`)
- Restart BlueStacks
- Install **Free Fire India** (`com.garena.game.ffi`) — or change `APP_PACKAGE` in `.env` for standard `com.dts.freefireth` / `com.dts.freefiremax`
- *(Optional)* Enable visible tap dots in BlueStacks:
  ```powershell
  & "<path-to-HD-Adb.exe>" -s 127.0.0.1:6610 shell settings put system show_touches 1
  ```

#### 2. Local Configuration (Git-Ignored)
```powershell
Copy-Item .env.example .env
Copy-Item config\accounts.example.json config\accounts.json
```
Edit `.env` to match your `ADB_PATH`, `ADB_SERIAL`, and `APP_PACKAGE`.  
Edit `config/accounts.json` with your Google account emails and labels (**no passwords**).

#### 3. Verify Connection & Capture Account Markers (One-Time Setup)
```powershell
# Confirm ADB connection, 1280x720 resolution, and current screen detection
.\.venv\Scripts\python.exe -m src.main check

# While signed into an account on Lobby or Settings, save its nickname marker PNG
.\.venv\Scripts\python.exe -m src.main capture-marker --account account_1
```
*(Markers are saved locally under git-ignored `config/markers/`.)*

#### 4. Launch the Web Button UI
```powershell
.\.venv\Scripts\python.exe -m src.main web
```
Open **http://127.0.0.1:5000** in Chrome alongside BlueStacks:
- **Test saved-account switch:** Click **Switch / Login** on another account → watch it log out first, verify `LOGIN`, pick the Google email, reach Lobby, and verify the nickname marker.
- **Test same-account rule:** Click **Switch / Login** on the account that is *already* open → confirm `"logged_out_first": true` and `"verified_account": true`.
- **Test auto-launch & auto-fullscreen:** Close Free Fire (or leave BlueStacks on its home screen) → click **Switch / Login** → watch it launch Free Fire and switch from `mode=freeform` to true `mode=fullscreen`.
- **Test Fresh Google Login & 2FA:** Use the **Fresh Google Login** card (with an account not saved in BlueStacks, or check *Remove existing Google accounts first*) → watch it enter the email, pause at `WAITING_FOR_2FA` for password/2FA/nickname setup, auto-resume into Lobby, save the new account to `config/accounts.json`, and show the new card automatically.
- **Test double-click guard:** Both buttons disable (`Switching…`) while a switch is running.

---

## REST API & CLI Reference

### Local HTTP API (for external website / platform integration)
- `GET /api/accounts` — returns sanitized accounts (masked emails + `has_marker`)
- `GET /api/status` — returns live `running`, `phase`, `waiting_for_2fa`, redacted `logs`, and `last_result` JSON
- `POST /api/switch/<account_id>` — starts a clean switch for a saved account (`202`, `404`, or `409`)
- `POST /api/login` — starts a dynamic fresh Google login:
  ```json
  {
    "email": "player@gmail.com",
    "password": null,
    "remove_old_accounts": false
  }
  ```
- `POST /api/continue` / `POST /api/cancel` — manual controls while paused at `WAITING_FOR_2FA`

### CLI Mode
```powershell
.\.venv\Scripts\python.exe -m src.main switch --account account_1
```
Exit codes: `0` = `SUCCESS`, `2` = `NEEDS_HUMAN_ACTION`, `1` = `FAILED` / `BUSY`.

---

## Project Structure

```text
bluestacks-ff-account-switcher/
├── .env.example                 # Non-secret configuration template
├── .gitignore                   # Excludes .env, accounts.json, markers, logs, .venv
├── requirements.txt             # opencv-python, numpy, flask, python-dotenv, pytest
├── README.md                    # Setup, mentor walkthrough, API & maintenance guide
├── TESTING.md                   # Automated + live BlueStacks test report & bug fixes
├── config/
│   └── accounts.example.json    # Safe placeholder account list (copy to accounts.json)
├── assets/
│   └── templates/               # Cropped 1280x720 reference PNGs
│       ├── lobby/               # settings_icon.png
│       ├── login/               # facebook_btn.png, guest_btn.png, more_btn.png,
│       │                        # google_btn.png, prelobby_logout_btn.png
│       ├── popups/              # info_confirm_btn.png, close_x_white.png
│       ├── settings/            # logout_btn.png, logout_confirm_ok.png
│       └── system/              # maximize_btn.png, fullscreen_option.png
├── src/
│   ├── main.py                  # CLI entry point (web, switch, check, capture-marker)
│   ├── config.py                # Loads/validates .env & accounts.json; auto-save helper
│   ├── logger.py                # File + console logger with idempotent email redaction
│   ├── lock.py                  # Cross-process file lock with stale-PID cleanup
│   ├── adb_client.py            # Safe ADB wrapper, XML parsers, window mode & account removal
│   ├── screen_detector.py       # OpenCV template matcher + priority state detection
│   ├── account_switcher.py      # Clean-state switcher, auto-fullscreen, fresh login & 2FA pause
│   ├── web_app.py               # Local Flask backend (threads, API endpoints, live reload)
│   └── templates/index.html     # Offline single-page web UI
└── tests/
    ├── test_screen_detect.py    # Detector, priority, Chrome exclusion, template & XML tests
    ├── test_state_machine.py    # Switching, same-account logout, auto-fullscreen, lock tests
    ├── test_fresh_login.py      # Fresh login, RAM password, 2FA, nickname setup, scrolling tests
    └── test_web_app.py          # API masking, 404, log redaction, 409 lock tests
```

---

## Updating Templates After a Game Update

1. Keep BlueStacks at `1280×720` with Free Fire fullscreen.
2. Capture a frame: `adb exec-out screencap -p > screen.png`.
3. Crop just the interior of the changed button (avoid background art where possible).
4. Replace the matching PNG under `assets/templates/`.

---

## Known Limitations

- **Fixed resolution (`1280×720`):** Changing BlueStacks resolution or DPI breaks template coordinates (the tool checks `wm size` and fails fast with a clear message).
- **Game updates & seasonal popups:** New popup styles without a white `X` close icon may require adding a template under `assets/templates/popups/`.
- **2FA / CAPTCHA / Google security alerts:** Removing and re-adding Google accounts repeatedly can trigger extra Google security prompts. By design, the tool pauses at `WAITING_FOR_2FA` instead of trying to bypass them.
- **Auto-saved account label:** Newly logged-in accounts are saved with a safe placeholder label (e.g., `Account 3 (11)`) because no OCR is used on the nickname; update `label` in local `config/accounts.json` anytime.
- **Single-emulator design:** Assumes one BlueStacks instance running one switch at a time.
- **BlueStacks Polaris `force-stop` note:** On `Baklava64` (Android 16), `am force-stop` followed by relaunch can occasionally open a floating black window; normal fresh launches recover automatically via the 2-tap **Full screen** menu.
