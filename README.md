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
- **Number**—session minutes for the next start (1–60). If you never set it, a
  duration at the end of the selected program name (`115F/60m`) is used
- **Sensors**—remaining time, session length, steam temperature, room
  temperature, aroma level
- **Binary sensors**—steaming (running), water

## Installation (HACS)

Release **v0.1.6-gs1** of this fork
([gschwim/mrsteam-homeassistant](https://github.com/gschwim/mrsteam-homeassistant))
sends the session length on start and confirms a stop against the generator. It
is not the copy in the HACS default store.

1. If MrSteam iSteamX from the default store is already installed, remove that
   repository in HACS first. Both use the `mrsteam` domain, so only one can
   occupy `custom_components/mrsteam`. The Home Assistant config entry can stay.
2. In **HACS → Integrations**, open the menu and choose **Custom repositories**.
   Add `https://github.com/gschwim/mrsteam-homeassistant` with category
   **Integration**.
3. Install **MrSteam iSteamX** and select release **v0.1.6-gs1**.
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
- Status in HA can be up to one poll interval stale. A start updates the switch
  immediately, then a confirming read runs about 15 seconds later (sooner would
  bump the wall unit off the cloud while it is applying the command). A stop
  leaves the switch on until the generator reports off. If that read still
  shows it running, stop is sent once more.

## Session length

The generator does not take a duration from the program. `add_time` on a
program object is a timestamp, so a start that only writes `appSteamStatus`
and `appProgram` repeats the previous session length.

When a length is known, a start also writes `appSteamTime` as 4-digit
hexadecimal minutes, the same encoding as reported `deviceSteamTime`
(`20` is `0014`, `60` is `003C`). The length is chosen as follows:

1. **Session minutes**, once you have set that number. The value is remembered
   across restarts and is used even if the program name names a different length.
2. Otherwise a duration at the end of the selected program name, such as
   `115F/60m`, `30 min`, or `45 minutes`.
3. Otherwise `appSteamTime` is left out and the generator keeps its previous length.

The number is the length of the *next* start. It does not change a session that
is already running. The **Session length** sensor still shows the length the
generator last reported.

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

- Temperature encodings (`deviceSteamTemp`, `deviceRoomTemp`) are decoded as
  tenths of a degree and reported in the account's unit (°C/°F). Treat them as
  best-effort until validated against your unit—please open an issue with real
  readings if they look off.
- `model_number` is a config field because the app sources it from your account;
  if discovery returns no devices, try your actual model string.

## Credits

Reverse-engineered and built by Darren Challis, with AI assistance (Claude). The
cloud vulnerability found during this work is tracked as CVE-2026-95699 (CISA
advisory VA-26-267-01). Contributions welcome.

## License

MIT
