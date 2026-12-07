# Ideas

Parking lot for features and refactors that aren't ready to implement yet. Move an entry into a commit (or delete it) when you act on it.

---

## Promote device config to `/devices`, slim down `/settings`

**Status:** not started

**Motivation:** The settings page mixes three unrelated things — theme (a knob), device-to-position assignments (a domain entity with live state), and system actions (upgrade/reboot/shutdown). The device config section is the biggest part of the page and has its own polling loop for battery/connection. It's not config in the set-and-forget sense; it's a live management view for the sensor fleet.

**Sketch:**
- New route `/devices` serving a new `templates/devices.html`. Lift sections:
  - `<article>` "Device Configuration" (lines ~105–110 of current settings.html) and the supporting JS (loadDeviceConfig / renderDeviceGrid / removeDevice / saveDeviceConfig / updateDeviceStatus).
- Settings.html ends up with just Theme + System articles.
- Make the horse-diagram cells on the Recorder clickable → `/devices`. Each `.horse-pos` cell wraps in an `<a>`. Natural discovery path: sensor shows red/yellow, tap it, go fix it.
- Same nav pattern as Protocols: no top-nav link, reachable via the Recorder. Settings keeps its nav link since theme/system are still there.

**Tests:** extend `tests/test_startup.py` with `/devices` in `EXPECTED_ROUTES`. No new API surface, so no contract tests needed.

**Tradeoff:** the horse diagram on the Recorder becomes an interactive element, not just a status display. Mildly more complex HTML but it's the discovery path the user would want anyway.

---

## Fill in the user-facing doc stubs

**Status:** not started

**Motivation:** Three files under `docs/` are stubs — `getting-started.md` is 17 lines that defer to "individual component READMEs", and `field-usage.md` and `troubleshooting.md` are TODO placeholders. New users landing on the repo from `README.md` hit dead ends. The content needed is real onboarding and barn-side operation writing, not a quick 15-minute pass.

**Sketch:**
- `docs/getting-started.md` — walk through: flashing an M5StickC (cross-link to `hardware/m5stickc/README.md`), provisioning the Pi (`install.sh`), first WiFi pairing, opening the recorder and seeing a live horse diagram. Include a screenshot or two.
- `docs/field-usage.md` — the actual barnside workflow: powering on sensors, confirming connection on the diagram, running a protocol vs. manual recording, what the iteration counter means, downloading/uploading sessions afterward.
- `docs/troubleshooting.md` — sensor won't connect (WiFi handoff, battery), data not recording (UDP port, `systemctl status horse-recorder`), upgrade failures (how to read the test-gate output, rolling back), missing sessions (DATA_DIR permissions).
- After writing, update root `README.md` "What works today" list to reflect reality (protocols, themes, multi-sensor, test gate).

**Tradeoff:** it's a real writing project, not a code pass — best done in one focused session with enough barnside context to draw on, not interleaved with feature work.

---

## Firmware unit test harness (PlatformIO + Unity)

**Status:** not started

**Motivation:** Today the M5StickC firmware at `hardware/m5stickc/horse_sensor/horse_sensor.ino` has zero test coverage. That's been fine while the file was small and rarely touched, but as features accumulate (USB detection, charging state machine, future sleep modes, etc.) the risk of a silent regression grows. The Pi side has a strong test gate; firmware should too — ideally before the first bug slips through to a deployed stick.

**Sketch:**
- Migrate the project to PlatformIO (`platformio.ini` next to the `.ino`, or convert to a proper `src/main.cpp`). Keeps Arduino IDE compatibility.
- Refactor the state machine pieces (display mode, sync handling, batch buffering) into pure functions or small classes that don't directly touch `M5.Axp` / `M5.Lcd`. Hardware calls stay in the `.ino` entry points.
- Add PlatformIO `test_native` environment with Unity. Write tests for:
  - Display state transitions (plug in → on, unplug → timer reset, button press → on-with-timeout).
  - BAT message formatting (extend/contract the trailing fields).
  - Sync offset calculation.
