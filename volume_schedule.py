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
  python volume_schedule.py --login       # on logon: self-heal mute during 08-18, then exit
  python volume_schedule.py --boot        # on boot/wake: auto-mute in 08-18, prompt to unmute after 18
  python volume_schedule.py --selftest    # toggle twice, then restore original
  python volume_schedule.py --mute        # force mute (does not touch state)
  python volume_schedule.py --unmute      # force unmute (does not touch state)

Every invocation checks the live state and exits; nothing stays resident.
No third-party packages, no .NET compilation, no external binaries.
"""

import argparse
import ctypes
import json
import os
import sys
import time
import uuid
from ctypes import POINTER, byref, c_int, c_long, c_ubyte, c_uint, c_ulong, c_ushort, c_void_p, c_wchar_p
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
STATE_PATH = os.path.join(SCRIPT_DIR, "volume_schedule_state.json")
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
# The machine may be locked / in Modern Standby at :00, when audio endpoints
# are transiently unavailable. Extend the startup window and retry briefly.
APPLY_ATTEMPTS = 10
APPLY_RETRY_DELAY_SEC = 15
# Wait for an interactive (unlocked) desktop before touching audio endpoints.
# Nothing stays resident: the process just sleeps until logon, then checks and
# exits. Cap the wait so a locked machine never leaves a process hanging.
DESKTOP_WAIT_TIMEOUT_SEC = 30 * 60
DESKTOP_WAIT_POLL_SEC = 10
# When an inactive endpoint rejects SetMute at 08:00 (Modern Standby), the
# scheduled task waits briefly for it, then lets the wake/unlock trigger do
# the real catch-up. Kept below the task's 5-minute ExecutionTimeLimit.
ENDPOINT_WAIT_TIMEOUT_SEC = 4 * 60
ENDPOINT_WAIT_POLL_SEC = 15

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


def is_interactive_desktop():
    """True when the current session has an unlocked interactive desktop.

    OpenInputDesktop fails or returns the Winlogon desktop while locked /
    at the logon screen. This avoids COM SetMute calls against audio endpoints
    that are still inactive during Modern Standby.
    """
    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    user32.OpenInputDesktop.argtypes = [c_ulong, c_int, c_ulong]
    user32.OpenInputDesktop.restype = c_void_p
    user32.GetUserObjectInformationW.argtypes = [
        c_void_p, c_int, c_void_p, c_ulong, POINTER(c_ulong)
    ]
    user32.GetUserObjectInformationW.restype = c_int
    kernel32.CloseHandle.argtypes = [c_void_p]
    kernel32.CloseHandle.restype = c_int
    DESKTOP_READOBJECTS = 0x0001
    UOI_NAME = 2
    handle = user32.OpenInputDesktop(0, False, DESKTOP_READOBJECTS)
    if not handle:
        return False
    try:
        buf = ctypes.create_unicode_buffer(64)
        needed = c_ulong()
        ok = user32.GetUserObjectInformationW(
            handle, UOI_NAME, buf, ctypes.sizeof(buf), byref(needed)
        )
        return bool(ok) and buf.value == "Default"
    finally:
        kernel32.CloseHandle(handle)


def hide_console_window():
    """Hide the console if launched via python.exe by the scheduled task."""
    try:
        hwnd = ctypes.windll.kernel32.GetConsoleWindow()
        if hwnd:
            ctypes.windll.user32.ShowWindow(hwnd, 0)  # SW_HIDE
    except Exception:
        pass


def wait_for_interactive_desktop(label):
    """Delay execution while the workstation is locked, until logon or timeout."""
    started = time.monotonic()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    if is_interactive_desktop():
        return True
    # Hide the console window if launched by the scheduled task via python.exe,
    # so waiting on a locked desktop does not leave a black window on screen.
    hide_console_window()
    log("WAIT_DESKTOP %s %s locked/no interactive desktop; waiting up to %ds"
        % (stamp, label, DESKTOP_WAIT_TIMEOUT_SEC))
    while time.monotonic() - started < DESKTOP_WAIT_TIMEOUT_SEC:
        time.sleep(DESKTOP_WAIT_POLL_SEC)
        if is_interactive_desktop():
            log("WAIT_DESKTOP %s %s desktop ready after %ds; proceeding"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), label,
                   int(time.monotonic() - started)))
            return True
    log("WAIT_DESKTOP %s %s timeout after %ds; proceeding with current desktop"
        % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), label,
           DESKTOP_WAIT_TIMEOUT_SEC))
    return False


def acquire_endpoint_wait_mutex():
    """At most one bounded endpoint-wait per session; released on process exit."""
    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.argtypes = [c_void_p, c_int, c_wchar_p]
    kernel32.CreateMutexW.restype = c_void_p
    handle = kernel32.CreateMutexW(None, False, "Local\\VolumeScheduleEndpointWait")
    if handle and kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return None
    return handle


def wait_for_inactive_endpoints(pending_idx, target, label):
    """One-shot bounded wait for inactive endpoints that rejected SetMute.

    Used when the 08:00 task runs during Modern Standby: display audio can be
    inactive and refuse SetMute (0x80070651), then come online with mute=False
    on wake. The scheduled task sleeps between read-only checks, mutes each
    endpoint as soon as it becomes usable, and exits. No permanent daemon.
    """
    if not pending_idx:
        return
    waiter_mutex = acquire_endpoint_wait_mutex()
    if waiter_mutex is None:
        log("WAIT_ENDPOINT SKIP %s another waiter already active" % label)
        return
    hide_console_window()
    started = time.monotonic()
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    log("WAIT_ENDPOINT %s %s pending=%s target=%s timeout=%ds"
        % (stamp, label, sorted(pending_idx), target, ENDPOINT_WAIT_TIMEOUT_SEC))
    while time.monotonic() - started < ENDPOINT_WAIT_TIMEOUT_SEC:
        time.sleep(ENDPOINT_WAIT_POLL_SEC)
        try:
            actuals, states, ids, active_idx = snapshot()
        except RuntimeError as exc:
            log("WAIT_ENDPOINT WARN %s snapshot failed: %s"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), exc))
            continue
        remaining = []
        for i in pending_idx:
            if i >= len(actuals):
                continue
            if states[i] == DEVICE_STATE_ACTIVE and actuals[i] != target:
                now_mute = None
                try:
                    with AudioEndpoints() as eps:
                        eps.set_mute_at(i, target)
                        now_mute = eps.get_mutes()[i]
                except RuntimeError as exc:
                    log("WAIT_ENDPOINT WARN %s SetMute %s failed: %s"
                        % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           ids[i], exc))
                if now_mute == target:
                    log("WAIT_ENDPOINT MUTE %s active=%s target=%s"
                        % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                           ids[i], target))
                if now_mute != target:
                    remaining.append(i)
            elif actuals[i] != target:
                remaining.append(i)
        pending_idx = remaining
        if not pending_idx:
            log("WAIT_ENDPOINT DONE %s all pending endpoints reached target=%s after %ds"
                % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), target,
                   int(time.monotonic() - started)))
            return
    log("WAIT_ENDPOINT TIMEOUT %s pending=%s after %ds"
        % (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), sorted(pending_idx),
           ENDPOINT_WAIT_TIMEOUT_SEC))


def do_login():
    """On logon: silently self-heal mute during 08:00-17:59, then exit.

    No popup at any hour; evening restoration stays with the 18:00 task.
    """
    now = datetime.now()
    stamp = now.strftime("%Y-%m-%d %H:%M:%S")
    hour = now.hour
    if hour < MUTE_FROM_HOUR:
        log("LOGIN %s before %02d:00, no action" % (stamp, MUTE_FROM_HOUR))
        return 0
    if hour >= UNMUTE_FROM_HOUR:
        log("LOGIN %s after %02d:00, leaving unmute to 18:00 task"
            % (stamp, UNMUTE_FROM_HOUR))
        return 0
    log("LOGIN %s checking live mute state" % stamp)
    return do_apply()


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
                # Even when all ACTIVE endpoints look fine, an inactive endpoint
                # that cannot hold the mute flag may come online moments after
                # wake/unlock. Wait for it before exiting, so a wake-triggered
                # run does not silently SKIP and miss a late-coming device.
                bad_inactive = [i for i in range(len(actuals))
                                if states[i] != DEVICE_STATE_ACTIVE
                                and actuals[i] != target]
                if target and bad_inactive:
                    log("WAIT_ENDPOINT %s %s live state OK but inactive %s not holding target"
                        % (stamp, label, bad_inactive))
                    wait_for_inactive_endpoints(bad_inactive, target, label)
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
                    # Bounded one-shot wait: if the endpoint comes online after
                    # wake, mute it before this task exits. No resident daemon.
                    pending = sorted(set(e[0] for e in errors) | set(bad_inactive))
                    wait_for_inactive_endpoints(pending, target, label)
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
    group.add_argument("--login", action="store_true")
    group.add_argument("--boot", action="store_true")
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
    # Scheduled / logon actions wait for an unlocked interactive desktop
    # before touching audio endpoints or showing a confirmation popup.
    if args.login or args.boot or args.apply or args.apply_confirm:
        label = ("LOGIN" if args.login else
                 "BOOT" if args.boot else
                 "UNMUTE" if args.apply_confirm else "MUTE")
        wait_for_interactive_desktop(label)
    if args.login:
        return do_login()
    if args.boot:
        return do_boot()
    if args.apply_confirm and not confirm_action():
        return 0
    return do_apply()


if __name__ == "__main__":
    raise SystemExit(main())
