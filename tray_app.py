"""
G522 Headset Switcher - system tray application
===============================================

A small tray app that watches the Lightspeed dongle for headset power on/off
events (see g522_audio_switcher.py for how detection works) and switches the
Windows default audio output + input accordingly.

A "Settings..." window (Tkinter) lets each user choose the headset devices and
the fallback devices used when the headset powers off. Choices are saved
per-user under %APPDATA%\\HeadsetSwitcher\\config.json, which is the right scope
because Windows audio defaults are per-user anyway.

Run directly for development:
    uv run python tray_app.py

Build a standalone .exe with build.ps1, then deploy with install.ps1.

Threading model: pystray's tray loop and Tkinter both want to own the main
thread, so pystray runs on a background thread and Tkinter owns the main thread.
The tray "Settings..." click is handed to the main thread through a queue. COM
is initialized on every thread that touches the audio APIs.
"""

import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk

import comtypes
import pystray
from PIL import Image, ImageDraw

# Reuse the detection + switching engine.
from g522_audio_switcher import (
    get_audio_devices,
    set_default_endpoint,
    LinkListener,
    RawListener,
    DEFAULT_SIGNATURE,
)

APP_NAME = "HeadsetSwitcher"
CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), APP_NAME)
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")

# Sentinel label shown in the fallback microphone dropdown.
FALLBACK_MIC_KEEP = "Don't change (leave current mic)"

DEFAULT_CONFIG = {
    "headset_match": "G522",        # name fragment that identifies the headset devices
    "switch_headset_mic": True,     # switch the mic to the headset when it connects?
    "fallback_output": "Speakers",  # device to use when the headset is off
    "fallback_input": None,         # None = leave the microphone unchanged
    "last_state": None,             # "on" / "off" / None, so audio is right after login
    # Learned on/off detection signature. Defaults to the G522's, so G522 users
    # need no setup; other headsets learn theirs via the setup wizard.
    "link_prefix": DEFAULT_SIGNATURE["prefix"],
    "link_state_index": DEFAULT_SIGNATURE["state_index"],
    "link_connected_value": DEFAULT_SIGNATURE["connected_value"],
}


def infer_signature(phases):
    """Given captured phases [(state, [(product, tuple), ...]), ...] with state
    in {"on", "off"}, find the report that flips exactly one byte between the
    connected and disconnected states, consistently across every phase.

    Returns (signature_dict, product_string) or None if nothing reliable found.
    """
    on_phases = [set(t for _p, t in reps) for st, reps in phases if st == "on"]
    off_phases = [set(t for _p, t in reps) for st, reps in phases if st == "off"]
    if not on_phases or not off_phases:
        return None

    product_of = {}
    for _st, reps in phases:
        for product, t in reps:
            product_of.setdefault(t, product)

    on_union = set().union(*on_phases)
    off_union = set().union(*off_phases)

    candidates = []
    for o in on_union:
        for f in off_union:
            if len(o) != len(f) or not o or o[0] != f[0]:
                continue
            diff = [i for i in range(len(o)) if o[i] != f[i]]
            if len(diff) != 1:
                continue
            j = diff[0]
            on_val, off_val = o[j], f[j]
            prefix = list(o[:j])

            def matches(t, prefix=prefix, j=j):
                return len(t) > j and all(t[i] == prefix[i] for i in range(len(prefix)))

            # The flipping byte must be exclusively on_val in every ON phase and
            # exclusively off_val in every OFF phase (this rejects noise like
            # button reports whose value doesn't track power state).
            if not all({t[j] for t in s if matches(t)} == {on_val} for s in on_phases):
                continue
            if not all({t[j] for t in s if matches(t)} == {off_val} for s in off_phases):
                continue

            sig = {"prefix": prefix, "state_index": j, "connected_value": on_val}
            candidates.append((j, sig, product_of.get(o, "")))

    if not candidates:
        return None
    # Prefer the most specific match (longest constant prefix).
    candidates.sort(key=lambda c: -c[0])
    _j, sig, product = candidates[0]
    return sig, product