- CI: add a second job to `.github/workflows/test.yml` running `pio test -e native`.

**Tests / Verification:** the refactor itself is the risky part — verify by running on the real sticks before/after and confirming identical UDP output for a 60s sample window.

**Tradeoff:** ~4 hours of setup + refactor. Pays off once firmware has ~2-3 more features layered on; premature today given the file is 400 lines and stable. Revisit when the next non-trivial change (e.g. sleep modes, multi-protocol support, sensor self-test) comes up.

---

## Auto-flash USB-tethered sticks (udev daemon)

**Status:** not started — manual fallback exists at `software/raspberry-pi/scripts/flash-stick.sh`.

**Motivation:** Two related pain points solved by the same mechanism. (1) If an OTA flash fails partway through (WiFi hiccup, power glitch), the stick is bricked until someone manually plugs it in and runs the flash script — defeats the point of going OTA-only. (2) A brand-new stick out of the box has no firmware and no WiFi credentials, so it can't participate in OTA at all; today this requires a manual flash. If the Pi could detect a USB-connected ESP32 and automatically flash whatever's currently checked into the firmware source, both cases collapse into "just plug it into the Pi's USB hub" — recovery and provisioning become invisible.

**Sketch:**
- udev rule (or `pyudev` watcher inside `horse_recorder`) fires on `/dev/ttyUSB*` arrival.
- Daemon checks an opt-in setting (`AUTO_USB_FLASH=true` in `.env`) before doing anything — don't want a random ESP32 plugged into the Pi getting silently reflashed.
- Optionally: probe the connected device's current firmware via serial (add a `VERSION?` command to the .ino's setup) and skip if already current. Without that probe, always reflash.
- Reuse `firmware_manager.build_bin()` to produce the .bin, then invoke the same `arduino-cli compile --upload` that `scripts/flash-stick.sh` runs.
- UI surface: when a USB device is detected, a row appears in the Settings device-config section like "New stick on /dev/ttyUSB2 — auto-flashing v1.0.4..." with a progress bar.
- First-boot provisioning falls out for free: the `config.h` Pi generates from `.env` already includes WiFi creds, so any freshly-flashed stick automatically joins the fleet.

**Tests / Verification:** unit-test the version-probe parser with a mocked serial. Real verification is manual — deliberately interrupt an OTA mid-stream to brick a stick, plug it into the Pi's USB hub, confirm it auto-recovers within ~30s and rejoins over WiFi.

**Tradeoff:** the Pi gains a background udev watcher and write permissions on `/dev/ttyUSB*` (already covered — install.sh adds the user to `dialout`). The bigger concern is "silently reflash anything plugged in" surprise, which the opt-in env flag addresses. Worth doing once OTA proves reliable enough that *failures* (rather than initial provisioning) are the primary use case — until then the manual script is fine.

---

## Split `horse_recorder.py` into Flask blueprints

**Status:** not started

**Motivation:** `software/raspberry-pi/horse_recorder.py` has grown past 1300 lines and now carries at least seven distinct concerns: the Flask app, the UDP listener / sample hot path, `BufferedRecorder`, device-config + protocols load/save/migrate logic, recording APIs, protocol CRUD, sessions/download/segment APIs, cloud upload, firmware OTA orchestration, and system upgrade/shutdown. New features make the file longer and harder to reason about. Tests already pretend at module separation (`test_protocols_api.py`, `test_recording_api.py`, `test_sessions_api.py`, `test_firmware_api.py`) — the source code should mirror that.

