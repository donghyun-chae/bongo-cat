# Bongo Cat Firmware Screen Simulator

This simulator renders the firmware-like cat display on macOS/Linux/Windows without an ESP32 board.

It reuses the project's `Sprites/*.png` assets and supports the same command protocol used by `bongo_cat.ino` (for example: `SPEED:`, `STATS:`, `TIME:`, `STREAK_ON`, `IDLE_START`, etc.).

## 1) Install dependencies

```bash
cd simulator
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

## 2) Run the simulator

From repository root:

```bash
python3 simulator/bongo_firmware_sim.py
```

Optional flags:

```bash
python3 simulator/bongo_firmware_sim.py --scale 2 --fps 60 --serial-port /dev/ttys005
```

## 2.5) Run with virtual ESP32 serial pair (recommended for Electron integration)

Install `socat` once:

```bash
brew install socat
```

Then from repo root:

```bash
python3 simulator/start_virtual_esp32.py
```

The script prints two PTYs:
- `simulator port`: used internally by simulator
- `electron port`: select this in the Electron app
- The Electron dropdown should show this as `Virtual ESP32 (socat)`.

To auto-launch Electron too:

```bash
python3 simulator/start_virtual_esp32.py --launch-electron
```

For a smaller, more hardware-like window size:

```bash
python3 simulator/start_virtual_esp32.py --launch-electron --sim-scale 1.33
```

For automatic sizing close to a 2.4-inch physical diagonal:

```bash
python3 simulator/start_virtual_esp32.py --launch-electron --sim-scale auto
```

You can tune the target diagonal:

```bash
python3 simulator/start_virtual_esp32.py --launch-electron --sim-scale auto --sim-target-diagonal-inches 2.4
```

## 3) Control methods

1. Keyboard shortcuts in the simulator window
- `1`: slow typing (`SPEED:60`)
- `2`: normal typing (`SPEED:110`)
- `3`: fast typing (`SPEED:180`)
- `0`: stop (`STOP`)
- `i`: start idle progression (`IDLE_START`)
- `h`: streak on (`STREAK_ON`)
- `n`: streak off (`STREAK_OFF`)
- `b`: blink (`ANIM:BLINK`)
- `e`: ear twitch (`ANIM:EAR_TWITCH`)
- `Esc`: quit

2. Terminal commands (stdin)
- While script is running, type commands and press Enter:
```text
STATS:CPU:22,RAM:48,WPM:71
TIME:14:37
SPEED:120
STREAK_ON
```

3. Serial input (optional)
- Launch with `--serial-port` to receive commands from a serial peer.
- Useful with a virtual serial pair (for example `socat`) so the Electron app can talk to the simulator.

## Notes

- `SAVE_SETTINGS` and `LOAD_SETTINGS` are accepted as no-op commands in this desktop simulator.
- By default, if no `TIME:` command arrives for 3 seconds, the clock falls back to local system time.
