# -*- coding: utf-8 -*-
"""
Daily system volume schedule for Windows (all render endpoints).

Rules:
  * 08:00 - 17:59 -> mute once per calendar day
  * 18:00 - 23:59 -> unmute once per calendar day
  * 00:00 - 07:59 -> do nothing
A state file makes every direction idempotent: even if the scheduler fires
several times a day, each action is applied at most once. This also covers
"at or after 08:00 / 18:00" when the machine was off at the exact hour.

Usage:
  python volume_schedule.py --status      # read mute state of all endpoints (read only)
  python volume_schedule.py --apply       # apply today's due action
  python volume_schedule.py --apply-confirm  # confirm before today's due action; timeout auto-applies
  python volume_schedule.py --boot        # on boot/wake: auto-mute in 08-18, prompt to unmute after 18
  python volume_schedule.py --watch       # resident guard (single instance per session)
  python volume_schedule.py --watch-start # spawn detached watch guard and exit
  python volume_schedule.py --selftest    # toggle twice, then restore original
  python volume_schedule.py --mute        # force mute (does not touch state)
  python volume_schedule.py --unmute      # force unmute (does not touch state)

No third-party packages, no .NET compilation, no external binaries.
"""

import argparse
import ctypes
import json
import os
import subprocess
import sys
import time
import uuid
from ctypes import POINTER, byref, c_int, c_long, c_ubyte, c_uint, c_ulong, c_ushort, c_void_p, c_wchar_p
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(SCRIPT_DIR, "volume_schedule_state.json")
WATCH_STATE_PATH = os.path.join(SCRIPT_DIR, "volume_watch_state.json")
LOG_PATH = os.path.join(SCRIPT_DIR, "volume_schedule.log")


def log(message):
    """Append a timestamped line to the log file and echo to stdout."""
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    line = "%s %s" % (stamp, message)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    if sys.stdout is not None:
        try:
            sys.stdout.write(line + "\n")
        except (OSError, ValueError):
            pass

MUTE_FROM_HOUR = 8
UNMUTE_FROM_HOUR = 18
CONFIRM_TIMEOUT_MS = 5 * 60 * 1000
# The machine may be in Modern Standby (locked screen) exactly at :00, when
# audio endpoints are transiently unavailable. Retry briefly to ride it out.
APPLY_ATTEMPTS = 6
APPLY_RETRY_DELAY_SEC = 10
# Keep the resident guard lightweight: poll every 30s during mute hours,
# and only every 5 minutes overnight (no COM calls outside 08:00-17:59).
WATCH_INTERVAL_SEC = 30
WATCH_IDLE_INTERVAL_SEC = 300

MB_YESNO = 0x0004
MB_ICONQUESTION = 0x0020
MB_SETFOREGROUND = 0x00010000
MB_SYSTEMMODAL = 0x00001000
IDYES = 6
IDNO = 7
IDTIMEOUT = 32000

CLSCTX_ALL = 23
E_RENDER = 0
E_MULTIMEDIA = 1
DEVICE_STATEMASK_ALL = 0x0000000F
DEVICE_STATE_ACTIVE = 0x00000001

CLSID_MM_DEVICE_ENUMERATOR = "BCDE0395-E52F-467C-8E3D-C4579291692E"
IID_IMM_DEVICE_ENUMERATOR = "A95664D2-9614-4F35-A746-DE8DB63617E6"
IID_IAUDIO_ENDPOINT_VOLUME = "5CDF2C82-841E-4546-9722-0CF74078229A"


class GUID(ctypes.Structure):
    _fields_ = [
        ("Data1", c_ulong),
        ("Data2", c_ushort),
        ("Data3", c_ushort),
        ("Data4", c_ubyte * 8),
    ]


def guid(text):
    return GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def check(hr, what):
    # COM rule: only negative HRESULT means failure. Positive values such as
    # S_FALSE (1) are success - e.g. SetMute returns S_FALSE when the endpoint
    # is already in the requested state.
    if hr < 0:
        raise RuntimeError("%s failed: HRESULT 0x%08X" % (what, hr & 0xFFFFFFFF))


_VTABLE_PROTOS = {}


def vtable_call(ptr, index, restype, argtypes, *args):
    vtbl = ctypes.cast(ptr, POINTER(POINTER(c_void_p))).contents
    key = (restype, tuple(argtypes))
    proto = _VTABLE_PROTOS.get(key)
    if proto is None:
        proto = ctypes.WINFUNCTYPE(restype, c_void_p, *argtypes)
        _VTABLE_PROTOS[key] = proto
    return proto(vtbl[index])(ptr, *args)