**Sketch:**
- Move `BufferedRecorder` and the UDP listener thread + `send_sync_broadcast` into `app/recording_io.py`.
- Convert each API surface to a Flask blueprint registered in a slimmed-down `horse_recorder.py`:
  - `app/recording.py` — `/api/start`, `/api/stop`, `/api/sync`, `/api/status`
  - `app/sessions.py` — `/api/sessions`, `/api/session_data/<f>`, `/api/recent_horses`, `/api/download*`, `/api/segment/<f>`, `_scan_sessions`
  - `app/protocols.py` — protocol CRUD + `load_protocols` / `save_protocols` / `_migrate_protocols` / `_normalize_steps` / `_find_protocol` / `DEFAULT_PROTOCOLS`
  - `app/devices.py` — `/api/device_config` + `load_device_config` / `save_device_config` / `_migrate_device_config`
  - `app/cloud.py` — `/api/cloud_status`, `/api/upload/<f>`, `/api/upload_status/<f>`, `parse_csv_for_upload`
  - `app/firmware_routes.py` — `/api/firmware*` (glue around the already-factored `firmware_manager.py`)
  - `app/system.py` — `/api/upgrade`, `/api/shutdown`, page routes
- Top-level `horse_recorder.py` becomes ~100 lines: env loading, app factory, blueprint registration, UDP listener boot, `__main__` entry.
- Update `tests/conftest.py` and the existing test files to import from the new module paths. Most tests already use `client` and `horse_recorder.recording_state` — those keep working if `horse_recorder` re-exports the right names.

**Tests / Verification:** the existing 79-test suite is the safety net. After the split: every test should still pass with no logic changes. Then run a real upgrade through the web UI + a fleet flash to confirm the integration paths still hang together.

