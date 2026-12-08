# MrSteam iSteamX—Home Assistant integration

Control and monitor a **MrSteam iSteamX** steam generator from Home Assistant.

This is an unofficial integration built by reverse-engineering the MrSteam app's
cloud API (AWS Cognito + API Gateway + AWS IoT device shadows). It talks to the
same MrSteam cloud the app uses—no local device API exists.

_Developed with AI assistance (Claude). Not affiliated with, endorsed by, or
supported by MrSteam / Feel Good Inc._

> **Safety.** Steam generators are powerful appliances. Only automate
> activation when you can be certain the steam room is unoccupied and the door is
> closed. You are responsible for safe use. This project has no affiliation with
> MrSteam / Feel Good Inc.

## Features

- **Switch**—start / stop steam
- **Select**—choose a program (`default`, plus programs you've created in the app)
- **Number**—session minutes (1–60, default 60) and target temperature
  (70–120 °F). Both are restored after a restart
- **Sensors**—remaining time, session length, target temperature, room
  temperature, aroma level
- **Binary sensors**—steaming (running), generator water (diagnostic)
- **Sensor**—steam alert code (diagnostic, raw `deviceSteamAlert`)

## Installation (HACS)

Release **v0.1.11-gs1** of this fork
([gschwim/mrsteam-homeassistant](https://github.com/gschwim/mrsteam-homeassistant))
waits 90 seconds after start before writing session length, and confirms a
stop. It is not the copy in the HACS default store.

1. If MrSteam iSteamX from the default store is already installed, remove that
   repository in HACS first. Both use the `mrsteam` domain, so only one can
   occupy `custom_components/mrsteam`. The Home Assistant config entry can stay.
2. In **HACS → Integrations**, open the menu and choose **Custom repositories**.
   Add `https://github.com/gschwim/mrsteam-homeassistant` with category
   **Integration**.
3. Install **MrSteam iSteamX** and select release **v0.1.11-gs1**.
4. Restart Home Assistant.
5. If this is a new install, go to **Settings → Devices & Services → Add
   Integration → MrSteam iSteamX** and enter your MrSteam app **email** and
   **password**. If prompted, pick your generator. (Model number defaults to
   `SU-70`; change it if yours differs.) If the config entry is already there,
   reload the integration instead.

### About your credentials

The integration signs in to **MrSteam's own cloud** with your app email and
password (AWS Cognito SRP—the same login the phone app uses) and exchanges them
for short-lived AWS tokens. Your password is sent only to MrSteam's Cognito
endpoint and is stored in Home Assistant's config entry on your own server; it is
not transmitted anywhere else and this project has no server of its own. Because
there is no local device API, cloud sign-in is the only way to reach the unit.

## How it works & the one important caveat

MrSteam coordinates controllers at the **device-shadow** level: the wall
control, the phone app, and this integration all read the shadow's *reported*
state and write its *desired* state. The generator reconciles whoever wrote last.

This integration never holds a persistent connection. It does a quick
*connect → do one thing → disconnect* **burst** for each poll and each command,
exactly like the phone app does when you open it, using two different IoT client
identities:

- **Reads** connect as `client_id == thingName` (the only identity allowed to
  subscribe to the shadow). Your **wall control unit** also uses that identity, so
  a read briefly (~2 s) bumps the wall unit off the **cloud**—its local
  operation and any running steam session are **not** affected.
- **Commands** (start/stop/program) publish from a unique `app-*-dev` client that
  coexists with the wall unit, so sending a command does **not** disturb it.

Practical implications:

- Increase **Poll interval** (integration Options) to reduce the read churn.
  Default is 60 s; minimum 20 s.
- Status in HA can be up to one poll interval stale. A shadow read connects as
  the wall unit and briefly knocks it off the cloud, so polls are skipped for
  90 seconds after a start and for 15 seconds after a session-length or
  temperature write. A start turns the switch on immediately. One status read
  follows at about 25 seconds. The length and setpoint are written at 90
  seconds. A stop leaves the switch on until the generator reports off. If
  that read, about 15 seconds later, still shows it running, stop is sent once
  more.

## Session length and target temperature

The generator ignores `appSteamTime` and `appSteamTemp` for about the first
minute and a half after start. A steam block without `appSteamStatus: true` is
treated as off. At 90 seconds the integration writes the real session length once. It does
not write the target temperature until 15 seconds after that confirm read,
because a shadow read knocks the wall unit offline and a command published
in that window never arrives. Temperature is still one real value, not a
neighbor. The first try matches the type of reported `deviceSteamTemp`
(string or number). If it does not stick, the next try is 4-digit decimal
and the last is 4-digit hex of the same raw number (`113 °F` → raw `810`,
then `"0810"`, then `"032A"`). A miss waits 45 seconds between tries. That
resend is a warning, so it shows in the default log. Changing session minutes or target temperature in the first 90
seconds waits for that write. Later changes are sent the same way. A
session-length or temperature write never includes `appSteamStatus`. Only the
steam switch sends that. If you turn steam off, or a read shows the generator
off, every deferred write is cancelled.

Home Assistant hides INFO logs unless you raise this integration's logger.
Mismatches are warnings and show up on their own. For the `t+` trace of each
write and read, add this to `configuration.yaml` and restart:

```yaml
logger:
  logs:
    custom_components.mrsteam: info
```

- **Session minutes** defaults to 60 (the generator's own untouched fallback is
  20) and is restored across restarts. It is not read from the program name.
  `appSteamTime` is 4-digit hex minutes (`60` → `003C`). Changing it while
  steam is running restarts the timer at that full length.
- **Target temperature** is degrees Fahrenheit, 70–120. Until you set it, the
  number shows the program setpoint from `deviceSteamTemp`, which is
  `(°F − 32) × 10` (`830` = 115 °F). A value you set is restored across
  restarts and sent as `appSteamTemp` once steam is on, if the generator is
  not already at that temperature. Changing it during a session updates the
  running setpoint. The same scale is what the **Target temperature** sensor
  shows.

The **Session length** sensor still shows the length the generator last reported.

## Why this integration exists

While I was working out how to connect my own steam shower to Home Assistant, I
found that MrSteam's cloud did not keep customers apart from one another. An
authenticated app user could reach not only their own generator but connected
iSteamX units belonging to other customers, reading their device data and
starting or stopping them. I never accessed anyone else's device or data. I
reported the issue to CISA through CERT/CC's coordination process.

MrSteam remediated the flaw by 18 September 2026, and I independently verified the
fix against my own account. It is now published as
[CVE-2026-95699](https://nvd.nist.gov/vuln/detail/CVE-2026-95699) (CISA advisory
[VA-26-267-01](https://github.com/cisagov/CSAF/blob/develop/csaf_files/VA/white/2026/va-26-267-01.json),
CVSS 9.6). This integration is the harmless result of that work: it only ever
talks to your own account and your own device, using the same properly-scoped
access the app now uses. No exploit details are included here.

It has **not** been tested against any hardware other than my own unit, so expect
rough edges—please [open an issue](https://github.com/pedantique/mrsteam-homeassistant/issues)
if something misbehaves, ideally with logs and your model number.

## Notes / known rough edges

- `deviceSteamTemp` is the steam setpoint, `(°F − 32) × 10` (`830` = 115 °F),
  not a measured steam-head temperature. `deviceRoomTemp` is still the room
  air temperature (hex, `(°F − 32) × 10`). Shower temperatures are best-effort.
- `model_number` is a config field because the app sources it from your account;
  if discovery returns no devices, try your actual model string.

## Credits

Reverse-engineered and built by Darren Challis, with AI assistance (Claude). The
cloud vulnerability found during this work is tracked as CVE-2026-95699 (CISA
advisory VA-26-267-01). Contributions welcome.

## License

MIT
