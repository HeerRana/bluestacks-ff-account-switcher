# Testing Report — Firearena Account Switcher

## 1. Automated Unit Tests (`pytest`)

Run with:
```powershell
.\.venv\Scripts\python.exe -m pytest -v
```

**Result:** `32 passed`

| Area | Test Case | Status |
| --- | --- | --- |
| Screen Detection | Google picker detected by foreground package (`com.google.android.gms`) | PASSED |
| Screen Detection | Chrome (`com.android.chrome`) is NOT mistaken for Google picker | PASSED |
| Screen Detection | Priority order prefers `SETTINGS` over `POPUP` | PASSED |
| Screen Detection | Blank/unrecognized screen returns `UNKNOWN` | PASSED |
| Screen Detection | All real `1280×720` templates load cleanly (including `system/` fullscreen menu templates) | PASSED |
| Screen Detection | XML parser finds exact email node center (case-insensitive) | PASSED |
| State Machine | Other account logged in → logout → verify → login → verify → `SUCCESS` | PASSED |
| State Machine | Same account logged in → **still logs out first** → verify → login → `SUCCESS` | PASSED |
| State Machine | Expired session / already on `LOGIN` screen → clean login → `SUCCESS` | PASSED |
| State Machine | Interrupted on pre-lobby (`G LOG OUT`) + stacked popups → recovers → `SUCCESS` | PASSED |
| State Machine | Game closed/crashed → launches app → completes switch → `SUCCESS` | PASSED |
| State Machine | Freeform floating window → opens window menu → taps **Full screen** → `SUCCESS` | PASSED |
| Fresh Login & 2FA | Android `input text` escaping for spaces and shell characters | PASSED |
| Fresh Login & 2FA | EditText / email / 2FA keyword XML detection helpers | PASSED |
| Fresh Login & 2FA | Logout first → optional remove old Google accounts → email + RAM-only password → `WAITING_FOR_2FA` → auto-resume → Lobby `SUCCESS` (zero password/email leak) | PASSED |
| Fresh Login & 2FA | Operator cancels during `WAITING_FOR_2FA` → returns `CANCELLED` | PASSED |
| Fresh Login & 2FA | Brand-new Free Fire account nickname/tutorial setup → waits until Lobby → `SUCCESS` | PASSED |
| Fresh Login & 2FA | Auto-save newly logged-in account avoids duplicates and stores zero passwords | PASSED |
| Fresh Login & 2FA | Interactive switch pauses cleanly on unknown screens and auto-resumes | PASSED |
| Fresh Login & 2FA | Scrolling lookup finds Google accounts below Android 16 `Preferred service` | PASSED |
| Onboarding | Auto-clicks random nickname dice + `LET'S GO!`, `Inexperienced`, `START`, pauses at Age Verification, then closes tutorial banner, exits, and taps `QUIT` to reach Lobby | PASSED |
| Fresh Login & 2FA | `POST /api/login` validation (`400`), password redaction, `/api/continue`, `/api/cancel` | PASSED |
| State Machine | Repeated logout failure → stops after `MAX_RETRIES` → `FAILED` | PASSED |
| State Machine | Missing Google account → pauses with `NEEDS_HUMAN_ACTION` | PASSED |
| State Machine | Nickname marker mismatch → retries and returns `FAILED` | PASSED |
| State Machine | `OPEN_MORE` explicitly taps `more_btn.png` even if `facebook_btn.png` scored higher | PASSED |
| State Machine | Busy lock → returns `BUSY` without tapping screen | PASSED |
| Web UI API | HTML and `/api/accounts` mask emails (no raw emails exposed) | PASSED |
| Web UI API | Unknown account returns `404` | PASSED |
| Web UI API | Background switch streams redacted logs and returns JSON result | PASSED |
| Web UI API | Concurrent switch request returns `409` | PASSED |

---

## 2. Live Integration Tests (BlueStacks Polaris / Free Fire India `1280×720`)

| Scenario | Tested Live? | Result | Notes |
| --- | --- | --- | --- |
| Health check (`python -m src.main check`) | Yes | **PASS** | Connected `127.0.0.1:6610`, verified `1280×720`, detected `LOGIN` (`1.000`) and `LOBBY` (`0.997`) |
| Another account logged in (`account_1 → account_2`) | Yes | **PASS** (`41.36s`, attempt 1) | Logged out via Settings → `LOGOUT_CONFIRM` → verified `LOGIN` → picked Google account → dismissed `INFORMATION` popup → reached Lobby |
| Same account logged in (`account_2 → account_2`) | Yes | **PASS** (`50.19s`, attempt 1) | Enforced full logout first (`logged_out_first: true`), re-logged into `account_2`, marker verified (`score=1.000`) |
| Cross-account return (`account_2 → account_1`) | Yes | **PASS** (`43.30s`, attempt 1) | Full logout first (`logged_out_first: true`), logged into `account_1`, marker verified (`score=1.000`) |
| Interrupted / popup dismissal | Yes | **PASS** | Dismissed `INFORMATION` (`1.000`), `AWESOME REWARDS` (`1.000`), and `NEWBIE CORNER` (`0.926`) popups during template calibration and live login |
| Log privacy / email masking | Yes | **PASS** | All logs show masked format (`he***@gmail.com`); zero passwords stored anywhere |
| Game closed / crash recovery | Unit-tested + Partial live | **PASS (unit)** / Caveat on live | On BlueStacks Polaris (`Baklava64`), `am force-stop` followed by relaunch can reopen Free Fire in a floating black freeform window until manually maximized/reopened inside BlueStacks |
| Login/logout failure retry cap | Unit-tested | **PASS (unit)** | Capped retries and clean `FAILED` exit verified without infinite loops |
| Missing Google account / verification pause | Unit-tested | **PASS (unit)** | Stops cleanly with `NEEDS_HUMAN_ACTION` without bypassing security checks |

---

## 3. Issues Caught & Fixed During Live Testing

1. **Non-default ADB port & package name:** Discovered BlueStacks Polaris uses `127.0.0.1:6610` and Free Fire India uses `com.garena.game.ffi`.
2. **Android 16 `dumpsys` format:** Switched `get_foreground_package()` from `dumpsys window windows` to `dumpsys window` so focus detection works reliably.
3. **False popup-X click on `More` dialog:** Restricted `POPUP` dismissal in `_login_and_verify()` until after selecting a Google account so `close_x_white.png` cannot prematurely close `Switch Login Account`.
4. **Auth transition grace period:** Added a 5-poll grace period when `LOGIN` remains briefly visible right after picking a Google account.
5. **Cold-boot patience:** Increased `unknown_streak` recovery threshold (`8 → 16`) and default `ACTION_TIMEOUT_SEC` (`45 → 75s`).
6. **Removed redundant Lobby screenshot:** Passed the already-captured Lobby frame into `_verify_active_account()` to save ~1.6s per switch.
7. **`OPEN_MORE` tapping Facebook button + Chrome misdetected as Google picker:** During manual Web UI testing, `match_any()` occasionally returned `facebook_btn.png` with a fractionally higher score than `more_btn.png`, causing `OPEN_MORE` to tap **Sign in with Facebook** and open `m.facebook.com` in Chrome (which was also mistakenly classified as `GOOGLE_PICKER`). Fixed by explicitly matching `login/more_btn.png` and `login/google_btn.png` before tapping, and restricting `GOOGLE_PICKER` detection strictly to `com.google.android.gms`. Added two regression tests.
