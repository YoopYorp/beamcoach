# Changelog

## 1.3.0
- BeamCoach is now a Windows app: one exe that installs itself, adds Desktop and Start menu shortcuts, and opens in its own window.
- Updates itself: new versions download in the background and install the next time you start it (or press Restart).
- Your sessions, reviews and settings move to %LOCALAPPDATA%\BeamCoach\data, so updates never touch them. Data from the old Downloads folder is brought across automatically.
- Reviews no longer come back blank: reply limits now leave room for Claude's thinking, and thinking effort is set per job.
- Each job uses its own model automatically: Sonnet for lap reviews, Opus for setup advice, Haiku for automatic per-lap reviews.
