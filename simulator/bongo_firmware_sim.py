#!/usr/bin/env python3
"""
Bongo Cat firmware display simulator for desktop environments.

This script emulates the visual state machine from bongo_cat.ino and renders
the layered cat sprites inside a desktop window. It accepts the same serial
commands as the firmware over:
1) stdin (type commands in the terminal), and/or
2) an optional serial port (--serial-port).
"""

from __future__ import annotations

import argparse
import queue
import random
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional, Tuple

try:
    import pygame
except ImportError:  # pragma: no cover - user environment dependency
    pygame = None

try:
    import serial
except ImportError:  # pragma: no cover - optional dependency
    serial = None


SCREEN_WIDTH = 240
SCREEN_HEIGHT = 320
CAT_SIZE = 64
SCREEN_DIAGONAL_PX = 400.0  # sqrt(240^2 + 320^2)

# Keep parity with the firmware behavior.
TYPING_TIMEOUT_MS = 2000
PYTHON_TIMEOUT_MS = 5000

LAYER_BODY = 0
LAYER_FACE = 1
LAYER_TABLE = 2
LAYER_PAWS = 3
LAYER_EFFECTS = 4
NUM_LAYERS = 5

ANIM_STATE_IDLE_STAGE1 = 0
ANIM_STATE_IDLE_STAGE2 = 1
ANIM_STATE_IDLE_STAGE3 = 2
ANIM_STATE_IDLE_STAGE4 = 3
ANIM_STATE_TYPING_SLOW = 4
ANIM_STATE_TYPING_NORMAL = 5
ANIM_STATE_TYPING_FAST = 6
ANIM_STATE_TYPING_STREAK = 7


@dataclass
class Settings:
    show_cpu: bool = True
    show_ram: bool = True
    show_wpm: bool = True
    show_time: bool = True
    time_format_24h: bool = True
    sleep_timeout_minutes: int = 5
    animation_sensitivity: float = 1.0


@dataclass
class SpriteManager:
    current_sprites: list[Optional[str]] = field(default_factory=lambda: [None] * NUM_LAYERS)
    current_state: int = ANIM_STATE_IDLE_STAGE1
    state_start_time: int = 0
    blink_timer: int = 0
    ear_twitch_timer: int = 0
    effect_timer: int = 0
    effect_frame: int = 0
    paw_animation_active: bool = False
    paw_frame: int = 0
    paw_timer: int = 0
    animation_speed_ms: int = 200
    click_effect_left: bool = False
    idle_progression_enabled: bool = False
    last_typing_time: int = 0
    is_streak_mode: bool = False
    blink_start_time: int = 0
    blinking: bool = False
    ear_twitch_start_time: int = 0
    ear_twitching: bool = False