# ----------------------------------------------------------------------------
# Config persistence
# ----------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULT_CONFIG)
    data = {}
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = {}
    cfg.update(data)
    # Migrate the old schema: the headset used to be stored as editable
    # headset_output/headset_input device names (which could be set to the
    # wrong device). The headset is now identified by a fixed fragment.
    if "switch_headset_mic" not in data and "headset_input" in data:
        cfg["switch_headset_mic"] = data.get("headset_input") is not None
    for stale in ("headset_output", "headset_input"):
        cfg.pop(stale, None)
    cfg["headset_match"] = DEFAULT_CONFIG["headset_match"]
    return cfg


def save_config(cfg):
    try:
        os.makedirs(CONFIG_DIR, exist_ok=True)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except OSError:
        pass


# ----------------------------------------------------------------------------
# Device helpers
# ----------------------------------------------------------------------------
def device_names(want_output):
    """Fresh list of active endpoint friendly names (outputs or inputs)."""
    return [name for _id, name, is_output in get_audio_devices()
            if is_output == want_output]


def device_label(friendly):
    """Shorten an endpoint name for display, e.g.
    'Headphones (G522 LIGHTSPEED - Wireless Mode)' -> 'G522 LIGHTSPEED - Wireless Mode'."""
    if friendly.endswith(")") and "(" in friendly:
        return friendly[friendly.rfind("(") + 1:-1]
    return friendly


def resolve_endpoint(name, want_output):
    """Find an endpoint id by exact name first, then case-insensitive substring."""
    if not name:
        return None
    devices = [(i, n) for i, n, o in get_audio_devices() if o == want_output]
    for dev_id, dev_name in devices:
        if dev_name == name:
            return dev_id, dev_name
    low = name.lower()
    for dev_id, dev_name in devices:
        if low in dev_name.lower():
            return dev_id, dev_name
    return None


# ----------------------------------------------------------------------------
# Tray icon image: headphones, green when connected, grey when not.
# ----------------------------------------------------------------------------
def make_icon(connected):
    size = 64
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    if connected is True:
        color = (46, 204, 113, 255)     # green
    elif connected is False:
        color = (150, 150, 150, 255)    # grey
    else:
        color = (241, 196, 15, 255)     # amber (unknown)
    d.arc([12, 12, 52, 52], start=180, end=360, fill=color, width=5)   # headband
    d.rounded_rectangle([12, 32, 22, 52], radius=4, fill=color)         # ear cups
    d.rounded_rectangle([42, 32, 52, 52], radius=4, fill=color)
    return img


