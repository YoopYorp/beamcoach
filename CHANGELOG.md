# Changelog

## 1.4.3
- Fixed: after **Restart** to update, BeamCoach showed "No such file or directory ... index.html" and couldn't find its own files. The restarted copy was reusing the old copy's temporary folder, which Windows deletes when the old copy exits. Restarts now start a completely fresh instance, and a copy started by an older version's restart fixes itself.

## 1.4.2
- BeamCoach now tells you when BeamMP has switched the telemetry mod off (BeamMP turns off any mod that isn't on the server's mod list). The Detail light turns red and Settings > App explains what to do.
- Builds `beamcoach_telemetry.zip` in the data folder, ready for the `Resources/Client` folder of a BeamMP server you run, so the mod is allowed there.

## 1.4.1
- Throttle lifts for gear changes no longer count as "lifts on exit". They're counted separately as shift lifts, so manual-gearbox drivers aren't told off for upshifting.

## 1.4.0
- New BeamCoach Telemetry mod for BeamNG, installed and kept up to date automatically. It sends exact steering and pedal inputs, true g-forces, and per-wheel slip, slip angle and suspension data.
- Corner analysis now measures understeer/oversteer directly (front vs rear slip angle), steering corrections and countersteer, lockups and wheelspin by wheel, clutch use and coasting in neutral, rpm and boost at the apex, roll split front/rear and dive under braking.
- Lap reviews include a compact trace of your inputs through each corner, so the coach can see exactly how you brake, steer and pick up the throttle.
- New **Detail** light in the top bar shows when the mod is sending. Settings > App shows whether the mod is installed.
- Laps recorded before 1.4.0, or without the mod, analyse exactly as before.

## 1.3.0
- BeamCoach is now a Windows app: one exe that installs itself, adds Desktop and Start menu shortcuts, and opens in its own window.
- Updates itself: new versions download in the background and install the next time you start it (or press Restart).
- Your sessions, reviews and settings move to %LOCALAPPDATA%\BeamCoach\data, so updates never touch them. Data from the old Downloads folder is brought across automatically.
- Reviews no longer come back blank: reply limits now leave room for Claude's thinking, and thinking effort is set per job.
- Each job uses its own model automatically: Sonnet for lap reviews, Opus for setup advice, Haiku for automatic per-lap reviews.