class BongoFirmwareSimulator:
    def __init__(
        self,
        scale: str | float = 2.0,
        fps: int = 60,
        auto_time: bool = True,
        enable_stdin: bool = True,
        serial_port: Optional[str] = None,
        baud_rate: int = 115200,
        target_diagonal_inches: float = 2.4,
    ) -> None:
        if pygame is None:
            raise RuntimeError(
                "pygame is not installed. Run: pip install -r simulator/requirements.txt"
            )

        self.scale_input = str(scale)
        self.fps = max(1, fps)
        self.auto_time = auto_time
        self.enable_stdin = enable_stdin
        self.serial_port = serial_port
        self.baud_rate = baud_rate
        self.target_diagonal_inches = max(0.5, float(target_diagonal_inches))

        self.project_root = Path(__file__).resolve().parents[1]
        self.running = True
        self.start_time = time.perf_counter()
        self.command_queue: queue.Queue[tuple[str, Optional[Callable[[str], None]]]] = queue.Queue()

        self.settings = Settings()
        self.sprite_manager = SpriteManager()

        self.python_control_mode = True
        self.last_command_time = 0
        self.last_time_command_ms = -1

        self.cpu_usage = 0
        self.ram_usage = 0
        self.wpm_speed = 0
        self.current_time_str = "00:00"

        # Cat position uses firmware logic translated to top-left coordinates.
        self.cat_x = (SCREEN_WIDTH // 2) - (CAT_SIZE // 2) + 12
        self.cat_y = (SCREEN_HEIGHT // 2) - (CAT_SIZE // 2) + 50

        pygame.init()
        self.scale = self._resolve_scale(self.scale_input, self.target_diagonal_inches)
        pygame.display.set_caption("Bongo Cat Firmware Simulator")
        self.window_width = max(1, int(round(SCREEN_WIDTH * self.scale)))
        self.window_height = max(1, int(round(SCREEN_HEIGHT * self.scale)))
        self.window = pygame.display.set_mode((self.window_width, self.window_height))
        self.screen = pygame.Surface((SCREEN_WIDTH, SCREEN_HEIGHT), flags=pygame.SRCALPHA)
        self.clock = pygame.time.Clock()
        self.font = pygame.font.SysFont("Courier New", 16)
        self.sprites = self._load_sprites()

        self._init_sprite_manager()

    def _detect_effective_monitor_ppi(self) -> Optional[float]:
        """Best-effort DPI detection for auto-scale mode.

        Tk often reports logical DPI; combine it with pygame desktop-vs-logical width
        ratio to approximate effective pixel DPI on HiDPI displays.
        """
        try:
            import tkinter as tk

            root = tk.Tk()
            root.withdraw()
            logical_dpi = float(root.winfo_fpixels("1i"))
            tk_width = float(root.winfo_screenwidth())
            root.destroy()
            if logical_dpi <= 0 or tk_width <= 0:
                return None

            scale_factor = 1.0
            try:
                desktop_sizes = pygame.display.get_desktop_sizes()
                if desktop_sizes:
                    desktop_width = float(desktop_sizes[0][0])
                    ratio = desktop_width / tk_width
                    if 1.0 <= ratio <= 3.0:
                        scale_factor = ratio
            except Exception:
                pass

            effective_ppi = logical_dpi * scale_factor
            if 50.0 <= effective_ppi <= 500.0:
                return effective_ppi
            return None
        except Exception:
            return None

    def _resolve_scale(self, scale_input: str | float, target_diagonal_inches: float) -> float:
        text = str(scale_input).strip().lower()
        if text != "auto":
            try:
                return max(0.5, float(text))
            except ValueError:
                raise ValueError(
                    f"Invalid --scale value: {scale_input}. Use a number (e.g. 1.33) or 'auto'."
                )

        detected_ppi = self._detect_effective_monitor_ppi()
        if detected_ppi is None:
            fallback = 1.33
            print(f"[sim] auto-scale fallback -> {fallback:.2f} (monitor DPI unavailable)")
            return fallback

        auto_scale = (target_diagonal_inches * detected_ppi) / SCREEN_DIAGONAL_PX
        # Keep practical bounds for desktop usage.
        auto_scale = max(0.6, min(3.0, auto_scale))
        print(
            f"[sim] auto-scale -> {auto_scale:.2f} "
            f"(monitor ~{detected_ppi:.1f} PPI, target {target_diagonal_inches:.2f}\")"
        )
        return auto_scale

    def millis(self) -> int:
        return int((time.perf_counter() - self.start_time) * 1000)

    @staticmethod
    def _rand_range(start: int, stop: int) -> int:
        # Arduino random(start, stop) semantics: [start, stop)
        return random.randrange(start, stop)

    def _load_sprites(self) -> Dict[str, pygame.Surface]:
        sprite_paths = {
            "standardbody1": self.project_root / "Sprites/body/standardbody1.png",
            "bodyeartwitch": self.project_root / "Sprites/body/bodyeartwitch.png",
            "stock_face": self.project_root / "Sprites/face/stock_face.png",
            "happy_face": self.project_root / "Sprites/face/happy_face.png",
            "blink_face": self.project_root / "Sprites/face/blink_face.png",
            "sleepy_face": self.project_root / "Sprites/face/sleepy_face.png",
            "leftpawdown": self.project_root / "Sprites/paws/leftpawdown.png",
            "rightpawdown": self.project_root / "Sprites/paws/rightpawdown.png",
            "twopawsup": self.project_root / "Sprites/paws/twopawsup.png",
            "table1": self.project_root / "Sprites/table/table1.png",
            "left_click_effect": self.project_root / "Sprites/effects/left_click_effect.png",
            "right_click_effect": self.project_root / "Sprites/effects/right_click_effect.png",
            "sleepy1": self.project_root / "Sprites/effects/sleepy1.png",
            "sleepy2": self.project_root / "Sprites/effects/sleepy2.png",
            "sleepy3": self.project_root / "Sprites/effects/sleepy3.png",
        }

        loaded: Dict[str, pygame.Surface] = {}
        for name, path in sprite_paths.items():
            if not path.exists():
                raise FileNotFoundError(f"Missing sprite asset: {path}")
            loaded[name] = pygame.image.load(str(path)).convert_alpha()
        return loaded

    def _init_sprite_manager(self) -> None:
        now = self.millis()
        sm = self.sprite_manager
        sm.current_sprites[LAYER_BODY] = "standardbody1"
        sm.current_sprites[LAYER_FACE] = "stock_face"
        sm.current_sprites[LAYER_TABLE] = "table1"
        sm.current_sprites[LAYER_PAWS] = "twopawsup"
        sm.current_sprites[LAYER_EFFECTS] = None

        sm.current_state = ANIM_STATE_IDLE_STAGE1
        sm.state_start_time = now
        sm.blink_timer = now + self._rand_range(3000, 8000)
        sm.ear_twitch_timer = now + self._rand_range(10000, 30000)
        sm.effect_timer = 0
        sm.effect_frame = 0
        sm.paw_animation_active = False
        sm.paw_frame = 0
        sm.paw_timer = 0
        sm.animation_speed_ms = 200
        sm.click_effect_left = False
        sm.idle_progression_enabled = False
        sm.last_typing_time = 0
        sm.is_streak_mode = False
        sm.blink_start_time = 0
        sm.blinking = False
        sm.ear_twitch_start_time = 0
        sm.ear_twitching = False

    def _calculate_sleep_stage_timing(self, timeout_minutes: int) -> Tuple[int, int, int]:
        total_ms = timeout_minutes * 60 * 1000
        min_stage2, max_stage2 = 5000, 60000
        min_stage3, max_stage3 = 3000, 30000

        if timeout_minutes <= 3:
            stage2 = max(min_stage2, min(max_stage2, int(total_ms * 0.25)))
            stage3 = max(min_stage3, min(max_stage3, int(total_ms * 0.15)))
        elif timeout_minutes <= 10:
            stage2 = max(min_stage2, min(max_stage2, int(total_ms * 0.20)))
            stage3 = max(min_stage3, min(max_stage3, int(total_ms * 0.10)))
        else:
            stage2 = max(min_stage2, min(max_stage2, int(total_ms * 0.15)))
            stage3 = max(min_stage3, min(max_stage3, int(total_ms * 0.05)))

        stage1 = total_ms - stage2 - stage3
        return stage1, stage2, stage3

    def _set_face_for_context(self) -> None:
        sm = self.sprite_manager
        if sm.current_state in (ANIM_STATE_IDLE_STAGE3, ANIM_STATE_IDLE_STAGE4):
            sm.current_sprites[LAYER_FACE] = "sleepy_face"
        elif sm.is_streak_mode and sm.paw_animation_active:
            sm.current_sprites[LAYER_FACE] = "happy_face"
        else:
            sm.current_sprites[LAYER_FACE] = "stock_face"

    def set_state(self, new_state: int, now: int) -> None:
        sm = self.sprite_manager
        sm.current_state = new_state
        sm.state_start_time = now

        if new_state in (ANIM_STATE_TYPING_SLOW, ANIM_STATE_TYPING_NORMAL, ANIM_STATE_TYPING_FAST):
            sm.last_typing_time = now

        sm.current_sprites[LAYER_BODY] = "standardbody1"
        sm.current_sprites[LAYER_TABLE] = "table1"

        if new_state == ANIM_STATE_IDLE_STAGE1:
            sm.current_sprites[LAYER_PAWS] = "twopawsup"
            sm.current_sprites[LAYER_EFFECTS] = None
            sm.current_sprites[LAYER_FACE] = "stock_face"
            sm.paw_animation_active = False
        elif new_state == ANIM_STATE_IDLE_STAGE2:
            sm.current_sprites[LAYER_PAWS] = None
            sm.current_sprites[LAYER_EFFECTS] = None
            sm.current_sprites[LAYER_FACE] = "stock_face"
            sm.paw_animation_active = False
        elif new_state == ANIM_STATE_IDLE_STAGE3:
            sm.current_sprites[LAYER_PAWS] = None
            sm.current_sprites[LAYER_EFFECTS] = None
            sm.current_sprites[LAYER_FACE] = "sleepy_face"
            sm.paw_animation_active = False
        elif new_state == ANIM_STATE_IDLE_STAGE4:
            sm.current_sprites[LAYER_PAWS] = None
            sm.current_sprites[LAYER_FACE] = "sleepy_face"
            sm.paw_animation_active = False
            sm.effect_timer = now
        elif new_state in (ANIM_STATE_TYPING_SLOW, ANIM_STATE_TYPING_NORMAL, ANIM_STATE_TYPING_FAST):
            sm.current_sprites[LAYER_FACE] = "happy_face" if sm.is_streak_mode else "stock_face"
            sm.current_sprites[LAYER_EFFECTS] = None
            sm.current_sprites[LAYER_PAWS] = "leftpawdown"
            sm.paw_animation_active = True
            sm.paw_frame = 0
            sm.paw_timer = now
            sm.idle_progression_enabled = False
        elif new_state == ANIM_STATE_TYPING_STREAK:
            sm.current_sprites[LAYER_FACE] = "happy_face"
            sm.current_sprites[LAYER_PAWS] = "leftpawdown"
            sm.paw_animation_active = True
            sm.paw_frame = 0
            sm.paw_timer = now
            sm.idle_progression_enabled = False

    def _update_sprite_manager(self, now: int) -> None:
        sm = self.sprite_manager

        if sm.paw_animation_active and sm.last_typing_time > 0:
            if now - sm.last_typing_time > TYPING_TIMEOUT_MS:
                sm.paw_animation_active = False
                sm.current_sprites[LAYER_EFFECTS] = None

        if self.python_control_mode and now - self.last_command_time > PYTHON_TIMEOUT_MS:
            self.python_control_mode = False
            sm.idle_progression_enabled = True

        if sm.idle_progression_enabled or not self.python_control_mode:
            stage1, stage2, stage3 = self._calculate_sleep_stage_timing(self.settings.sleep_timeout_minutes)
            elapsed = now - sm.state_start_time
            if sm.current_state == ANIM_STATE_IDLE_STAGE1 and elapsed > stage1:
                self.set_state(ANIM_STATE_IDLE_STAGE2, now)
            elif sm.current_state == ANIM_STATE_IDLE_STAGE2 and elapsed > stage2:
                self.set_state(ANIM_STATE_IDLE_STAGE3, now)
            elif sm.current_state == ANIM_STATE_IDLE_STAGE3 and elapsed > stage3:
                self.set_state(ANIM_STATE_IDLE_STAGE4, now)

        if sm.paw_animation_active:
            speed = max(1, sm.animation_speed_ms)
            if now - sm.paw_timer >= speed:
                sm.paw_frame = (sm.paw_frame + 1) % 4
                if sm.paw_frame == 0:
                    sm.current_sprites[LAYER_PAWS] = "leftpawdown"
                    if sm.current_state in (ANIM_STATE_TYPING_FAST, ANIM_STATE_TYPING_STREAK):
                        sm.current_sprites[LAYER_EFFECTS] = "left_click_effect"
                    else:
                        sm.current_sprites[LAYER_EFFECTS] = None
                elif sm.paw_frame == 1:
                    sm.current_sprites[LAYER_PAWS] = "twopawsup"
                    sm.current_sprites[LAYER_EFFECTS] = None
                elif sm.paw_frame == 2:
                    sm.current_sprites[LAYER_PAWS] = "rightpawdown"
                    if sm.current_state in (ANIM_STATE_TYPING_FAST, ANIM_STATE_TYPING_STREAK):
                        sm.current_sprites[LAYER_EFFECTS] = "right_click_effect"
                    else:
                        sm.current_sprites[LAYER_EFFECTS] = None
                else:
                    sm.current_sprites[LAYER_PAWS] = "twopawsup"
                    sm.current_sprites[LAYER_EFFECTS] = None
                sm.paw_timer = now
        else:
            if sm.current_state == ANIM_STATE_IDLE_STAGE1:
                sm.current_sprites[LAYER_PAWS] = "twopawsup"
            elif ANIM_STATE_IDLE_STAGE2 <= sm.current_state <= ANIM_STATE_IDLE_STAGE4:
                sm.current_sprites[LAYER_PAWS] = None
            if sm.current_state != ANIM_STATE_IDLE_STAGE4:
                sm.current_sprites[LAYER_EFFECTS] = None

        if sm.current_state == ANIM_STATE_IDLE_STAGE4:
            if now - sm.effect_timer > 1000:
                sm.effect_frame = (sm.effect_frame + 1) % 3
                sm.current_sprites[LAYER_EFFECTS] = ["sleepy1", "sleepy2", "sleepy3"][sm.effect_frame]
                sm.effect_timer = now

        can_blink = sm.current_state not in (ANIM_STATE_IDLE_STAGE3, ANIM_STATE_IDLE_STAGE4)
        if not sm.blinking and now >= sm.blink_timer and can_blink:
            sm.blinking = True
            sm.blink_start_time = now
            sm.current_sprites[LAYER_FACE] = "blink_face"
        elif sm.blinking and now - sm.blink_start_time > 200:
            sm.blinking = False
            self._set_face_for_context()
            if can_blink:
                sm.blink_timer = now + self._rand_range(3000, 8000)
            else:
                sm.blink_timer = now + self._rand_range(5000, 10000)

        if not sm.ear_twitching and now >= sm.ear_twitch_timer:
            sm.ear_twitching = True
            sm.ear_twitch_start_time = now
            sm.current_sprites[LAYER_BODY] = "bodyeartwitch"
        elif sm.ear_twitching and now - sm.ear_twitch_start_time > 500:
            sm.ear_twitching = False
            sm.current_sprites[LAYER_BODY] = "standardbody1"
            sm.ear_twitch_timer = now + self._rand_range(10000, 30000)

    def _formatted_time(self) -> str:
        if self.settings.time_format_24h:
            return self.current_time_str
        try:
            hour = int(self.current_time_str[0:2])
            minute = self.current_time_str[3:5]
            am_pm = "PM" if hour >= 12 else "AM"
            if hour == 0:
                hour = 12
            elif hour > 12:
                hour -= 12
            return f"{hour}:{minute} {am_pm}"
        except Exception:
            return self.current_time_str

    def _draw_text(self, text: str, x: int, y: int) -> None:
        surf = self.font.render(text, False, (0, 0, 0))
        self.screen.blit(surf, (x, y))

    def _render(self) -> None:
        self.screen.fill((255, 255, 255, 255))
        for layer in range(NUM_LAYERS):
            key = self.sprite_manager.current_sprites[layer]
            if key is None:
                continue
            self.screen.blit(self.sprites[key], (self.cat_x, self.cat_y))

        if self.settings.show_cpu:
            self._draw_text(f"CPU: {self.cpu_usage}%", 5, 5)
        if self.settings.show_ram:
            self._draw_text(f"RAM: {self.ram_usage}%", 5, 25)
        if self.settings.show_wpm:
            self._draw_text(f"WPM: {self.wpm_speed}", 5, 45)
        if self.settings.show_time:
            text = self._formatted_time()
            surf = self.font.render(text, False, (0, 0, 0))
            self.screen.blit(surf, (SCREEN_WIDTH - surf.get_width() - 5, 5))

        if abs(self.scale - 1.0) < 1e-6:
            self.window.blit(self.screen, (0, 0))
        else:
            scaled = pygame.transform.scale(self.screen, (self.window_width, self.window_height))
            self.window.blit(scaled, (0, 0))
        pygame.display.flip()

    def _parse_stats(self, stats_body: str) -> None:
        # Format: CPU:45,RAM:67,WPM:23
        parts = {}
        for segment in stats_body.split(","):
            if ":" not in segment:
                continue
            k, v = segment.split(":", 1)
            parts[k.strip().upper()] = v.strip()
        self.cpu_usage = int(parts.get("CPU", self.cpu_usage))
        self.ram_usage = int(parts.get("RAM", self.ram_usage))
        self.wpm_speed = int(parts.get("WPM", self.wpm_speed))

    def _trigger_blink(self, now: int) -> None:
        sm = self.sprite_manager
        sm.blinking = True
        sm.blink_start_time = now
        sm.current_sprites[LAYER_FACE] = "blink_face"
        sm.blink_timer = now + self._rand_range(3000, 8000)

    def _trigger_ear_twitch(self, now: int) -> None:
        sm = self.sprite_manager
        sm.ear_twitching = True
        sm.ear_twitch_start_time = now
        sm.current_sprites[LAYER_BODY] = "bodyeartwitch"
        sm.ear_twitch_timer = now + self._rand_range(10000, 30000)

    def apply_command(self, raw_command: str) -> list[str]:
        command = raw_command.strip()
        if not command:
            return []

        now = self.millis()
        self.last_command_time = now
        self.python_control_mode = True
        sm = self.sprite_manager
        responses: list[str] = []

        try:
            if command.startswith("SPEED:"):
                speed = max(0, int(command[6:]))
                if speed == 0:
                    self.set_state(ANIM_STATE_IDLE_STAGE1, now)
                elif speed < 80:
                    self.set_state(ANIM_STATE_TYPING_SLOW, now)
                elif speed < 150:
                    self.set_state(ANIM_STATE_TYPING_NORMAL, now)
                else:
                    self.set_state(ANIM_STATE_TYPING_FAST, now)

                old_speed = sm.animation_speed_ms
                sm.animation_speed_ms = speed
                if sm.paw_animation_active and abs(speed - old_speed) > 50:
                    sm.paw_timer = now
                sm.idle_progression_enabled = False
            elif command == "STOP":
                self.set_state(ANIM_STATE_IDLE_STAGE1, now)
                sm.idle_progression_enabled = False
                self.python_control_mode = True
            elif command == "IDLE_START":
                self.set_state(ANIM_STATE_IDLE_STAGE1, now)
                sm.idle_progression_enabled = True
                self.python_control_mode = False
            elif command == "IDLE":
                self.set_state(ANIM_STATE_IDLE_STAGE1, now)
                responses.append("PONG")
            elif command == "HEARTBEAT":
                pass
            elif command == "STREAK_ON":
                sm.is_streak_mode = True
                self._set_face_for_context()
            elif command == "STREAK_OFF":
                sm.is_streak_mode = False
                self._set_face_for_context()
            elif command.startswith("STATS:"):
                self._parse_stats(command[6:])
            elif command.startswith("TIME:"):
                value = command[5:]
                if len(value) == 5 and value[2] == ":":
                    self.current_time_str = value
                    self.last_time_command_ms = now
            elif command.startswith("CPU:"):
                self.cpu_usage = int(command[4:])
            elif command.startswith("RAM:"):
                self.ram_usage = int(command[4:])
            elif command.startswith("WPM:"):
                self.wpm_speed = int(command[4:])
            elif command == "PING":
                responses.append("PONG")
            elif command.startswith("ANIM:"):
                anim = command[5:]
                if anim == "IDLE_1":
                    self.set_state(ANIM_STATE_IDLE_STAGE1, now)
                elif anim == "IDLE_2":
                    self.set_state(ANIM_STATE_IDLE_STAGE2, now)
                elif anim == "IDLE_3":
                    self.set_state(ANIM_STATE_IDLE_STAGE3, now)
                elif anim == "IDLE_4":
                    self.set_state(ANIM_STATE_IDLE_STAGE4, now)
                elif anim == "BLINK":
                    self._trigger_blink(now)
                elif anim == "EAR_TWITCH":
                    self._trigger_ear_twitch(now)
                responses.append("PONG")
            elif command.startswith("DISPLAY_CPU:"):
                self.settings.show_cpu = command[12:] == "ON"
            elif command.startswith("DISPLAY_RAM:"):
                self.settings.show_ram = command[12:] == "ON"
            elif command.startswith("DISPLAY_WPM:"):
                self.settings.show_wpm = command[12:] == "ON"
            elif command.startswith("DISPLAY_TIME:"):
                self.settings.show_time = command[13:] == "ON"
            elif command.startswith("TIME_FORMAT:"):
                self.settings.time_format_24h = command[12:] == "24"
            elif command.startswith("SLEEP_TIMEOUT:"):
                timeout = int(command[14:])
                if 1 <= timeout <= 60:
                    self.settings.sleep_timeout_minutes = timeout
            elif command.startswith("SENSITIVITY:"):
                sensitivity = float(command[12:])
                if 0.1 <= sensitivity <= 5.0:
                    self.settings.animation_sensitivity = sensitivity
            elif command == "RESET_SETTINGS":
                self.settings = Settings()
            elif command in ("SAVE_SETTINGS", "LOAD_SETTINGS"):
                # In this desktop simulator settings persistence is intentionally no-op.
                pass
            else:
                print(f"[sim] Unknown command: {command}")
        except ValueError:
            print(f"[sim] Invalid command value: {command}")

        return responses

    def _start_stdin_thread(self) -> None:
        def worker() -> None:
            while self.running:
                line = sys.stdin.readline()
                if not line:
                    break
                self.command_queue.put((line.rstrip("\n"), None))

        thread = threading.Thread(target=worker, daemon=True, name="stdin-command-thread")
        thread.start()

    def _start_serial_thread(self) -> None:
        if not self.serial_port:
            return
        if serial is None:
            print(
                "[sim] pyserial is not installed; serial input disabled. "
                "Install with: pip install -r simulator/requirements.txt"
            )
            return

        def worker() -> None:
            try:
                with serial.Serial(self.serial_port, self.baud_rate, timeout=0.05) as ser:
                    print(f"[sim] Listening on serial {self.serial_port} @ {self.baud_rate}")
                    while self.running:
                        raw = ser.readline()
                        if not raw:
                            continue
                        cmd = raw.decode(errors="ignore").strip()

                        def responder(msg: str, port=ser) -> None:
                            port.write(f"{msg}\n".encode())

                        self.command_queue.put((cmd, responder))
            except Exception as exc:
                print(f"[sim] Serial worker stopped: {exc}")

        thread = threading.Thread(target=worker, daemon=True, name="serial-command-thread")
        thread.start()

    def _apply_keyboard_shortcuts(self, event: pygame.event.Event) -> None:
        if event.key == pygame.K_0:
            self.command_queue.put(("STOP", None))
        elif event.key == pygame.K_1:
            self.command_queue.put(("SPEED:60", None))
        elif event.key == pygame.K_2:
            self.command_queue.put(("SPEED:110", None))
        elif event.key == pygame.K_3:
            self.command_queue.put(("SPEED:180", None))
        elif event.key == pygame.K_i:
            self.command_queue.put(("IDLE_START", None))
        elif event.key == pygame.K_h:
            self.command_queue.put(("STREAK_ON", None))
        elif event.key == pygame.K_n:
            self.command_queue.put(("STREAK_OFF", None))
        elif event.key == pygame.K_b:
            self.command_queue.put(("ANIM:BLINK", None))
        elif event.key == pygame.K_e:
            self.command_queue.put(("ANIM:EAR_TWITCH", None))
        elif event.key == pygame.K_t:
            self.command_queue.put(("TIME:12:34", None))

    def _tick_auto_time(self, now: int) -> None:
        if not self.auto_time:
            return
        if self.last_time_command_ms >= 0 and (now - self.last_time_command_ms) <= 3000:
            return
        self.current_time_str = time.strftime("%H:%M")

    def run(self) -> None:
        print("[sim] Controls: 1/2/3 typing speed, 0 stop, i idle_start, h/n streak on/off, b blink, e ear.")
        print("[sim] You can also type firmware commands in this terminal, e.g. STATS:CPU:33,RAM:42,WPM:55")

        if self.enable_stdin:
            self._start_stdin_thread()
        self._start_serial_thread()

        while self.running:
            now = self.millis()
            self._tick_auto_time(now)

            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    self.running = False
                elif event.type == pygame.KEYDOWN:
                    if event.key == pygame.K_ESCAPE:
                        self.running = False
                    else:
                        self._apply_keyboard_shortcuts(event)

            while True:
                try:
                    command, responder = self.command_queue.get_nowait()
                except queue.Empty:
                    break
                responses = self.apply_command(command)
                if responder:
                    for msg in responses:
                        responder(msg)
                else:
                    for msg in responses:
                        print(msg)

            self._update_sprite_manager(now)
            self._render()
            self.clock.tick(self.fps)

        pygame.quit()


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Bongo Cat firmware display simulator")
    parser.add_argument(
        "--scale",
        type=str,
        default="2.0",
        help="Window scale factor: number (e.g. 1.33) or 'auto' (default: 2.0)",
    )
    parser.add_argument(
        "--target-diagonal-inches",
        type=float,
        default=2.4,
        help="Target physical diagonal size used when --scale auto (default: 2.4)",
    )
    parser.add_argument("--fps", type=int, default=60, help="Render FPS cap (default: 60)")
    parser.add_argument(
        "--no-auto-time",
        action="store_true",
        help="Disable local clock fallback (only TIME: commands update the clock)",
    )
    parser.add_argument(
        "--no-stdin",
        action="store_true",
        help="Disable reading commands from stdin",
    )
    parser.add_argument("--serial-port", type=str, default=None, help="Optional serial port path")
    parser.add_argument("--baud-rate", type=int, default=115200, help="Serial baud rate")
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        simulator = BongoFirmwareSimulator(
            scale=args.scale,
            fps=args.fps,
            auto_time=not args.no_auto_time,
            enable_stdin=not args.no_stdin,
            serial_port=args.serial_port,
            baud_rate=args.baud_rate,
            target_diagonal_inches=args.target_diagonal_inches,
        )
        simulator.run()
        return 0
    except Exception as exc:
        print(f"[sim] Startup failed: {exc}")
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