class AudioEndpoint:
    """Minimal ctypes binding to IAudioEndpointVolume of the default output."""

    def __init__(self):
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [c_void_p, c_ulong]
        ole32.CoInitializeEx.restype = c_long
        ole32.CoInitializeEx(None, 0)  # COINIT_MULTITHREADED

        clsid = guid(CLSID_MM_DEVICE_ENUMERATOR)
        iid_enum = guid(IID_IMM_DEVICE_ENUMERATOR)
        iid_vol = guid(IID_IAUDIO_ENDPOINT_VOLUME)
        self.ptrs = []

        ole32.CoCreateInstance.argtypes = [
            POINTER(GUID), c_void_p, c_ulong, POINTER(GUID), POINTER(c_void_p)
        ]
        ole32.CoCreateInstance.restype = c_long

        p_enum = c_void_p()
        hr = ole32.CoCreateInstance(
            byref(clsid), None, CLSCTX_ALL, byref(iid_enum), byref(p_enum)
        )
        check(hr, "CoCreateInstance")
        self.ptrs.append(p_enum)

        p_dev = c_void_p()
        hr = vtable_call(
            p_enum, 4, c_long, [c_int, c_int, POINTER(c_void_p)],
            E_RENDER, E_MULTIMEDIA, byref(p_dev),
        )
        check(hr, "GetDefaultAudioEndpoint")
        self.ptrs.append(p_dev)

        p_vol = c_void_p()
        hr = vtable_call(
            p_dev, 3, c_long,
            [POINTER(GUID), c_ulong, c_void_p, POINTER(c_void_p)],
            byref(iid_vol), CLSCTX_ALL, None, byref(p_vol),
        )
        check(hr, "IMMDevice::Activate")
        self.ptrs.append(p_vol)
        self.vol = p_vol

    def get_mute(self):
        value = c_int()
        check(vtable_call(self.vol, 15, c_long, [POINTER(c_int)], byref(value)), "GetMute")
        return bool(value.value)

    def set_mute(self, muted):
        check(vtable_call(self.vol, 14, c_long, [c_int, c_void_p],
                          1 if muted else 0, None), "SetMute")

    def close(self):
        for ptr in reversed(self.ptrs):
            if ptr.value:
                vtable_call(ptr, 2, c_ulong, [])
        self.ptrs = []
        ctypes.windll.ole32.CoUninitialize()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