# ----------------------------------------------------------------------------
# Application
# ----------------------------------------------------------------------------
class SwitcherApp:
    def __init__(self):
        self.config = load_config()
        self.connected = None       # True / False / None(unknown)
        self._headset_name = None   # cached real name, once we've seen it Active
        self.events: "queue.Queue[bool]" = queue.Queue()
        self.listener = LinkListener(self.events, self._signature())
        self._capturing = False     # True while the setup wizard owns the HID
        self.tk_root = None
        self._settings_win = None
        self._wizard_win = None
        self._requests: "queue.Queue[str]" = queue.Queue()
        self.icon = pystray.Icon(
            APP_NAME,
            icon=make_icon(None),
            title=self._title(),
            menu=pystray.Menu(self._menu_items),
        )

    def _signature(self):
        return {
            "prefix": self.config.get("link_prefix", DEFAULT_SIGNATURE["prefix"]),
            "state_index": self.config.get("link_state_index", DEFAULT_SIGNATURE["state_index"]),
            "connected_value": self.config.get("link_connected_value",
                                               DEFAULT_SIGNATURE["connected_value"]),
        }

    # --- status helpers ---
    def _headset_display_name(self):
        # Prefer the real endpoint name (the headset is only Active while
        # connected, so cache it for use while it's off). Falls back to the
        # configured match fragment. Never raises, so it's safe pre-COM-init.
        frag = (self.config.get("headset_match") or "").lower()
        try:
            if frag:
                for name in device_names(True):
                    if frag in name.lower():
                        self._headset_name = device_label(name)
                        return self._headset_name
        except Exception:
            pass
        return self._headset_name or self.config.get("headset_match") or "Headset"

    def _title(self):
        name = self._headset_display_name()
        if self.connected is True:
            return f"{name}: connected"
        if self.connected is False:
            return f"{name}: disconnected"
        return f"{name}: waiting..."

    def _refresh_icon(self):
        # Update only the image + tooltip; the menu regenerates with fresh
        # state whenever the user opens it.
        self.icon.icon = make_icon(self.connected)
        self.icon.title = self._title()

    # --- audio switching ---
    def apply_state(self, connected):
        if connected:
            out = resolve_endpoint(self.config["headset_match"], True)
            mic = (resolve_endpoint(self.config["headset_match"], False)
                   if self.config.get("switch_headset_mic") else None)
        else:
            out = resolve_endpoint(self.config["fallback_output"], True)
            mic = resolve_endpoint(self.config["fallback_input"], False)
        if out:
            set_default_endpoint(out[0])
        if mic:
            set_default_endpoint(mic[0])

    # --- background worker ---
    def worker(self):
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        # Apply the last known state so audio is correct right after login.
        last = self.config.get("last_state")
        if last in ("on", "off"):
            self.connected = (last == "on")
            try:
                self.apply_state(self.connected)
            except Exception:
                pass
            self._refresh_icon()
        while True:
            try:
                on = self.events.get(timeout=5)
            except queue.Empty:
                if not self._capturing and not self.listener.alive():
                    self.listener.start()  # dongle re-plugged / resumed from sleep
                continue
            if on == self.connected:
                continue
            self.connected = on
            try:
                self.apply_state(on)
            except Exception:
                pass
            self.config["last_state"] = "on" if on else "off"
            save_config(self.config)
            self._refresh_icon()

    # --- tray menu ---
    def _menu_items(self):
        yield pystray.MenuItem(self._title(), None, enabled=False)
        yield pystray.Menu.SEPARATOR
        yield pystray.MenuItem("Settings...", self._on_settings, default=True)
        yield pystray.MenuItem("Set up headset...", self._on_setup)
        yield pystray.MenuItem("Re-apply now", self._on_reapply)
        yield pystray.Menu.SEPARATOR
        yield pystray.MenuItem("Quit", self._on_quit)

    def _on_settings(self, icon, item):
        self._requests.put("settings")  # hand off to the main (Tk) thread

    def _on_setup(self, icon, item):
        self._requests.put("wizard")    # hand off to the main (Tk) thread

    def _on_reapply(self, icon, item):
        if self.connected is not None:
            try:
                self.apply_state(self.connected)
            except Exception:
                pass

    def _on_quit(self, icon, item):
        icon.stop()
        os._exit(0)

    # --- settings window (main/Tk thread only) ---
    def _open_settings(self):
        if self._settings_win is not None and self._settings_win.winfo_exists():
            self._settings_win.deiconify()
            self._settings_win.lift()
            return

        outputs = device_names(True)
        inputs = device_names(False)
        headset_name = self._headset_display_name()
        # The fixed match fragment (e.g. "G522") that identifies the headset;
        # used to keep the headset out of the fallback lists.
        headset_token = (self.config.get("headset_match") or "G522").split()[0]

        win = tk.Toplevel(self.tk_root)
        self._settings_win = win
        win.title("Headset Switcher — Settings")
        win.resizable(False, False)

        frm = ttk.Frame(win, padding=14)
        frm.grid(sticky="nsew")

        fb_out = tk.StringVar()
        fb_mic = tk.StringVar()
        switch_mic = tk.BooleanVar(value=bool(self.config.get("switch_headset_mic")))

        def values_for(names, current, keep_label=None):
            vals = ([keep_label] if keep_label else []) + list(names)
            if current is None:
                initial = keep_label if keep_label else (vals[0] if vals else "")
            else:
                initial = None
                if current in names:
                    initial = current
                else:
                    matches = [n for n in names if current.lower() in n.lower()]
                    if matches:
                        initial = matches[0]
                if initial is None:              # keep stored value selectable
                    vals.append(current)
                    initial = current
            return vals, initial

        def exclude_headset(names):
            s = headset_token.lower()
            return [n for n in names if not s or s not in n.lower()]

        def combo(parent, row, label, var, values):
            ttk.Label(parent, text=label).grid(row=row, column=0, sticky="w",
                                               pady=5, padx=(0, 10))
            cb = ttk.Combobox(parent, textvariable=var, values=values,
                              state="readonly", width=42)
            cb.grid(row=row, column=1, sticky="ew", pady=5)
            return cb

        ttk.Label(
            frm,
            text="Choose the sound devices to use when the headset is on or off.",
            foreground="#333",
        ).grid(row=0, column=0, sticky="w", pady=(0, 12))

        # === When the headset is CONNECTED (auto-detected) ===
        on_hdr = ttk.Label(frm, text="Connected",
                           foreground="#2e7d32", font=("Segoe UI", 10, "bold"))
        on_grp = ttk.LabelFrame(frm, labelwidget=on_hdr, padding=10)
        on_grp.grid(row=1, column=0, sticky="ew")
        on_grp.columnconfigure(1, weight=1)
        ttk.Label(on_grp, text="Speaker:").grid(
            row=0, column=0, sticky="w", pady=5, padx=(0, 10))
        ttk.Label(on_grp, text=f"{headset_name}  (auto)", foreground="#666").grid(
            row=0, column=1, sticky="w", pady=5)
        ttk.Label(on_grp, text="Microphone:").grid(
            row=1, column=0, sticky="w", pady=5, padx=(0, 10))
        ttk.Checkbutton(on_grp, variable=switch_mic,
                        text="Use the headset microphone").grid(
            row=1, column=1, sticky="w", pady=5)

        # === When the headset is DISCONNECTED (your choice) ===
        off_hdr = ttk.Label(frm, text="Disconnected",
                            foreground="#c62828", font=("Segoe UI", 10, "bold"))
        off_grp = ttk.LabelFrame(frm, labelwidget=off_hdr, padding=10)
        off_grp.grid(row=2, column=0, sticky="ew", pady=(12, 0))
        off_grp.columnconfigure(1, weight=1)

        fout = exclude_headset(outputs)
        fin = exclude_headset(inputs)

        # Ignore any saved fallback that points at the headset (from older
        # configs) so it doesn't get re-added to the list.
        def not_headset(value):
            if value and headset_token.lower() in value.lower():
                return None
            return value

        vals, sel = values_for(fout, not_headset(self.config.get("fallback_output")))
        combo(off_grp, 0, "Speaker:", fb_out, vals)
        fb_out.set(sel)

        vals, sel = values_for(fin, not_headset(self.config.get("fallback_input")), FALLBACK_MIC_KEEP)
        combo(off_grp, 1, "Microphone:", fb_mic, vals)
        fb_mic.set(sel)

        # --- buttons ---
        btns = ttk.Frame(frm)
        btns.grid(row=3, column=0, sticky="e", pady=(14, 0))

        def on_save():
            self.config["switch_headset_mic"] = bool(switch_mic.get())
            self.config["fallback_output"] = fb_out.get() or self.config.get("fallback_output")
            self.config["fallback_input"] = (
                None if fb_mic.get() == FALLBACK_MIC_KEEP else fb_mic.get())
            save_config(self.config)
            if self.connected is not None:      # apply immediately
                try:
                    self.apply_state(self.connected)
                except Exception:
                    pass
                self._refresh_icon()
            close()

        def on_refresh():
            close()
            self._open_settings()

        def close():
            self._settings_win = None
            win.destroy()

        ttk.Button(btns, text="Refresh devices", command=on_refresh).grid(row=0, column=0, padx=4)
        ttk.Button(btns, text="Cancel", command=close).grid(row=0, column=1, padx=4)
        ttk.Button(btns, text="Save", command=on_save).grid(row=0, column=2, padx=4)

        win.protocol("WM_DELETE_WINDOW", close)
        win.update_idletasks()
        win.lift()
        win.attributes("-topmost", True)
        win.attributes("-topmost", False)

    def _poll_requests(self):
        try:
            while True:
                what = self._requests.get_nowait()
                if what == "wizard":
                    self._open_wizard()
                else:
                    self._open_settings()
        except queue.Empty:
            pass
        self.tk_root.after(200, self._poll_requests)

    # --- setup wizard (main/Tk thread only) ---
    def _open_wizard(self):
        if self._wizard_win is not None and self._wizard_win.winfo_exists():
            self._wizard_win.deiconify()
            self._wizard_win.lift()
            return

        # Capture plan: start from ON, then toggle off/on twice. Each phase
        # records HID traffic while the user flips the switch.
        plan = [
            ("off", "1 of 4:  Turn the headset OFF now, then click Next."),
            ("on", "2 of 4:  Turn the headset ON now, then click Next."),
            ("off", "3 of 4:  Turn the headset OFF now, then click Next."),
            ("on", "4 of 4:  Turn the headset ON now, then click Next."),
        ]
        buffer = []
        captured = []
        raw = RawListener(lambda product, r: buffer.append((product, tuple(r))))
        step = {"i": -1}
        started = {"v": False}  # True once we've taken the HID for capture

        win = tk.Toplevel(self.tk_root)
        self._wizard_win = win
        win.title("Headset Switcher — Set up headset")
        win.resizable(False, False)
        frm = ttk.Frame(win, padding=16)
        frm.grid(sticky="nsew")

        info = ttk.Label(frm, wraplength=380, justify="left", text=(
            "This teaches the app to recognise your headset's power switch.\n\n"
            "Make sure the dongle is plugged in and the headset is currently ON, "
            "then click Start and follow the prompts."))
        info.grid(row=0, column=0, sticky="w")

        status = ttk.Label(frm, foreground="#666", text="")
        status.grid(row=1, column=0, sticky="w", pady=(10, 0))

        btns = ttk.Frame(frm)
        btns.grid(row=2, column=0, sticky="e", pady=(16, 0))
        primary = ttk.Button(btns, text="Start")
        cancel = ttk.Button(btns, text="Cancel")
        cancel.grid(row=0, column=1, padx=4)
        primary.grid(row=0, column=2, padx=4)

        def finish_capture():
            raw.stop()  # keep self._capturing True until the wizard closes
            result = infer_signature(captured)
            if not result:
                info.configure(text=(
                    "Couldn't reliably detect the on/off signal. Make sure you "
                    "started with the headset ON and toggled it at each step, "
                    "then try again."))
                status.configure(text="")
                primary.configure(text="Retry", command=start)
                return
            sig, product = result
            name = device_label(product) if product else "your headset"
            info.configure(text=(
                f"Detected: {name}\n\n"
                "Click Save to use this headset from now on."))
            status.configure(text="")
            primary.configure(text="Save", command=lambda: save(sig, product))

        def advance():
            i = step["i"]
            if i >= 0:  # store the phase we just finished
                captured.append((plan[i][0], list(buffer)))
            buffer.clear()
            step["i"] = i + 1
            if step["i"] >= len(plan):
                finish_capture()
                return
            state, text = plan[step["i"]]
            info.configure(text=text)
            status.configure(text="Listening...")
            primary.configure(text="Next")

        def start():
            # Take the HID away from the main listener for the capture.
            self._capturing = True
            started["v"] = True
            try:
                self.listener.stop()
            except Exception:
                pass
            raw.start()
            captured.clear()
            buffer.clear()
            step["i"] = -1
            advance()
            primary.configure(command=advance)

        def resume_listener():
            self.listener = LinkListener(self.events, self._signature())
            self.listener.start()

        def save(sig, product):
            self.config["link_prefix"] = sig["prefix"]
            self.config["link_state_index"] = sig["state_index"]
            self.config["link_connected_value"] = sig["connected_value"]
            if product:
                self.config["headset_match"] = product
            self._headset_name = None  # re-derive display name
            save_config(self.config)
            close()

        def close():
            try:
                raw.stop()
            except Exception:
                pass
            self._capturing = False
            if started["v"]:      # only if we actually took over the HID
                resume_listener()
            self._wizard_win = None
            win.destroy()

        primary.configure(command=start)
        cancel.configure(command=close)
        win.protocol("WM_DELETE_WINDOW", close)
        win.update_idletasks()
        win.lift()
        win.attributes("-topmost", True)
        win.attributes("-topmost", False)

    # --- run ---
    def run(self):
        if not self.listener.start():
            def retry():
                while not self.listener.start():
                    time.sleep(5)
            threading.Thread(target=retry, daemon=True).start()

        threading.Thread(target=self.worker, daemon=True).start()

        def icon_thread():
            try:
                comtypes.CoInitialize()
            except OSError:
                pass
            self.icon.run()
        threading.Thread(target=icon_thread, daemon=True).start()

        # Tkinter owns the main thread.
        try:
            comtypes.CoInitialize()
        except OSError:
            pass
        self.tk_root = tk.Tk()
        self.tk_root.withdraw()
        self.tk_root.after(200, self._poll_requests)
        self.tk_root.mainloop()


if __name__ == "__main__":
    # Avoid a second instance within the SAME user session. The mutex is in the
    # session-local namespace so each logged-in user still gets their own
    # instance (audio defaults are per-user).
    try:
        import ctypes
        ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\HeadsetSwitcherMutex")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            sys.exit(0)
    except Exception:
        pass
    SwitcherApp().run()
