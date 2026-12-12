# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and this project adheres
to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

HACS shows the GitHub Release notes in its own interface; this file mirrors them
for anyone browsing the repository directly.

## [Unreleased]

## [0.1.12-gs1] - 2026-12-12

Fork release. v0.1.11-gs1 shut the generator off about 90–106 seconds after
every Home Assistant start. The deferred `appSteamTime` write omitted
`appSteamStatus`, and a steam block without that field is treated as off.
A start from the wall panel, with no Home Assistant write, kept running.

### Fixed

- The start publish carries `appSteamStatus: true`, the program, the session
  length, and the target temperature together. The deferred write at 90
  seconds is gone.
- Changing session minutes or target temperature while steam is running sends
  `appSteamStatus: true` and the selected program with the new value. It is
  not sent when the generator is off. Turning steam off, or a read that shows
  it off, still cancels any queued settings write.

## [0.1.11-gs1] - 2026-12-08

Fork release. v0.1.10-gs1 turned the generator back on after it had been
switched off. The deferred session write still contained `appSteamStatus:
true`, and the status check at 25 seconds kept those writes queued when it
saw `0000`.

### Fixed

- Session length and target temperature writes no longer include
  `appSteamStatus`. Only the steam switch sends start or stop.
- Turning steam off cancels every deferred, settle, and retry task.
- A shadow read that shows steam off does the same, including the 25-second
  status check. A deferred write also checks the latest status and aborts
  if steam is off.

### Added

- Diagnostic **Steam alert code** sensor (`deviceSteamAlert`, raw hex).
  pedantique and keepir do not document this field.
- **Generator water** (`deviceSteamH20`) was already exposed. It is now
  diagnostic. pedantique describes it as a generator-tank bool and leaves the
  polarity (present vs low-water) unconfirmed; it is not documented as the
  auto-flush. Changes in either field are logged at WARNING with a timestamp.

## [0.1.10-gs1] - 2026-12-08

Fork release. Session time from v0.1.9-gs1 stuck (`41` → `0029`). Target
temperature did not: `113 °F` left `deviceSteamTemp` at `830` (115 °F). That
write was published immediately after the time confirm read, which connects
as the wall unit and knocks it offline. The retry 45 seconds later was only
an INFO line, so it did not show in Home Assistant's default log.

### Fixed

- A temperature write waits until 15 seconds after the last shadow read.
- `appSteamTemp` is still `(°F − 32) × 10` (113 °F → 810), not Celsius and not
  a different field. The first payload matches the reported value's type. If
  the generator ignores it, attempt 2 sends 4-digit decimal (`0810`) and
  attempt 3 sends 4-digit hex (`032A`). The exact wire value is a warning.
- Scheduling the next attempt is a warning too, so a missing retry is visible
  without raising the logger.

## [0.1.9-gs1] - 2026-12-08

Fork release. v0.1.8-gs1 wrote a neighbor minute first (41 requested, 42
applied as `002A`) and the real write two seconds later was ignored. A single
write of the real value is accepted even when that value is already desired.

### Fixed

- Session length and target temperature are one write of the real value, with
  `appSteamStatus: true`. A confirm mismatch resends that same value. There is
  no neighbor or nudge write.
- A confirm mismatch is a warning, so it shows in Home Assistant's default log.
  The `t+` trace of each write and read stays at INFO. Set
  `logger: custom_components.mrsteam: info` to see it. Each finished attempt
  also logs one INFO summary line.

## [0.1.8-gs1] - 2026-12-08

Fork release. v0.1.7-gs1 wrote session time about 23–35 seconds after start;
the generator ignored those writes. Writes at about 2 minutes and later were
applied. Shadow reads connect as the wall unit and knock it off AWS IoT, so
they are now rare.

### Fixed

- After start, scheduled polls return cached state for 90 seconds. One status
  read runs at about 25 seconds. Session length is written at 90 seconds:
  neighbor value, 2 second gap, real `appSteamTime`, 15 seconds with no reads,
  one confirm read, and a second read 10 seconds later if needed. A miss waits
  45 seconds and retries, up to 3 attempts.
- The same quiet confirm is used for target temperature (`appSteamTemp` nudged
  by 10 raw, which is 1 °F) and for changes made while steam is already running.
  A change in the first 90 seconds waits for the start task and uses the latest
  value. Temperature is still skipped when the generator already reports it.
- Each write, read, and match/mismatch is logged at INFO with the clock time
  and seconds since start.

## [0.1.7-gs1] - 2026-12-08

Fork release. Replaces the session-time behavior in 0.1.6-gs1: the generator
ignores `appSteamTime` when it is sent with the start command.

### Fixed

- Session length is applied only after `deviceSteamStatus` is `0001`. The
  integration polls every 2 seconds for up to 30 seconds, writes a neighboring
  `appSteamTime`, waits 1.5 seconds, then writes the real length (4-digit hex
  minutes), and retries that pair once if `deviceSteamTime` does not match.
  The start service returns as soon as `appSteamStatus` and `appProgram` are
  published. `appSteamStatus: true` is included on every time write.
