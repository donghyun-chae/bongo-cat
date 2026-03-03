#!/usr/bin/env python3
"""
Create a virtual serial pair and run the firmware simulator as a fake ESP32.

Requires `socat`:
  brew install socat

Typical usage:
  python3 simulator/start_virtual_esp32.py

This script will:
1) create two linked PTY devices via socat
2) launch simulator on one PTY
3) print the other PTY path to select in Electron
4) optionally launch Electron with --launch-electron
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional


PTY_REGEX = re.compile(r"PTY is (\S+)")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start virtual ESP32 serial bridge for simulator")
    parser.add_argument(
        "--sim-scale",
        type=str,
        default="2.0",
        help="Scale passed to simulator window: number (e.g. 1.33) or 'auto' (default: 2.0)",
    )
    parser.add_argument(
        "--sim-target-diagonal-inches",
        type=float,
        default=2.4,
        help="Target physical diagonal for --sim-scale auto (default: 2.4)",
    )
    parser.add_argument(
        "--sim-fps",
        type=int,
        default=60,
        help="FPS cap passed to simulator (default: 60)",
    )
    parser.add_argument(
        "--launch-electron",
        action="store_true",
        help="Also run `npm run dev` in bongo-cat-electron",
    )
    parser.add_argument(
        "--install-electron-deps",
        action="store_true",
        help="Run `npm install` in bongo-cat-electron if local electron is missing",
    )
    parser.add_argument(
        "--no-simulator",
        action="store_true",
        help="Only create and print virtual ports (do not launch simulator)",
    )
    return parser.parse_args()


def require_command(name: str) -> None:
    if shutil.which(name):
        return
    raise RuntimeError(
        f"Required command not found: {name}\n"
        f"Install it first, e.g. on macOS: brew install {name}"
    )


def read_two_ptys(proc: subprocess.Popen) -> tuple[str, str]:
    ptys: list[str] = []
    deadline = time.time() + 8.0

    while time.time() < deadline:
        line = proc.stderr.readline() if proc.stderr else ""
        if not line:
            if proc.poll() is not None:
                raise RuntimeError("socat exited before creating PTYs")
            continue
        line = line.strip()
        match = PTY_REGEX.search(line)
        if match:
            ptys.append(match.group(1))
            if len(ptys) == 2:
                return ptys[0], ptys[1]

    raise RuntimeError("Timed out while waiting for socat PTY paths")


def launch_process(
    cmd: list[str], cwd: Optional[Path] = None, env: Optional[dict[str, str]] = None
) -> subprocess.Popen:
    return subprocess.Popen(cmd, cwd=str(cwd) if cwd else None, env=env)


def electron_binary_exists(electron_dir: Path) -> bool:
    return (electron_dir / "node_modules" / ".bin" / "electron").exists()


def ensure_electron_dependencies(electron_dir: Path, npm_bin: str, install_if_missing: bool) -> None:
    if electron_binary_exists(electron_dir):
        return

    if not install_if_missing:
        raise RuntimeError(
            "Electron dependency is missing in bongo-cat-electron.\n"
            "Run:\n"
            "  cd bongo-cat-electron && npm install\n"
            "or re-run this script with --install-electron-deps"
        )

    print("[bridge] local electron not found; running npm install...")
    subprocess.run([npm_bin, "install"], cwd=str(electron_dir), check=True)

    if not electron_binary_exists(electron_dir):
        raise RuntimeError(
            "npm install completed but local electron is still missing in bongo-cat-electron/node_modules/.bin"
        )


def main() -> int:
    args = parse_args()
    root = Path(__file__).resolve().parents[1]
    simulator_script = root / "simulator" / "bongo_firmware_sim.py"
    electron_dir = root / "bongo-cat-electron"
    npm_bin = shutil.which("npm")

    try:
        require_command("socat")
    except RuntimeError as exc:
        print(f"[bridge] {exc}")
        return 1

    if args.launch_electron:
        if not npm_bin:
            print("[bridge] npm not found in PATH")
            return 1
        try:
            ensure_electron_dependencies(
                electron_dir=electron_dir,
                npm_bin=npm_bin,
                install_if_missing=args.install_electron_deps,
            )
        except Exception as exc:
            print(f"[bridge] {exc}")
            return 1

    socat_cmd = ["socat", "-d", "-d", "pty,raw,echo=0", "pty,raw,echo=0"]
    print(f"[bridge] starting: {' '.join(socat_cmd)}")
    socat_proc = subprocess.Popen(
        socat_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )

    simulator_proc: Optional[subprocess.Popen] = None
    electron_proc: Optional[subprocess.Popen] = None

    def cleanup(*_sig: object) -> None:
        for proc, name in (
            (electron_proc, "electron"),
            (simulator_proc, "simulator"),
            (socat_proc, "socat"),
        ):
            if proc and proc.poll() is None:
                print(f"[bridge] stopping {name}...")
                proc.terminate()
        for proc in (electron_proc, simulator_proc, socat_proc):
            if proc and proc.poll() is None:
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
        raise SystemExit(0)

    signal.signal(signal.SIGINT, cleanup)
    signal.signal(signal.SIGTERM, cleanup)

    try:
        sim_port, app_port = read_two_ptys(socat_proc)
        print(f"[bridge] simulator port : {sim_port}")
        print(f"[bridge] electron port  : {app_port}")
        print("[bridge] In Electron, click Refresh and connect to the electron port above.")

        if not args.no_simulator:
            sim_cmd = [
                sys.executable,
                str(simulator_script),
                "--serial-port",
                sim_port,
                "--scale",
                str(args.sim_scale),
                "--target-diagonal-inches",
                str(args.sim_target_diagonal_inches),
                "--fps",
                str(args.sim_fps),
                "--no-stdin",
            ]
            print(f"[bridge] launching simulator: {' '.join(sim_cmd)}")
            simulator_proc = launch_process(sim_cmd, cwd=root)

        if args.launch_electron:
            electron_cmd = [npm_bin, "run", "dev"]
            electron_env = dict(os.environ)
            electron_env["BONGO_CAT_EXTRA_PORT"] = app_port
            print(f"[bridge] launching electron: {' '.join(electron_cmd)} (cwd={electron_dir})")
            print(f"[bridge] injecting extra serial option into Electron: {app_port}")
            electron_proc = launch_process(electron_cmd, cwd=electron_dir, env=electron_env)

        # Supervise until any critical process exits.
        while True:
            if socat_proc.poll() is not None:
                raise RuntimeError("socat process exited unexpectedly")
            if simulator_proc and simulator_proc.poll() is not None:
                raise RuntimeError("simulator process exited")
            if electron_proc and electron_proc.poll() is not None:
                raise RuntimeError("electron process exited")
            time.sleep(0.2)

    except SystemExit:
        raise
    except Exception as exc:
        print(f"[bridge] error: {exc}")
        cleanup()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
