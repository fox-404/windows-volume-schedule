# windows-volume-schedule

Zero-dependency Windows daily volume mute scheduler with drift-heal and a lightweight resident guard.

Pure Python standard library + `ctypes` COM calls. No third-party packages, no .NET compilation, no external binaries.

## Rules

| Time | Behavior |
| --- | --- |
| 08:00 - 17:59 | Mute all render endpoints (once per calendar day, self-healing on drift) |
| 18:00 - 23:59 | Confirm then restore sound (once per calendar day) |
| 00:00 - 07:59 | Idle |

## Why it is built this way

The original single-shot 08:00 task failed in real use for two reasons, both observed on Windows 11 with Modern Standby:

1. **Locked screen / Modern Standby at 08:00**: the machine cycles in and out of standby (~33s), so `IAudioEndpointVolume::SetMute` can transiently fail. `do_apply()` now retries up to 6 times with 10s spacing and only requires ACTIVE endpoints to reach the target, while still setting inactive endpoints as a pre-emptive guard (so a device that comes online later is already muted).
2. **Late-coming device ("false success")**: display audio can be inactive at 08:00 and come online hours later with `mute=False`, making the 08:00 "success" meaningless. `do_apply()` now checks **actual mute state** of ACTIVE endpoints instead of trusting the state-file flag, and logs `HEAL ... drifted; re-applying` when needed. A user-level `--watch` guard complements this by muting only **brand-new** ACTIVE endpoints that come online during 08:00–17:59; already-known endpoints manually unmuted by the user are never overridden.

## Commands

```bat
python volume_schedule.py --status         # read-only mute state of all endpoints
python volume_schedule.py --apply          # apply today's due action
python volume_schedule.py --apply-confirm  # confirm before restoring (timeout auto-applies)
python volume_schedule.py --boot           # boot/wake: self-heal mute by time window
python volume_schedule.py --watch          # resident guard (single instance per session)
python volume_schedule.py --watch-start    # spawn detached watch guard and exit
python volume_schedule.py --selftest       # toggle twice, then restore original
python volume_schedule.py --mute           # force mute (does not touch state)
python volume_schedule.py --unmute         # force unmute (does not touch state)
```

### Typical setup (no admin required)

1. Scheduled task `音量-每日0800静音`: daily 08:00, action `"<python.exe>" "<path>\volume_schedule.py" --apply`.
2. Scheduled task `音量-每日1800恢复`: daily 18:00, action `... --apply-confirm`.
3. User startup (`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`):
   `"<pythonw.exe>" "<path>\volume_schedule.py" --watch-start`.

`--watch-start` spawns a detached `pythonw.exe --watch` process (new process group, no console) so the guard survives the launcher's exit. A named mutex (`Local\VolumeScheduleWatch`) guarantees at most one guard per session. When the guard starts during mute hours, an ACTIVE endpoint that is still unmuted is caught up automatically.

Additionally, `do_apply()` automatically calls `start_watch_detached()` whenever an inactive endpoint rejects `SetMute` or fails to hold the mute flag. Because the 08:00 scheduled task launches its own Python process outside any interactive agent session, the guard it spawns is not bound to that session's job object and stays resident until logoff.

`volume_task_admin_setup.ps1` is an optional admin-only upgrade that switches the 08:00 task to `--boot` and adds Logon + Kernel-Power 107 (wake) triggers. It is not required when the user-level `--watch` guard is active.

## Memory & resource footprint

Measured on Windows 11 with `D:\program\anaconda\pythonw.exe --watch`:

- Working set: **~30 MB**, private bytes: **~15 MB** (almost entirely Python interpreter baseline).
- Active hours (08:00–17:59): poll every **30 s**; no COM calls or file writes when nothing changes.
- Overnight (18:00–07:59): poll every **5 min**, no COM enumeration at all.
- COM interfaces are released and `CoUninitialize()` is called every pass; `ctypes` function prototypes are cached at module level.
- `log()` tolerates `sys.stdout is None` under `pythonw.exe`.

The resident guard adds no third-party modules and keeps the working set essentially constant.

## Files

- `volume_schedule.py` - main script (scheduler + self-heal + watch guard)
- `volume_task_admin_setup.ps1` - optional admin task-upgrade script
- `state/volume_schedule_state.json` - daily action state snapshot
- `state/volume_watch_state.json` - sanitized watch-guard state (endpoint GUIDs replaced with placeholders)

Personal audio endpoint GUIDs and the full runtime log are intentionally excluded from this repository.