class AudioEndpoints:
    """All render endpoints with a volume interface, including inactive ones.

    Inactive (unplugged / not present) endpoints still expose a persistent mute
    flag. Setting it now means a device that comes online later is already
    muted, which fixes the "default endpoint switched after 08:00" case.
    Endpoints without IAudioEndpointVolume are skipped.
    """

    def __init__(self):
        ole32 = ctypes.windll.ole32
        ole32.CoInitializeEx.argtypes = [c_void_p, c_ulong]
        ole32.CoInitializeEx.restype = c_long
        ole32.CoInitializeEx(None, 0)

        clsid = guid(CLSID_MM_DEVICE_ENUMERATOR)
        iid_enum = guid(IID_IMM_DEVICE_ENUMERATOR)
        iid_vol = guid(IID_IAUDIO_ENDPOINT_VOLUME)
        ole32.CoCreateInstance.argtypes = [
            POINTER(GUID), c_void_p, c_ulong, POINTER(GUID), POINTER(c_void_p)
        ]
        ole32.CoCreateInstance.restype = c_long

        self.ptrs = []
        self.vols = []
        self.ids = []
        self.states = []   # device state per endpoint (DEVICE_STATE_*)

        p_enum = c_void_p()
        hr = ole32.CoCreateInstance(
            byref(clsid), None, CLSCTX_ALL, byref(iid_enum), byref(p_enum)
        )
        check(hr, "CoCreateInstance")
        self.ptrs.append(p_enum)

        p_coll = c_void_p()
        hr = vtable_call(
            p_enum, 3, c_long, [c_int, c_ulong, POINTER(c_void_p)],
            E_RENDER, DEVICE_STATEMASK_ALL, byref(p_coll),
        )
        check(hr, "EnumAudioEndpoints")
        self.ptrs.append(p_coll)

        count = c_uint()
        check(vtable_call(p_coll, 3, c_long, [POINTER(c_uint)], byref(count)),
              "IMMDeviceCollection::GetCount")

        for index in range(count.value):
            p_dev = c_void_p()
            check(vtable_call(p_coll, 4, c_long,
                              [c_uint, POINTER(c_void_p)], index, byref(p_dev)),
                  "IMMDeviceCollection::Item")
            self.ptrs.append(p_dev)

            p_vol = c_void_p()
            hr = vtable_call(
                p_dev, 3, c_long,
                [POINTER(GUID), c_ulong, c_void_p, POINTER(c_void_p)],
                byref(iid_vol), CLSCTX_ALL, None, byref(p_vol),
            )
            if hr < 0:  # no volume interface, e.g. a disconnected endpoint
                continue
            self.ptrs.append(p_vol)
            self.vols.append(p_vol)

            dev_id = c_wchar_p()
            hr_id = vtable_call(p_dev, 5, c_long, [POINTER(c_wchar_p)], byref(dev_id))
            self.ids.append(dev_id.value if hr_id >= 0 and dev_id.value
                            else "endpoint#%d" % index)

            # IMMDevice::GetState - remember whether the endpoint is ACTIVE.
            dev_state = c_ulong()
            hr_state = vtable_call(
                p_dev, 6, c_long, [POINTER(c_ulong)], byref(dev_state)
            )
            self.states.append(dev_state.value if hr_state >= 0 else None)

    def get_mutes(self):
        result = []
        for vol in self.vols:
            value = c_int()
            check(vtable_call(vol, 15, c_long, [POINTER(c_int)], byref(value)),
                  "GetMute")
            result.append(bool(value.value))
        return result

    def is_active(self, index):
        """Whether an endpoint is currently plugged in / active."""
        state = self.states[index] if index < len(self.states) else None
        return state == DEVICE_STATE_ACTIVE

    def set_mute(self, muted):
        # A transient COM error on a single (often unplugged) endpoint must not
        # abort the whole run. Collect failures and let the caller decide which
        # ones matter, based on endpoint state.
        errors = []
        for index, vol in enumerate(self.vols):
            try:
                check(vtable_call(vol, 14, c_long, [c_int, c_void_p],
                                  1 if muted else 0, None), "SetMute")
            except RuntimeError as exc:
                errors.append((index, str(exc)))
        return errors

    def set_mute_at(self, index, muted):
        vol = self.vols[index]
        check(vtable_call(vol, 14, c_long, [c_int, c_void_p],
                          1 if muted else 0, None), "SetMute")

    def close(self):
        for ptr in reversed(self.ptrs):
            if ptr.value:
                vtable_call(ptr, 2, c_ulong, [])
        self.ptrs = []
        self.vols = []
        ctypes.windll.ole32.CoUninitialize()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


def fresh_state(today):
    return {"date": today, "muted_done": False, "unmuted_done": False}


def read_state(today):
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as handle:
            state = json.load(handle)
        if state.get("date") != today:
            return fresh_state(today)
        state.setdefault("muted_done", False)
        state.setdefault("unmuted_done", False)
        return state
    except (OSError, ValueError, AttributeError):
        return fresh_state(today)


def write_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(state, handle, ensure_ascii=False)
    os.replace(tmp, STATE_PATH)


