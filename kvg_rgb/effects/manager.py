"""
Effect manager for per-zone animated effects.
"""
from openrgb import OpenRGBClient
from openrgb.utils import RGBColor
from ..core import apply_brightness_saturation
import time
import math
import threading
import json
import logging
from typing import Dict, Optional, Tuple

# A zone that keeps failing every frame (bad device/zone index, hardware
# rejecting the write, ...) gets logged once and then backed off instead of
# retrying at the full 20 FPS -- otherwise one broken target floods the log
# at ~20 lines/sec forever and drowns out everything else happening.
MAX_CONSECUTIVE_FAILURES = 10
FAILURE_BACKOFF_SECONDS = 5.0

logger = logging.getLogger(__name__)


class EffectManager:
    """Manages per-zone effects in a background thread.

    Shares RGBController's OpenRGB client (serialized with hw_lock). A second
    SDK client racing the color-picker thread is what made a zone flash
    random colors while you were trying to paint it.
    """

    def __init__(self, controller):
        """
        Args:
            controller: The shared RGBController. Effects write through its
                client under controller.hw_lock rather than opening their own.
        """
        self.controller = controller
        self.running = False
        self.thread = None
        self.active_effects = {}  # {(device_idx, zone_idx): {'type': ..., 'params': ...}}
        self.lock = threading.Lock()
        # Set by load_effects_from_db(); used to pick up brightness/saturation
        # changes for zones that are currently running an effect.
        self.db = None
        self._adjustments = {}  # {(device_idx, zone_idx): (brightness, saturation)}
        # Devices we've already put in Direct mode on the *current* connection.
        # Reset whenever the controller rebuilds its client.
        self._modes_asserted = set()
        self._client_id = None
        # {(device_idx, zone_idx): [consecutive_failure_count, next_retry_time]}
        self._failures = {}
    
    def start(self):
        """Start the effect manager thread."""
        if self.running:
            return
        
        self.running = True
        self.thread = threading.Thread(target=self._run_effects_loop, daemon=True)
        self.thread.start()
        logger.info("Effect manager started")
    
    def stop(self):
        """Stop the effect manager thread."""
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)
        logger.info("Effect manager stopped")
    
    def set_effect(self, device_index: int, zone_index: int, effect_type: str, effect_params: Optional[str] = None):
        """
        Set an effect for a zone.
        
        Args:
            device_index: Device index
            zone_index: Zone index
            effect_type: Effect type ('static', 'rainbow', 'breathing', 'wave', 'cycle')
            effect_params: JSON string with effect parameters
        """
        with self.lock:
            key = (device_index, zone_index)
            # A newly (re)configured effect deserves a clean shot at running,
            # not to inherit whatever backoff a previous effect on this zone
            # had racked up.
            self._failures.pop(key, None)

            if effect_type == 'static':
                # Remove effect (will show static color)
                if key in self.active_effects:
                    del self.active_effects[key]
            else:
                # Parse params
                params = json.loads(effect_params) if effect_params else {}
                self.active_effects[key] = {
                    'type': effect_type,
                    'params': params,
                    'start_time': time.time()
                }
            
            logger.info(f"Set effect for device {device_index}, zone {zone_index}: {effect_type}")
    
    def clear_effect(self, device_index: int, zone_index: int):
        """
        Clear effect for a zone.
        
        Args:
            device_index: Device index
            zone_index: Zone index
        """
        with self.lock:
            key = (device_index, zone_index)
            self._failures.pop(key, None)
            if key in self.active_effects:
                del self.active_effects[key]
                logger.info(f"Cleared effect for device {device_index}, zone {zone_index}")
    
    def load_effects_from_db(self, db):
        """
        Load all effects from database.
        
        Args:
            db: ColorDatabase instance
        """
        self.db = db
        effects = db.get_all_effects()
        running = []
        with self.lock:
            for device_idx, zone_idx, effect_type, effect_params in effects:
                if effect_type != 'static':
                    params = json.loads(effect_params) if effect_params else {}
                    key = (device_idx, zone_idx)
                    self.active_effects[key] = {
                        'type': effect_type,
                        'params': params,
                        'start_time': time.time()
                    }
                    running.append(f"device {device_idx} zone {zone_idx}={effect_type}")
        logger.info(
            f"Loaded {len(running)} effects from database"
            + (f": {', '.join(running)}" if running else "")
        )

    def _refresh_adjustments(self):
        """
        Re-read brightness/saturation for the zones currently running effects.

        Effects generate their colors from elapsed time, so without this they
        ignored the brightness/saturation sliders entirely — moving those did
        nothing while any effect was running. Polled here (roughly once a
        second) rather than pushed from the API so it stays correct no matter
        how the values change.
        """
        if self.db is None:
            return
        with self.lock:
            keys = list(self.active_effects.keys())
        adjustments = {}
        for device_idx, zone_idx in keys:
            try:
                adjustments[(device_idx, zone_idx)] = self.db.get_brightness_saturation(device_idx, zone_idx)
            except Exception:
                adjustments[(device_idx, zone_idx)] = (100, 100)
        self._adjustments = adjustments
    
    def _run_effects_loop(self):
        """Main effect loop running in background thread.

        Writes go through the shared RGBController client under hw_lock.
        Connection liveness is the controller's job (ensure_connected);
        this loop just applies frames.
        """
        # Re-read brightness/saturation roughly once a second.
        ADJUST_EVERY = 20
        ticks = 0

        while self.running:
            try:
                ticks += 1
                if ticks % ADJUST_EVERY == 1:
                    self._refresh_adjustments()

                with self.lock:
                    effects_to_apply = dict(self.active_effects)

                if not effects_to_apply:
                    time.sleep(0.05)
                    continue

                now = time.time()
                with self.controller.hw_lock:
                    self.controller.ensure_connected()
                    client = self.controller.client
                    client_id = id(client)
                    if client_id != self._client_id:
                        # Fresh Device objects; Direct mode must be asserted again.
                        self._modes_asserted = set()
                        self._failures = {}
                        self._client_id = client_id

                    for key, effect_data in effects_to_apply.items():
                        device_idx, zone_idx = key

                        failure = self._failures.get(key)
                        if failure and failure[0] >= MAX_CONSECUTIVE_FAILURES and now < failure[1]:
                            continue

                        try:
                            self._apply_effect(client, device_idx, zone_idx, effect_data)
                            if key in self._failures:
                                del self._failures[key]
                        except ConnectionError:
                            raise
                        except Exception as e:
                            count = failure[0] + 1 if failure else 1
                            self._failures[key] = [count, now + FAILURE_BACKOFF_SECONDS]
                            if count <= MAX_CONSECUTIVE_FAILURES:
                                logger.error(
                                    f"Error applying effect to device {device_idx}, zone {zone_idx}: "
                                    f"{type(e).__name__}: {e}"
                                )
                            if count == MAX_CONSECUTIVE_FAILURES:
                                logger.error(
                                    f"Device {device_idx}, zone {zone_idx} has failed "
                                    f"{count} times in a row — backing off to every "
                                    f"{FAILURE_BACKOFF_SECONDS:.0f}s instead of every frame"
                                )

                time.sleep(0.05)  # 20 FPS update rate

            except Exception as e:
                logger.error(
                    f"Effect manager lost its OpenRGB connection, will retry: "
                    f"{type(e).__name__}: {e}"
                )
                self._client_id = None
                try:
                    self.controller.ensure_connected(force=True)
                except Exception:
                    pass
                time.sleep(2.0)
    
    def _apply_effect(self, client: OpenRGBClient, device_idx: int, zone_idx: int, effect_data: dict):
        """
        Apply a single effect to a zone.

        Every write below uses fast=True and skips device.update(). Without
        it, Zone.set_color() defaults to reading the *entire device* back
        from the SDK server after every write (to refresh openrgb-python's
        local cache), and this loop ran at 20 FPS calling it again on top of
        that -- up to two full-device round-trips per zone per frame. This
        loop never reads that cache back (every frame recomputes the color
        fresh from elapsed time), so none of that was doing anything except
        stalling the loop and starving other zones/effects sharing the same
        connection -- which is what made effects "sporadic".

        Args:
            client: OpenRGB client
            device_idx: Device index
            zone_idx: Zone index
            effect_data: Effect data dict with 'type', 'params', 'start_time'
        """
        device = client.devices[device_idx]
        zone = device.zones[zone_idx]
        effect_type = effect_data['type']
        params = effect_data['params']
        elapsed = time.time() - effect_data['start_time']
        speed = params.get('speed', 1.0)

        color = None
        if effect_type == 'rainbow':
            color = self._rainbow_color(elapsed, speed)

        elif effect_type == 'breathing':
            base_color = params.get('color', {'r': 255, 'g': 0, 'b': 0})
            color = self._breathing_color(
                base_color['r'],
                base_color['g'],
                base_color['b'],
                elapsed,
                speed
            )

        elif effect_type == 'wave':
            # Wave effect - color shifts through spectrum
            color = self._wave_color(elapsed, speed, zone_idx)

        elif effect_type == 'cycle':
            # Cycle through preset colors
            colors = params.get('colors', [
                {'r': 255, 'g': 0, 'b': 0},
                {'r': 0, 'g': 255, 'b': 0},
                {'r': 0, 'g': 0, 'b': 255}
            ])
            color = self._cycle_color(colors, elapsed, speed)

        if color is None:
            return

        # Honor the zone's brightness/saturation, same as a static color does.
        brightness, saturation = self._adjustments.get((device_idx, zone_idx), (100, 100))
        if brightness != 100 or saturation != 100:
            r, g, b = apply_brightness_saturation(color.red, color.green, color.blue, brightness, saturation)
            color = RGBColor(r, g, b)

        zone.set_color(color, fast=True)
    
    def _rainbow_color(self, elapsed: float, speed: float) -> RGBColor:
        """Generate rainbow color based on time."""
        hue = (elapsed * speed * 60) % 360
        h = hue / 60
        c = 1
        x = c * (1 - abs(h % 2 - 1))
        
        if 0 <= h < 1:
            r, g, b = c, x, 0
        elif 1 <= h < 2:
            r, g, b = x, c, 0
        elif 2 <= h < 3:
            r, g, b = 0, c, x
        elif 3 <= h < 4:
            r, g, b = 0, x, c
        elif 4 <= h < 5:
            r, g, b = x, 0, c
        else:
            r, g, b = c, 0, x
        
        return RGBColor(int(r * 255), int(g * 255), int(b * 255))
    
    def _breathing_color(self, r: int, g: int, b: int, elapsed: float, speed: float) -> RGBColor:
        """Generate breathing effect color based on time."""
        brightness = (math.sin(elapsed * speed * 2) + 1) / 2
        return RGBColor(
            int(r * brightness),
            int(g * brightness),
            int(b * brightness)
        )
    
    def _wave_color(self, elapsed: float, speed: float, zone_idx: int) -> RGBColor:
        """Generate wave effect color based on time and zone position."""
        # Add phase shift based on zone index for wave effect
        hue = ((elapsed * speed * 60) + (zone_idx * 30)) % 360
        h = hue / 60
        c = 1
        x = c * (1 - abs(h % 2 - 1))
        
        if 0 <= h < 1:
            r, g, b = c, x, 0
        elif 1 <= h < 2:
            r, g, b = x, c, 0
        elif 2 <= h < 3:
            r, g, b = 0, c, x
        elif 3 <= h < 4:
            r, g, b = 0, x, c
        elif 4 <= h < 5:
            r, g, b = x, 0, c
        else:
            r, g, b = c, 0, x
        
        return RGBColor(int(r * 255), int(g * 255), int(b * 255))
    
    def _cycle_color(self, colors: list, elapsed: float, speed: float) -> RGBColor:
        """Cycle through a list of colors."""
        cycle_duration = 2.0 / speed  # 2 seconds per color at speed 1.0
        color_index = int((elapsed / cycle_duration) % len(colors))
        color = colors[color_index]
        return RGBColor(color['r'], color['g'], color['b'])