**Tradeoff:** pure restructuring with zero functional change is the riskiest kind of PR — easy to drop a route or break an import with no symptom until production. Mitigations: do it as its own commit (no feature work mixed in), keep the diff route-level (don't simultaneously rename functions or change signatures), and gate via the existing pytest suite + a manual end-to-end pass. Best done during a quiet stretch when OTA + recording are stable; deferred indefinitely otherwise.

---

## Unify the Pi upgrade flow: `/api/upgrade` should shell out to `upgrade.sh`

**Status:** not started

**Motivation:** The web "Update Software" button (`/api/upgrade` in `horse_recorder.py`) and the SSH `upgrade.sh` script implement two independent upgrade flows. They share `git pull` / `pip install` / pre-build / restart, but `upgrade.sh` also has the test gate, runtime-state preservation (`.upgrade-backup` of `protocols.json` / `device_config.json`), self re-exec into the pulled script, sourced-guard, and abort trap — none of which the API path does. Result: the web button is a footgun. It's worked in practice only because we've been running the SSH path in parallel; the first time someone hits the web button on a fresh runtime-state divergence, they'll re-live the conflict that took us a long debugging session to diagnose earlier. Worse, every time we tweak `upgrade.sh` (test gate, prebuild, future steps) we have to remember to mirror the change in `/api/upgrade` — and we won't.

**Sketch:**
- `/api/upgrade` becomes a thin wrapper: `subprocess.run(['bash', upgrade_sh, ...], capture_output=True, timeout=600)` and returns success/error based on exit code, with the last ~800 chars of combined stdout/stderr as the error context for the UI.
- `upgrade.sh` already has step labels like `[3/5] Running tests...`. The wrapper can grep these out of the captured output and synthesize a `steps` array with the failed step name, preserving the existing UI alert shape (`Update failed at: <step>`).
- `upgrade.sh` gets a non-interactive guard: the dirty-tree `read -p "Continue?"` prompt only runs when `[ -t 0 ]`. When called from Flask (no TTY), abort cleanly with a clear error rather than hang forever.
- Delete the duplicated git/pip/prebuild logic from `horse_recorder.py:upgrade_software()` — net ~30-line reduction.

**Tests / Verification:**
- New `tests/test_upgrade_api.py` with `subprocess.run` monkey-patched: success path returns 200, failure path returns 500 with parsed step name in the body. Doesn't actually run upgrade.sh.
- Manual: trigger an upgrade from the web UI on the Pi. Verify the test gate runs (look for `[3/5] Running tests...` in the response output), runtime-state files survive a pull that touches them, and the service restarts.

**Tradeoff:** the web upgrade now takes the full 1–3 minutes (test gate + prebuild) instead of the current ~30 seconds, because today's faster path was faster only by skipping safety. That's the point — the elapsed timer we just added is exactly what makes the longer wait acceptable. One real downside: if `upgrade.sh` gets an interactive feature later, the wrapper would silently fail; the `[ -t 0 ]` guard pattern needs to be respected by every future contributor.

---

## Support M5StickS3 alongside the M5StickC Plus fleet

**Status:** in progress — steps 1–3 done; step 4 (`board_s3.cpp`) next. One StickS3 in hand; first use is the croup sensor.

**Motivation:** M5StickC Plus is EOL, and the Plus2 is listed as EOL too, so the StickS3 is M5Stack's successor. The current fleet is 5 Plus sticks plus 1 S3, so for a while the Pi has to run a mixed fleet: same packets, two firmware builds. Goal: plug a brand-new S3 into the Pi, tap once, and it joins the fleet.

**Decisions (agreed 2026-11-30):**
- **Layout:** one sketch, one `FIRMWARE_VERSION`. `horse_sensor.ino` is shared; board-specific code sits behind `board.h` in `board_plus.cpp` / `board_s3.cpp`, each file wrapped in `#if CONFIG_IDF_TARGET_ESP32` / `..._ESP32S3`. No `#if`s in the shared code. Retiring the Plus = delete `board_plus.cpp`.
- **Rate per board: Plus stays at 250 Hz, S3 runs at 400 Hz** (revised 2026-12-06; replaces "200 Hz everywhere"). The BMI270 has no 250 Hz (25/50/100/200/400/800/1600) and the MPU6886 can't do 400 (1000/N), so the only shared rates are 200 Hz and below. Dropping the Plus to 200 would cost hoof-impact peak detail and break peak comparability with existing 250 Hz sessions, and the fleet is heading to all-S3 anyway. S3 FIFO headroom at 400 Hz: 2 KB / (13 B header-mode accel+gyro frame × 400) ≈ 390 ms against the ~100+ ms drain loop, more margin than the Plus has today (1 KB / (14 B × 250) ≈ 290 ms). Plus at 500 stays rejected: its FIFO fills in ~146 ms. Cost: the Pi and analysis must never assume one rate per session (see step 2).
- **First flash = one tap (option A).** Pi detects a new S3 on USB and shows "New StickS3 detected – Set up"; never flashes silently. A factory-fresh S3 is recognisable: it enumerates as `303a:832b` "M5Stack StickS3(UiFlow2)"; any other ESP32-S3 in bootloader or running our firmware looks generic (`303a:1001`).
- **Croup position** (named 2026-12-07; was "butt"): new entry in device-config positions → `DEVICE_CONFIG_SCHEMA_VERSION` 2 + migration + horse-diagram cell between the hind legs.

**Build order:**
1. ~~Refactor Plus code behind `board.h`, no behavior change~~ (done, `55380fe`). Trialled 2026-12-07: whole fleet OTA'd to 1.1.1, screen/battery/bolt/timeout look right. No side-by-side recording with an old stick was made (none left on 1.0.x).
2. ~~Pi rate-awareness for a mixed-rate fleet~~ (Pi done; cloud `analytics.py` still hardcodes 194). `/api/segment` takes `?device=` and estimates each stick's rate from `millis_time`; the session chart plots seconds, not sample index. Still open: the chart's 10k-row cap is across all devices (pinned in `tests/test_segment_api.py`), and devices are aligned by their first sample, not by `# Sync Offsets`.
3. ~~Pi: two board types~~ (done). BAT field 8 = hardware type (`plus`/`s3`, missing → `plus`), shown as `hardware` in `/api/status`. `firmware_manager.BOARDS` maps type → FQBN + partitions; one build per type in `firmware/<board>/`, Plus image stays at `firmware/horse_sensor.bin`; `flash_fleet` builds each type once and refuses unknown types. Croup position (device config v2). `install.sh` installs M5Unified/M5GFX. The barn Pi already has core 3.3.7 with `m5stack_sticks3` + M5Unified/M5GFX: an S3 build there gets as far as `board.h`'s `#error`, so the FQBN resolves; the `default_8MB` partition name is only proven once step 4 links. Upgrade-time prebuild still builds the Plus only — add the S3 in step 4.
4. `board_s3.cpp`: firmware sends BAT field 8 (`s3`; Plus sends `plus`) via a `board.h` hook, bump `FIRMWARE_VERSION`. M5Unified (`M5.Power`, `M5.Display`), BMI270 FIFO at 400 Hz, ±16g. Raw FIFO bypasses M5Unified's axis remap (StickS3: X=+Y, Y=-X) — rotate to match the Plus frame and verify side by side. Fix the FIFO back-dating in `horse_sensor.ino` (`now - n * (SAMPLE_INTERVAL_US / 1000)`): integer ms division makes 400 Hz samples 2 ms apart instead of 2.5, so back-date in µs. Partitions: `default_8MB` (3 MB app slots with OTA; Plus stays `min_spiffs`). Turn off speaker/mic.
5. USB setup flow: S3 enumerates as `/dev/ttyACM*` (native USB Serial/JTAG, not `ttyUSB*` like the Plus). Identify new vs known by USB serial without opening the port (MAC → device ID = last 3 bytes). Two serial formats, verified 2026-12-07 on the S3 in hand (device ID `D4DFB8`): factory UiFlow2 `303a:832b` gives the MAC as plain hex plus `0000` (`14c19fd4dfb80000`); bootloader `303a:1001` (Espressif USB JTAG/serial) gives it with colons (`14:C1:9F:D4:DF:B8`). Both match the eFuse MAC from `esptool read-mac`. Our firmware should also enumerate as `303a:1001` (same peripheral), unverified. Full-image flash with the Pi's `config.h`; `--after watchdog-reset` (Zephyr notes it won't boot the new image without a power cycle). From the factory UiFlow2 firmware, esptool's auto-reset into the bootloader does NOT work: the stick dropped off USB and powered off (back on with the power button). Holding the side button ~2 s until the green LED blinks does enter the bootloader. So first-time setup must ask for the button-hold; plan the UI around it rather than as a fallback. Whether auto-reset works once our firmware is on it is still open. Update `flash-stick.sh` for `ttyACM` too.

