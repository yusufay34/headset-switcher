# Headset Switcher

Automatically switch the Windows 11 default audio devices when a **Logitech G522
Lightspeed** wireless headset powers on or off.

## The problem

The Lightspeed USB dongle stays enumerated as a sound device even when the
headset is powered off, so Windows never switches away from it. Turn the headset
off and your audio keeps going to a dead device instead of your speakers.

## How it works

The dongle emits a short HID report the moment the wireless link comes up or
drops. This app listens for that event and switches the Windows default
**output and input** accordingly:

- **Headset on**  → default speaker/mic switch to the headset.
- **Headset off** → default speaker/mic switch to your chosen fallback devices.

It runs as a small **system-tray app** with a settings window, and remembers the
last state so your audio is correct right after login.

> **Note on other headsets:** the on/off signal was reverse-engineered from the
> G522 and ships as the default, so **G522 works with no setup**. Other Logitech
> wireless headsets can be taught their own signal with the built-in **Set up
> headset** wizard (below). Non-Logitech headsets are not supported.

## Install (prebuilt)

1. Download `HeadsetSwitcher.exe` from the [Releases](../../releases) page.
2. Run it. The headphones icon appears in your system tray.

Windows SmartScreen may warn about an unrecognized app (the exe is unsigned) —
choose **More info → Run anyway**.

To have it start automatically for **every user** at logon, place the exe
somewhere permanent and run the installer as Administrator (see below).

## Configure

Right-click the tray icon:

- **Settings…** — choose the fallback speaker/microphone used when the headset
  is off, and whether to switch the microphone to the headset when it connects.
- **Set up headset…** — the wizard for non-G522 Logitech headsets (see below).
- **Re-apply now** — force a switch to match the current state.
- **Quit**

Settings are saved per user at `%APPDATA%\HeadsetSwitcher\config.json` (audio
defaults are per-user in Windows).

## Other Logitech headsets: the setup wizard

**Set up headset…** learns your headset's on/off signal:

1. Make sure the dongle is plugged in and the headset is **on**.
2. Follow the prompts, flipping the power switch off/on a couple of times.
3. It detects the signal and your headset name, then saves them.

The tray app then uses your learned signature instead of the G522 default.

## Build from source

Requires [uv](https://docs.astral.sh/uv/) and Python 3.14 on Windows.

```powershell
uv sync
powershell -ExecutionPolicy Bypass -File build.ps1
```

The standalone exe is written to `dist\HeadsetSwitcher.exe`.

## Install for all users (auto-start at logon)

Run in an **Administrator** PowerShell after building:

```powershell
powershell -ExecutionPolicy Bypass -File install.ps1
```

This copies the exe to `C:\Program Files\HeadsetSwitcher\` and adds a shortcut to
the all-users Startup folder so it launches in every user's session at logon.

**Uninstall:** delete the `HeadsetSwitcher.lnk` shortcut from the all-users
Startup folder (`shell:common startup`) and the `C:\Program Files\HeadsetSwitcher`
folder.

## Command-line / debugging

`g522_audio_switcher.py` is the detection + switching engine and can be run
directly:

```powershell
uv run python g522_audio_switcher.py --list   # list audio + Logitech HID devices
uv run python g522_audio_switcher.py --test   # print live connect/disconnect events
uv run python g522_audio_switcher.py          # run the switcher in the console
```

## How detection works (technical)

Querying the dongle (HID++ ping, battery, connection registers) is useless — it
answers from a cache regardless of the headset's real power state, and the
Windows audio endpoint also stays "active". The reliable signal is a spontaneous
report the dongle pushes on its vendor HID interface when the radio link changes:

```
50 23 05 00 03 00 00 <state>     state: 01 = connected, 00 = disconnected
```

The listener watches all Logitech vendor HID interfaces for a report matching a
configurable signature (prefix + state-byte index + connected value). The setup
wizard learns that signature for other models by diffing the HID traffic captured
while you toggle power.