def confirm_action(timeout_ms=CONFIRM_TIMEOUT_MS):
    """Ask before today's due action. 'No' skips; timeout follows the schedule."""
    now = datetime.now()
    if now.hour < MUTE_FROM_HOUR:
        return True  # nothing due; do_apply() will report IDLE
    label = "静音" if now.hour < UNMUTE_FROM_HOUR else "恢复声音"
    text = (
        "即将执行每日音量计划任务：%s。\n\n"
        "点「是」：立即%s\n"
        "点「否」：跳过今天的%s\n"
        "若 %d 分钟无响应：自动按原计划%s"
        % (label, label, label, timeout_ms // 60000, label)
    )
    user32 = ctypes.windll.user32
    user32.MessageBoxTimeoutW.argtypes = [
        c_void_p, c_wchar_p, c_wchar_p, c_uint, c_ushort, c_ulong
    ]
    user32.MessageBoxTimeoutW.restype = c_int
    answer = user32.MessageBoxTimeoutW(
        None, text, "音量计划任务 - %s确认" % label,
        MB_YESNO | MB_ICONQUESTION | MB_SETFOREGROUND | MB_SYSTEMMODAL,
        0, timeout_ms,
    )
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    if answer == IDNO:
        log("SKIP %s %s declined in popup" % (stamp, label))
        return False
    if answer == IDYES:
        log("CONFIRM %s %s confirmed in popup" % (stamp, label))
    else:
        log("TIMEOUT %s (answer=%s) auto-applying %s" % (stamp, answer, label))
    return True


def do_boot():
    """On boot/wake: check time window, then auto-mute or prompt to unmute."""
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    hour = now.hour
    state = read_state(now.strftime("%Y-%m-%d"))
    log("BOOT %s hour=%02d muted_done=%s unmuted_done=%s"
        % (stamp, hour, state["muted_done"], state["unmuted_done"]))
    if hour < MUTE_FROM_HOUR:
        log("IDLE %s before %02d:00, no action" % (stamp, MUTE_FROM_HOUR))
        return 0
    if hour < UNMUTE_FROM_HOUR:
        # Daytime: do_apply() checks live state, so an endpoint that came
        # online unmuted after 08:00 is muted even if muted_done is True.
        return do_apply()
    if state["unmuted_done"]:
        try:
            actuals, states, ids, active_idx = snapshot()
            if not any(actuals[i] is True for i in active_idx):
                log("SKIP %s unmute already applied today (live state OK)" % stamp)
                return 0
        except RuntimeError:
            pass
    # Evening/night: ask before restoring sound.
    if not confirm_action():
        return 0
    return do_apply()


def snapshot():
    """Read current mute flags plus device states for all render endpoints."""
    with AudioEndpoints() as eps:
        actuals = eps.get_mutes()
        states = list(eps.states)
        ids = list(eps.ids)
    active_idx = [i for i in range(len(actuals))
                  if states[i] == DEVICE_STATE_ACTIVE]
    return actuals, states, ids, active_idx


def do_apply():
    """Apply today's due action, self-healing when live state has drifted.

    The state file alone is not enough: an endpoint that was inactive at 08:00
    can come online later with mute=False (e.g. display audio after wake), or
    reset its mute flag. Whenever an ACTIVE endpoint disagrees with today's
    target, apply again regardless of the state file flag.
    """
    now = datetime.now()
    today = now.strftime("%Y-%m-%d")
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    hour = now.hour
    state = read_state(today)

    if hour < MUTE_FROM_HOUR:
        log("IDLE %s before %02d:00, no action" % (stamp, MUTE_FROM_HOUR))
        return 0

    if hour < UNMUTE_FROM_HOUR:
        target = True
        key = "muted_done"
        label = "MUTE"
        done_flag = state["muted_done"]
    else:
        target = False
        key = "unmuted_done"
        label = "UNMUTE"
        done_flag = state["unmuted_done"]

    if done_flag:
        try:
            actuals, states, ids, active_idx = snapshot()
            drifted = [i for i in active_idx if actuals[i] != target]
            if not drifted:
                log("SKIP %s %s already applied today (live state OK)" % (stamp, label))
                return 0
            log("HEAL %s %s flag=%s but active endpoints %s drifted; re-applying"
                % (stamp, label, key, drifted))
        except RuntimeError as exc:
            log("WARN %s %s live-state check failed (%s); re-applying" % (stamp, label, exc))

    last_detail = ""
    for attempt in range(1, APPLY_ATTEMPTS + 1):
        with AudioEndpoints() as eps:
            has_volumes = bool(eps.vols)
            if has_volumes:
                errors = eps.set_mute(target)
                actuals = eps.get_mutes()
                states = list(eps.states)
                ids = list(eps.ids)

        if not has_volumes:
            # Nothing to control this pass; likely still waking up - retry.
            last_detail = "no controllable render endpoint"
        else:
            # Only ACTIVE endpoints must reach the target. Unplugged/not-present
            # endpoints cannot reliably hold a mute flag; ignore them.
            active_idx = [i for i in range(len(actuals))
                          if states[i] == DEVICE_STATE_ACTIVE]
            bad_active = [i for i in active_idx if actuals[i] != target]
            set_errors = [e for e in errors if e[0] in active_idx]
            if not active_idx:
                last_detail = "no active render endpoint"
            elif bad_active or set_errors:
                last_detail = ("requested=%s bad_active=%s active_states=%s "
                               "errors=%s ids=%s"
                               % (target, bad_active,
                                  [states[i] for i in active_idx], set_errors, ids))
            else:
                inactive_idx = [i for i in range(len(actuals))
                                if states[i] != DEVICE_STATE_ACTIVE]
                bad_inactive = [i for i in inactive_idx if actuals[i] != target]
                if errors:
                    # Non-active endpoints may reject SetMute (device removal);
                    # record it but do not fail the schedule.
                    log("WARN %s %s inactive endpoint SetMute errors=%s"
                          % (stamp, label, errors))
                if bad_inactive:
                    # These may come online later with mute=False; log the ids
                    # so a later HEAL pass can be traced if they cause sound.
                    log("WARN %s %s inactive endpoints not holding target=%s idx=%s ids=%s"
                          % (stamp, label, target, bad_inactive,
                             [ids[i] for i in bad_inactive]))
                if target and (errors or bad_inactive):
                    # An inactive endpoint that rejected SetMute can come
                    # online unmuted hours later. Spawn the detached watch
                    # guard from the scheduler's process tree (not from an
                    # interactive agent session) so it survives and catches
                    # that endpoint as soon as it becomes ACTIVE.
                    start_watch_detached()
                state[key] = True
                write_state(state)
                extra = " (after %d attempts)" % attempt if attempt > 1 else ""
                log("OK %s %s active_endpoints=%d/%d mute_now=%s%s"
                      % (stamp, label, len(active_idx), len(actuals), target, extra))
                return 0

        if attempt < APPLY_ATTEMPTS:
            log("RETRY %s %s attempt=%d/%d detail=%s; waiting %ds"
                  % (stamp, label, attempt, APPLY_ATTEMPTS,
                     last_detail, APPLY_RETRY_DELAY_SEC))
            time.sleep(APPLY_RETRY_DELAY_SEC)

    log("FAIL %s %s after %d attempts: %s"
          % (stamp, label, APPLY_ATTEMPTS, last_detail))
    return 1


def read_watch_state(today):
    try:
        with open(WATCH_STATE_PATH, "r", encoding="utf-8") as handle:
            st = json.load(handle)
        if st.get("date") != today:
            return {"date": today, "handled_ids": []}
        st.setdefault("handled_ids", [])
        return st
    except (OSError, ValueError, AttributeError):
        return {"date": today, "handled_ids": []}


def write_watch_state(st):
    tmp = WATCH_STATE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump(st, handle, ensure_ascii=False)
    os.replace(tmp, WATCH_STATE_PATH)


def acquire_watch_mutex():
    """Keep at most one watch guard per Windows session."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [c_void_p, c_int, c_wchar_p]
    kernel32.CreateMutexW.restype = c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\VolumeScheduleWatch")
    if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle  # held for process lifetime; OS releases on exit


def start_watch_detached():
    """Spawn an independent watch process that survives its launcher.

    Uses DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP so the guard is not
    killed when the launching shell / task manager session terminates.
    """
    probe = acquire_watch_mutex()
    if probe is None:
        log("WATCH_SKIP another instance already running")
        return 0
    ctypes.windll.kernel32.CloseHandle(probe)
    exe = sys.executable
    if os.path.basename(exe).lower() == "python.exe":
        sibling = os.path.join(os.path.dirname(exe), "pythonw.exe")
        if os.path.exists(sibling):
            exe = sibling
    flags = 0x00000008 | 0x00000200  # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    proc = subprocess.Popen(
        [exe, os.path.abspath(__file__), "--watch"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        close_fds=True,
        creationflags=flags,
    )
    log("WATCH_SPAWN pid=%d" % proc.pid)
    return 0


def do_watch():
    """Resident guard: mute newly-online ACTIVE endpoints during 08:00-17:59.

    Fixes the case where an endpoint (e.g. display audio after wake) is
    inactive at 08:00, comes online later with mute=False, and nothing re-runs
    the scheduled script. Only brand-new endpoints are acted on; a manual
    unmute of an already-known endpoint is never overridden.
    """
    mutex = acquire_watch_mutex()
    if mutex is None:
        log("WATCH_SKIP another instance already running")
        return 0
    log("WATCH_START interval=%ds" % WATCH_INTERVAL_SEC)
    while True:
        now = datetime.now()
        try:
            today = now.strftime("%Y-%m-%d")
            stamp = now.strftime("%Y-%m-%d %H:%M:%S")
            st = read_watch_state(today)
            if MUTE_FROM_HOUR <= now.hour < UNMUTE_FROM_HOUR:
                actuals, states, ids, active_idx = snapshot()
                handled = set(st["handled_ids"])
                if not handled:
                    # First pass after boot / day rollover: adopt live state.
                    # During mute hours, an ACTIVE endpoint that is unmuted
                    # needs catching up (e.g. guard started after 08:00 while
                    # display audio came online unmuted); otherwise keep hands
                    # off so manual volume choices are preserved.
                    in_mute_hours = MUTE_FROM_HOUR <= now.hour < UNMUTE_FROM_HOUR
                    for i in active_idx:
                        if in_mute_hours and not actuals[i]:
                            with AudioEndpoints() as eps:
                                try:
                                    eps.set_mute_at(i, True)
                                    log("WATCH CATCHUP %s active=%s"
                                        % (stamp, ids[i]))
                                except RuntimeError as exc:
                                    log("WATCH WARN %s SetMute %s failed: %s"
                                        % (stamp, ids[i], exc))
                        handled.add(ids[i])
                    st["handled_ids"] = sorted(handled)
                    write_watch_state(st)
                else:
                    fresh = [i for i in active_idx if ids[i] not in handled]
                    if fresh:
                        for i in fresh:
                            if not actuals[i]:
                                with AudioEndpoints() as eps:
                                    try:
                                        eps.set_mute_at(i, True)
                                        log("WATCH MUTE %s newly active=%s"
                                            % (stamp, ids[i]))
                                    except RuntimeError as exc:
                                        log("WATCH WARN %s SetMute %s failed: %s"
                                            % (stamp, ids[i], exc))
                            handled.add(ids[i])
                        st["handled_ids"] = sorted(handled)
                        write_watch_state(st)
        except Exception as exc:
            log("WATCH ERROR %s %s"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), exc))
        delay = WATCH_INTERVAL_SEC if MUTE_FROM_HOUR <= now.hour < UNMUTE_FROM_HOUR else WATCH_IDLE_INTERVAL_SEC
        time.sleep(delay)


def do_selftest():
    with AudioEndpoints() as eps:
        originals = eps.get_mutes()
        eps.set_mute(True)
        muted = eps.get_mutes()
        eps.set_mute(False)
        unmuted = eps.get_mutes()
        for index, original in enumerate(originals):
            eps.set_mute_at(index, original)
        restored = eps.get_mutes()
    ok = (bool(originals) and all(muted) and not any(unmuted)
          and restored == originals)
    log("endpoints=%d original=%s all_muted=%s all_unmuted=%s restored=%s RESULT=%s"
          % (len(originals), originals, all(muted) if muted else None,
             not any(unmuted) if unmuted else None, restored,
             "OK" if ok else "FAIL"))
    return 0 if ok else 1


def main():
    parser = argparse.ArgumentParser(description="Daily volume schedule")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--status", action="store_true")
    group.add_argument("--apply", action="store_true")
    group.add_argument("--apply-confirm", action="store_true")
    group.add_argument("--boot", action="store_true")
    group.add_argument("--watch", action="store_true")
    group.add_argument("--watch-start", action="store_true")
    group.add_argument("--selftest", action="store_true")
    group.add_argument("--mute", action="store_true")
    group.add_argument("--unmute", action="store_true")
    args = parser.parse_args()

    if args.status:
        with AudioEndpoints() as eps:
            states = eps.get_mutes()
            ids = eps.ids
            dev_states = list(eps.states)
        active = [s for i, s in enumerate(dev_states) if s == DEVICE_STATE_ACTIVE]
        active_mutes = [states[i] for i, s in enumerate(dev_states)
                        if s == DEVICE_STATE_ACTIVE]
        log("active_mute_now=%s active_endpoints=%d total_endpoints=%d"
              % (all(active_mutes) if active_mutes else None,
                 len(active), len(states)))
        for dev_id, state, dev_state in zip(ids, states, dev_states):
            tag = "ACTIVE" if dev_state == DEVICE_STATE_ACTIVE else "inactive"
            log("  [%s] %s mute=%s" % (tag, dev_id, state))
        return 0
    if args.selftest:
        return do_selftest()
    if args.mute or args.unmute:
        with AudioEndpoints() as eps:
            eps.set_mute(args.mute)
            states = eps.get_mutes()
        log("mute_now=%s endpoints=%d"
              % (all(states) if states else None, len(states)))
        return 0
    if args.boot:
        return do_boot()
    if args.watch:
        return do_watch()
    if args.watch_start:
        return start_watch_detached()
    if args.apply_confirm and not confirm_action():
        return 0
    return do_apply()


if __name__ == "__main__":
    raise SystemExit(main())
