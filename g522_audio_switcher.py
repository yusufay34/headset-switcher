"""
G522 Lightspeed auto audio switcher for Windows 11
===================================================

Problem: the Lightspeed USB dongle stays enumerated as a sound device even
when the headset is powered off, so Windows never switches away from it.

Detection: querying the dongle (HID++ ping, battery, connection registers)
is useless -- it answers everything from a cache regardless of the headset's
real power state, and the Windows audio endpoint stays "Active" too. But the
dongle's vendor HID interface ('G522 LIGHTSPEED - Wireless Mode') pushes a
status report the moment the radio link comes up or drops:

    50 23 05 00 03 00 00 <state>    state: 01 = connected, 00 = disconnected

So instead of polling, this script listens for those events and switches the
Windows default output/input devices accordingly. The last seen state is
persisted so a restart keeps the right devices selected.

Requirements (run once):
    pip install hidapi comtypes pycaw

Usage:
    python g522_audio_switcher.py --list     # show audio + HID devices, to fill in CONFIG
    python g522_audio_switcher.py --test     # print link events live (verify detection works)
    python g522_audio_switcher.py            # run the switcher

To run it silently at startup, create a shortcut in shell:startup that runs:
    pythonw.exe C:\\path\\to\\g522_audio_switcher.py
"""

import argparse
import os
import queue
import sys
import threading
import time
import warnings

# pycaw emits COMError warnings for properties some endpoints don't have
warnings.filterwarnings("ignore", category=UserWarning, module="pycaw")

# ----------------------------------------------------------------------------
# CONFIG - edit these to match your device names (use --list to see them)
# Matching is case-insensitive substring matching on the friendly name.
# ----------------------------------------------------------------------------
CONFIG = {
    "headset_output": "G522",      # headset playback device name fragment
    "headset_input": "G522",       # headset microphone name fragment
    "fallback_output": "Speakers", # device to switch TO when headset turns off
    "fallback_input": "C922",      # e.g. "Webcam"; None = don't touch input on fallback
}

LOGITECH_VID = 0x046D
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".headset_state")

# ----------------------------------------------------------------------------
# Part 1: setting the Windows default audio device (undocumented IPolicyConfig)
# ----------------------------------------------------------------------------
import comtypes
from comtypes import GUID, COMMETHOD, IUnknown, HRESULT, CLSCTX_ALL
from ctypes import c_void_p, c_int
from ctypes.wintypes import LPCWSTR

CLSID_PolicyConfigVistaClient = GUID("{294935CE-F637-4E7C-A41B-AB255460B862}")


class IPolicyConfigVista(IUnknown):
    _iid_ = GUID("{568b9108-44bf-40b4-9006-86afe5b5a620}")
    _methods_ = (
        # Stubs are declared only so the vtable offsets line up; we only
        # actually call SetDefaultEndpoint.
        COMMETHOD([], HRESULT, "GetMixFormat",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "GetDeviceFormat",
                  (["in"], LPCWSTR, "id"), (["in"], c_int, "b"), (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "SetDeviceFormat",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "p1"), (["in"], c_void_p, "p2")),
        COMMETHOD([], HRESULT, "GetProcessingPeriod",
                  (["in"], LPCWSTR, "id"), (["in"], c_int, "b"),
                  (["in"], c_void_p, "p1"), (["in"], c_void_p, "p2")),
        COMMETHOD([], HRESULT, "SetProcessingPeriod",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "GetShareMode",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "SetShareMode",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "p")),
        COMMETHOD([], HRESULT, "GetPropertyValue",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "k"), (["in"], c_void_p, "v")),
        COMMETHOD([], HRESULT, "SetPropertyValue",
                  (["in"], LPCWSTR, "id"), (["in"], c_void_p, "k"), (["in"], c_void_p, "v")),
        COMMETHOD([], HRESULT, "SetDefaultEndpoint",
                  (["in"], LPCWSTR, "id"), (["in"], c_int, "role")),
        COMMETHOD([], HRESULT, "SetEndpointVisibility",
                  (["in"], LPCWSTR, "id"), (["in"], c_int, "visible")),
    )


def set_default_endpoint(device_id: str):
    """Make device_id the default for all three roles (console/media/comms)."""
    policy = comtypes.CoCreateInstance(
        CLSID_PolicyConfigVistaClient, IPolicyConfigVista, CLSCTX_ALL
    )
    for role in (0, 1, 2):  # eConsole, eMultimedia, eCommunications
        policy.SetDefaultEndpoint(device_id, role)