**Check on the real S3 first (Linux laptop):**
- ~~`udevadm info /dev/ttyACM0 | grep -i serial` shows the MAC?~~ Yes, in both factory and bootloader modes (see step 5).
- `M5.Power.getVBUSVoltage()` clearly differs plugged vs unplugged? The OTA gate needs `charging: true`; M5Unified has a VBUS path for the M5PM1, unconfirmed on hardware.
- Does flashing need the button-hold every time, and does it reboot afterward? Partly answered: needed from the factory firmware (step 5). Still open once our firmware is installed, and whether it reboots itself after a flash.

**Interim:** until step 3 lands, do NOT let the Pi OTA-flash the S3 — unplug it before "Flash All Plugged-In".

**Tests / Verification:** BAT parser: 7-field BAT → `plus`, 8-field → `s3`. `firmware_manager`: mixed targets → one build per board type; unknown type refused. Device-config migration test adds the croup position. On hardware: record 5 Plus + 1 S3 and check sample spacing per board (4 ms Plus, 2.5 ms S3) and a side-by-side strap test; OTA each board type once.

**Tradeoff:** two board files to maintain until the Plus sticks retire. The BMI270 port is the real risk: different noise and filtering, so S3 data may not compare exactly with Plus data until checked side by side. Mixed rates mean every session holds 250 Hz and 400 Hz devices side by side, so anything comparing sticks has to resample first; 400 Hz also means 60% more rows and UDP packets per S3 than a Plus.
