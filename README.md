# BeamCoach

A driving coach and setup engineer for BeamNG.drive. It records your telemetry, times laps, breaks each lap into corners, compares the lap with your best, reads your saved tune, and has Claude tell you where the time is.

It runs as a single Windows app, `BeamCoach.exe`, that **updates itself**.

## Using it

1. Download `BeamCoach.exe` from this repo's **Releases** page and double-click it.
   - Windows will probably show "Windows protected your PC", because the exe isn't code-signed. Click **More info**, then **Run anyway**. This only happens the first time.
2. It installs itself to `%LOCALAPPDATA%\BeamCoach\app`, adds **BeamCoach** to your Desktop and Start menu, and opens. From then on, start it from the shortcut. You can delete the downloaded copy.
3. In BeamNG, go to **Options > Other > Protocols**, enable **OutGauge UDP** (IP `127.0.0.1`, port `4444`) and **MotionSim UDP** (IP `127.0.0.1`, port `4123`).
4. Add your Claude API key in **Settings**. Get one at platform.claude.com, under API keys.

Closing the BeamCoach window quits it.

### Updates

You don't do anything. BeamCoach checks this repo for a new release when it starts and every few hours. It downloads the new version in the background and checks it against a published checksum. The update installs the next time you start BeamCoach. A **Restart now** bar appears if you'd rather update straight away.

Settings > App shows your version and lets you check for updates manually.

### Your data

Sessions, reviews, settings (including your API key) and the log are stored in `%LOCALAPPDATA%\BeamCoach\data`. Updates never touch this folder. On first start, BeamCoach copies across anything from an older BeamCoach folder in Downloads.

## Pages

- **Live**: lap clock, a big live delta to your best lap, inputs, track map, laps, the tune on the car, and the coach's latest advice. It can read out lap times and Claude's focus line.
- **Sessions**: every session, with lap maps, corner tables, a chart of time gained and lost against your best lap, and reviews.
- **Tune**: reads your saved BeamNG configs, tracks tune changes per lap, and gives setup advice.
- **Settings**: your car and goals, the API key, which Claude model does what, BeamNG folders, and app updates.

### Which model does what

| Job | Default model | How hard it thinks | Rough cost |
|---|---|---|---|
| Lap reviews you ask for | Sonnet 5.5 | medium | about A$0.05 to 0.10 each |
| Setup advice | Opus 5.5 | high | about A$0.15 to 0.30 each |
| Automatic review after every lap (if turned on) | Haiku 5.5 | low | under A$0.01 each |

Each review shows the model and the tokens it actually used.

### Tunes

Tune the car in BeamNG and **save the config** (Vehicle Config > Save & Load), then pick it on the Tune page. If you save the same config again after changing it, BeamCoach starts a new tune version from your next lap. Setup advice compares versions to tell you whether your last change helped. BeamCoach only sees saved settings.

### Corner table

- **Brakes at**: where braking started, in metres from the start line
- **Entry / Min / Exit**: speed in km/h at turn-in, at the slowest point, and on exit
- **Trail s**: seconds braking after turn-in
- **Coast s**: seconds with no pedal pressed
- **Lifts**: throttle lifts on exit
- **ABS s**: seconds the ABS light was on
- **Oversteer in / out**: oversteer moments before and after the apex
- **To best**: time lost or gained against your best lap

### Limits

BeamNG's standard protocols don't send steering angle, tyre data or wheel speeds, so understeer can only be inferred. Lateral g comes from the car's path. Live lap times can be a few hundredths off BeamNG's own timer.

## How releases work (for development)

- `.github/workflows/release.yml` runs on every push to `main`. If `VERSION` in `beamcoach.py` hasn't been released yet, it builds `BeamCoach.exe` with PyInstaller on a Windows runner, runs the exe's built-in self-test (starts the server, loads the dashboard, receives fake telemetry), and publishes a release with the exe and its SHA-256 checksum.
- To ship an update: change the code, bump `VERSION`, add a section to `CHANGELOG.md`, and push. Installed copies pick it up on their own.
- Run from source without building: `run-from-source.bat` (needs Python 3.9+). Build locally: `build-exe.bat`.

Files:
- `beamcoach_app.py`: the exe's entry point (install, update, window)
- `updater.py`: checks, downloads, verifies and installs releases
- `webapp.py`: the dashboard server
- `beamcoach.py`: lap and corner analysis
- `tune.py`: reads BeamNG configs
- `web/`: the dashboard UI