# ----------------------------------------------------------------------------
# Part 2: finding audio endpoints by name (pycaw)
# ----------------------------------------------------------------------------
from pycaw.pycaw import AudioUtilities


def get_audio_devices():
    """Return list of (id, name, is_output) for active endpoints."""
    out = []
    for d in AudioUtilities.GetAllDevices():
        try:
            if d.state.name != "Active":
                continue
        except Exception:
            pass
        # Render endpoints have IDs like {0.0.0.00000000}..., capture {0.0.1...}
        is_output = d.id.startswith("{0.0.0")
        out.append((d.id, d.FriendlyName or "", is_output))
    return out


def find_endpoint(name_fragment, want_output):
    if not name_fragment:
        return None
    frag = name_fragment.lower()
    for dev_id, name, is_output in get_audio_devices():
        if is_output == want_output and frag in name.lower():
            return dev_id, name
    return None


# ----------------------------------------------------------------------------
# Part 3: listening for link up/down events on the dongle's vendor interface
# ----------------------------------------------------------------------------
import hid

# A "link signature" describes how to recognize the connect/disconnect report
# on a particular headset's dongle. It is data so it can be learned per-device
# by the setup wizard (see tray_app.py). The default below is the G522's, which
# lets G522 users run with no setup.
#   prefix:          bytes that must match at each index (None = wildcard)
#   state_index:     byte index holding the connect/disconnect state
#   connected_value: the value at state_index that means "connected"
DEFAULT_SIGNATURE = {
    "prefix": [0x50, 0x23, 0x05, None, 0x03],
    "state_index": 7,
    "connected_value": 1,
}


def match_signature(r, sig):
    """True if report r matches the signature's prefix and is long enough."""
    idx = sig["state_index"]
    if len(r) <= idx:
        return False
    for i, b in enumerate(sig["prefix"]):
        if b is None:
            continue
        if i >= len(r) or r[i] != b:
            return False
    return True


def is_status_report(r):
    """Back-compat helper: match against the default (G522) signature."""
    return match_signature(r, DEFAULT_SIGNATURE)


class LinkListener:
    """Reads all Logitech vendor HID interfaces; puts True (connected) or
    False (disconnected) on the event queue when a matching status report
    arrives. The signature can be overridden for non-G522 headsets."""

    def __init__(self, events: "queue.Queue[bool]", signature=None):
        self.events = events
        self.signature = signature or DEFAULT_SIGNATURE
        self.threads = []
        self.handles = []

    def _reader(self, h):
        idx = self.signature["state_index"]
        connected_value = self.signature["connected_value"]
        while True:
            try:
                r = h.read(64, timeout_ms=1000)
            except (OSError, ValueError):
                # device unplugged / sleep-resume / stopped; supervisor reopens
                try:
                    h.close()
                except (OSError, ValueError):
                    pass
                return
            if r and match_signature(r, self.signature):
                self.events.put(bool(r[idx] == connected_value))

    def start(self, verbose=False):
        """(Re)open every Logitech vendor interface. Returns count opened."""
        self.threads = []
        self.handles = []
        for d in hid.enumerate(LOGITECH_VID, 0):
            if d.get("usage_page", 0) < 0xFF00:  # vendor-defined pages only
                continue
            try:
                h = hid.device()
                h.open_path(d["path"])
            except (OSError, ValueError):
                continue
            if verbose:
                print(f"  listening on PID={d['product_id']:#06x} "
                      f"usage_page={d['usage_page']:#06x} product={d.get('product_string')!r}")
            t = threading.Thread(target=self._reader, args=(h,), daemon=True)
            t.start()
            self.threads.append(t)
            self.handles.append(h)
        return len(self.threads)

    def stop(self):
        """Close all handles so the reader threads exit."""
        for h in self.handles:
            try:
                h.close()
            except (OSError, ValueError):
                pass
        self.handles = []

    def alive(self):
        return any(t.is_alive() for t in self.threads)


