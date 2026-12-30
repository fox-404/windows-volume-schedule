# windows-volume-schedule

Zero-dependency Windows daily volume mute scheduler: **logon + scheduled, one-shot (no resident daemon)**.

Pure Python standard library + `ctypes` COM calls. No third-party packages, no .NET compilation, no external binaries.

## Rules

| Time | Behavior |
| --- | --- |
| 08:00 - 17:59 | Mute all render endpoints (once per calendar day, self-healing on drift) |
| 18:00 - 23:59 | Confirm then restore sound (once per calendar day) |
| 00:00 - 07:59 | Idle |

## Design

Every invocation checks the live state, applies what is needed, and **exits**. Nothing stays resident; no polling loop, no background guard.

1. **Wait for an unlocked desktop**: scheduled/logon runs call `wait_for_interactive_desktop()` first. While the workstation is locked, `OpenInputDesktop` does not return the `Default` desktop, so the process sleeps (10 s poll, up to 30 min) and hides its console window instead of issuing `SetMute` against half-initialised audio endpoints.
2. **Extended startup window**: `APPLY_ATTEMPTS = 10`, `APPLY_RETRY_DELAY_SEC = 15` (up to ~2.5 min) to ride out transient COM failures around wake.
3. **Wake / unlock trigger (essential)**: Windows does **not** fire the logon `Run` entry on screen unlock or sleep wake, so a logon-only setup misses display audio coming online after Modern Standby. Import `volume_wake_task.xml` (replace `S-1-5-21-REPLACE-WITH-YOUR-SID` with your SID) to create a user-level task `VolumeWakeUnlockGuard` with three triggers: **session unlock**, **Kernel-Power 107 wake**, and **logon**. `install_volume_wake_task.bat` is a pure-ASCII one-click helper for the local machine. Action is `pythonw.exe volume_schedule.py --login`: during 08:00–17:59 it heals mute and exits in under a second; no popup in the evening. No admin rights required.
4. **Bounded one-shot wait for late-coming endpoints**: in Modern Standby the desktop can still look interactive while display audio is inactive and rejects `SetMute` with `0x80070651`. When that happens during mute hours, `wait_for_inactive_endpoints()` keeps the scheduled task sleeping (read-only check every 15 s, up to 4 min, console hidden), staying below the 08:00 task's 5-minute `ExecutionTimeLimit`. A named mutex prevents overlapping waiters. This is a bounded one-shot wait, **not** a resident daemon.
4. **Self-healing on drift**: `do_apply()` reads the *actual* mute state of ACTIVE endpoints rather than trusting the state-file flag. If an endpoint still comes online unmuted, the next trigger (logon or manual `--apply`) logs `HEAL ... drifted; re-applying` and fixes it.
4. **Inactive endpoints are still set** as a pre-emptive guard against default-device switching; failures there are logged as `WARN` but do not fail the schedule.

## Commands

```bat
python volume_schedule.py --status         # read-only mute state of all endpoints
python volume_schedule.py --apply          # apply today's due action
python volume_schedule.py --apply-confirm  # confirm before restoring (timeout auto-applies)
python volume_schedule.py --login          # on logon: silent mute self-heal in 08-18, then exit
python volume_schedule.py --boot           # on boot/wake: auto-mute in 08-18, prompt to unmute after 18
python volume_schedule.py --selftest       # toggle twice, then restore original
python volume_schedule.py --mute           # force mute (does not touch state)
python volume_schedule.py --unmute         # force unmute (does not touch state)
```

### Typical setup (no admin required)

1. Scheduled task `音量-每日0800静音`: daily 08:00, action `"<python.exe>" "<path>\volume_schedule.py" --apply`.
2. Scheduled task `音量-每日1800恢复`: daily 18:00, action `... --apply-confirm`.
3. Logon entry (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run` -> `VolumeScheduleLogin`):
   `"<pythonw.exe>" "<path>\volume_schedule.py" --login`.
4. Import `volume_wake_task.xml` for the **unlock + wake + logon** trigger (recommended; covers lock-screen wake, which the Run entry cannot).

All entries are one-shot: check, act if needed, exit. Evening restoration is left to the 18:00 task (no popup on logon/unlock).

`volume_task_admin_setup.ps1` is an optional admin-only upgrade that installs a native "At log on" task and adds wake triggers. It is not required for the setup above.

## Resource footprint

No resident process. During a locked desktop the process only sleeps (10 s poll, zero COM calls), then performs one check and exits. Typical runtime: well under 1 s once the desktop is unlocked.

## Files

- `volume_schedule.py` - main script (scheduler + desktop wait + drift-heal)
- `volume_wake_task.xml` - user-level task definition for unlock / wake / logon triggers (SID placeholder)
- `volume_task_admin_setup.ps1` - optional admin task-upgrade script
- `state/volume_schedule_state.json` - daily action state snapshot

Personal audio endpoint GUIDs and the full runtime log are intentionally excluded from this repository.