- Turning steam off still waits for the generator to report off, and sends
  stop once more if the confirming read shows it running.

### Added

- **Session minutes** number, default 60, range 1–60, restored across restarts.
  It is no longer parsed from the program name. Changing it while steam is
  running pushes the new length (and restarts the timer at that full value).
- **Target temperature** number, 70–120 °F, step 1. It shows the program
  setpoint (`deviceSteamTemp`, `(°F − 32) × 10`, so `830` = 115 °F) until you
  set it, then restores that choice. A saved value that differs from the
  generator is written as `appSteamTemp` after steam is on, using the same
  nudge-then-set sequence. Changing it during a session updates the setpoint.
- The old steam-head temperature sensor now reports that setpoint in °F under
  the name **Target temperature**. Its unique id is unchanged.

## [0.1.6-gs1] - 2026-12-07

Fork release published from
[gschwim/mrsteam-homeassistant](https://github.com/gschwim/mrsteam-homeassistant).
Not in the HACS default store.

### Fixed

- Starting steam now sends the session length as `appSteamTime` (4-digit hex
  minutes, the same encoding as reported `deviceSteamTime`). The program object
  has no duration — `add_time` is a timestamp — so a start previously reused
  whatever length the generator used last.
- Turning steam off no longer marks the switch off before the generator
  confirms. If the confirming read still shows it running, stop is sent once
  more. A newer start or stop cancels that retry.

### Added

- Session minutes number (1–60) for the next start. Once set, that length is
  sent on every start and restored after a restart. Until then, a trailing
  duration in the selected program name (for example `115F/60m`) is used.
  With neither, `appSteamTime` is omitted and the previous length is kept.

## [0.1.5] - 2026-10-22

### Changed

- Installation instructions now lead with searching for the integration in HACS
  (it is now in the HACS default store); adding this repository as a custom
  repository remains as a fallback.

### Added

- Automated test suite (API error mapping, config flow and reauth) run in CI.

## [0.1.4] - 2026-10-21

### Fixed

- Network and service errors are no longer mistaken for a wrong password.
  Re-authentication now starts only when Cognito actually rejects the credentials
  (for example `NotAuthorizedException`); a DNS failure, timeout or service error
  at startup or during token renewal is treated as a retryable error instead of
  prompting for the password. Device discovery likewise now handles timeouts,
  malformed responses and missing fields as retryable errors rather than raising a
  raw exception.

## [0.1.3] - 2026-10-21

### Fixed

- Runtime authentication and connection errors are now handled correctly. When
  the stored credentials stop working during normal operation (for example after
  a password change), Home Assistant now starts the re-authentication flow instead
  of logging a traceback on every poll. AWS and network errors are reported as a
  retryable update failure, and a failed start, stop or program command now shows
  a clear message instead of a raw traceback.

### Changed

- Declare third-party log namespaces (`loggers` in the manifest) so verbosity can
  be tuned, and align `strings.json` with the English translations.

## [0.1.2] - 2026-10-20

### Added

- Re-authentication flow. When the stored credentials are rejected, Home
  Assistant now prompts for the new password, validates it against the API, and
  updates the saved credentials in place, instead of leaving the user to delete
  and re-add the integration.

## [0.1.1] - 2026-09-24

### Added

- Dark-theme brand logo, so the wordmark stays legible on Home Assistant's dark
  theme.

### Changed

- Cleaner brand icon and logo assets, with source compression artefacts removed.
- README: clarified the two-client cloud model, the credentials and privacy
  handling, and a note that the integration has been tested only against the
  author's own unit.

## [0.1.0] - 2026-09-24

### Added

- Initial release.
- Switch to start and stop steam.
- Select to choose a program.
- Sensors for remaining time, session length, steam-head and room temperature,
  and aroma level.
- Binary sensors for steaming (running) and generator water.
- Config flow with sign-in and device selection, plus a poll-interval option.
- HACS and hassfest validation workflow.

[Unreleased]: https://github.com/gschwim/mrsteam-homeassistant/compare/v0.1.12-gs1...HEAD
[0.1.12-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.12-gs1
[0.1.11-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.11-gs1
[0.1.10-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.10-gs1
[0.1.9-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.9-gs1
[0.1.8-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.8-gs1
[0.1.7-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.7-gs1
[0.1.6-gs1]: https://github.com/gschwim/mrsteam-homeassistant/releases/tag/v0.1.6-gs1
[0.1.5]: https://github.com/pedantique/mrsteam-homeassistant/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/pedantique/mrsteam-homeassistant/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/pedantique/mrsteam-homeassistant/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/pedantique/mrsteam-homeassistant/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/pedantique/mrsteam-homeassistant/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/pedantique/mrsteam-homeassistant/releases/tag/v0.1.0