class RawListener:
    """Opens all Logitech vendor interfaces and calls sink(product, report)
    for every report received. Used by the setup wizard to capture traffic
    while the user toggles the headset power."""

    def __init__(self, sink):
        self.sink = sink
        self._stop = threading.Event()
        self.handles = []
        self.threads = []

    def _reader(self, product, h):
        while not self._stop.is_set():
            try:
                r = h.read(64, timeout_ms=300)
            except (OSError, ValueError):
                return
            if r:
                self.sink(product, list(r))

    def start(self):
        self._stop.clear()
        self.handles = []
        self.threads = []
        for d in hid.enumerate(LOGITECH_VID, 0):
            if d.get("usage_page", 0) < 0xFF00:
                continue
            try:
                h = hid.device()
                h.open_path(d["path"])
            except (OSError, ValueError):
                continue
            product = d.get("product_string") or ""
            t = threading.Thread(target=self._reader, args=(product, h), daemon=True)
            t.start()
            self.threads.append(t)
            self.handles.append(h)
        return len(self.threads)

    def stop(self):
        self._stop.set()
        for h in self.handles:
            try:
                h.close()
            except (OSError, ValueError):
                pass
        self.handles = []


def load_saved_state():
    try:
        with open(STATE_FILE, encoding="ascii") as f:
            return f.read().strip() == "on"
    except OSError:
        return None


def save_state(headset_on: bool):
    try:
        with open(STATE_FILE, "w", encoding="ascii") as f:
            f.write("on" if headset_on else "off")
    except OSError:
        pass


# ----------------------------------------------------------------------------
# Main loop
# ----------------------------------------------------------------------------
def switch_audio(headset_on: bool):
    if headset_on:
        out = find_endpoint(CONFIG["headset_output"], True)
        mic = find_endpoint(CONFIG["headset_input"], False)
        label = "headset ON "
    else:
        out = find_endpoint(CONFIG["fallback_output"], True)
        mic = find_endpoint(CONFIG["fallback_input"], False)
        label = "headset OFF"
    if out:
        set_default_endpoint(out[0])
        print(f"{time.strftime('%H:%M:%S')}  {label} -> output: {out[1]}")
    else:
        which = "headset_output" if headset_on else "fallback_output"
        print(f"WARNING: no active endpoint matched CONFIG[{which!r}]")
    if mic:
        set_default_endpoint(mic[0])


def cmd_list():
    print("=== Audio endpoints (active) ===")
    for dev_id, name, is_output in get_audio_devices():
        kind = "OUTPUT" if is_output else "INPUT "
        print(f"  [{kind}] {name}")
    print()
    print("=== Logitech vendor HID interfaces ===")
    for d in hid.enumerate(LOGITECH_VID, 0):
        if d.get("usage_page", 0) >= 0xFF00:
            print(f"  PID={d['product_id']:#06x} usage_page={d['usage_page']:#06x} "
                  f"product={d.get('product_string')!r}")


def cmd_test():
    events: "queue.Queue[bool]" = queue.Queue()
    listener = LinkListener(events)
    if not listener.start(verbose=True):
        print("No Logitech vendor HID interfaces found. Is the dongle plugged in?")
        sys.exit(1)
    print("Waiting for link events. Toggle the headset power to verify. Ctrl+C to stop.")
    while True:
        try:
            on = events.get(timeout=5)
            print(f"{time.strftime('%H:%M:%S')}  link event: {'CONNECTED' if on else 'DISCONNECTED'}")
        except queue.Empty:
            if not listener.alive():
                print("interfaces lost; re-enumerating...")
                listener.start()


def cmd_run():
    events: "queue.Queue[bool]" = queue.Queue()
    listener = LinkListener(events)
    if not listener.start():
        print("ERROR: no Logitech vendor HID interfaces found.")
        print("Run with --list to inspect, and check the dongle is plugged in.")
        sys.exit(1)

    current = load_saved_state()  # True/False/None(unknown)
    if current is not None:
        switch_audio(current)
    print("Running. Ctrl+C to stop.")

    while True:
        try:
            on = events.get(timeout=5)
        except queue.Empty:
            if not listener.alive():
                # dongle unplugged or system resumed from sleep; keep retrying
                time.sleep(3)
                listener.start()
            continue
        if on != current:
            current = on
            switch_audio(on)
            save_state(on)


if __name__ == "__main__":
    p = argparse.ArgumentParser(description="Auto-switch Windows audio when G522 powers on/off")
    p.add_argument("--list", action="store_true", help="list audio + HID devices and exit")
    p.add_argument("--test", action="store_true", help="print live link events")
    args = p.parse_args()

    if args.list:
        cmd_list()
    elif args.test:
        cmd_test()
    else:
        try:
            cmd_run()
        except KeyboardInterrupt:
            print("\nStopped.")
