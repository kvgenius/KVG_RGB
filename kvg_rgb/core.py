"""
Core RGB control functionality (can be used by CLI or GUI)
"""
from openrgb import OpenRGBClient
from openrgb.utils import RGBColor
from .config import get_config
from .database import ColorDatabase
import time
import math
import sys
import logging
import colorsys
import threading
import json

logger = logging.getLogger(__name__)

# Don't hammer OpenRGB with set_mode on every duplicate color POST. Keepalive
# passes force=True so idle ASUS boards still get a periodic re-assert.
_last_mode_assert = {}
_MODE_ASSERT_COOLDOWN = 3.0


def _is_openrgb_disconnect(exc):
    name = type(exc).__name__.lower()
    return "disconnect" in name or "connection" in name


def assert_direct_mode(device, save=False, force=False):
    """
    Put a device into a directly-addressable mode (Direct > Custom > Static).

    Keepalive passes force=True so it still re-sends the mode even when
    OpenRGB's cache already says Direct — ASUS Aura boards fall back to an
    onboard pattern while the cache lies. User color writes do not: repeating
    set_mode on every click (and on the keyboard from the effects thread)
    was killing the SDK socket, after which nothing would stick.
    """
    try:
        current_mode = device.modes[device.active_mode] if device.active_mode < len(device.modes) else None
        current_name = current_mode.name if current_mode else "unknown"

        for preferred_mode in ('direct', 'custom', 'static'):
            for mode in device.modes:
                if preferred_mode not in mode.name.lower():
                    continue

                already_selected = current_mode is not None and mode.name == current_mode.name
                if already_selected and not save and not force:
                    last = _last_mode_assert.get(device.name, 0.0)
                    if (time.monotonic() - last) < _MODE_ASSERT_COOLDOWN:
                        return

                logger.info(f"   modes on {device.name}: {[m.name for m in device.modes]}")
                logger.info(f"   OpenRGB's cached active mode: {current_name!r}")
                logger.warning(
                    f"   → Asserting {mode.name!r} mode"
                    f" (cached said {current_name!r}{', save=True' if save else ''}"
                    f"{', force' if force else ''})"
                )
                try:
                    device.set_mode(mode, save=save)
                except Exception as e:
                    if save and not _is_openrgb_disconnect(e):
                        logger.warning(
                            f"   ⚠️  save failed ({type(e).__name__}: {e}) — retrying without save"
                        )
                        device.set_mode(mode)
                    else:
                        logger.warning(f"   ⚠️  Could not set mode: {type(e).__name__}: {e}")
                        if _is_openrgb_disconnect(e):
                            raise
                        return

                _last_mode_assert[device.name] = time.monotonic()
                if not already_selected:
                    time.sleep(0.2)
                logger.warning(f"   ✓ Mode set to {mode.name}")
                return

        logger.warning(
            f"   ⚠️  {device.name} has no Direct/Custom/Static mode — "
            f"staying in {current_name!r}; colors may be ignored by the hardware"
        )
    except Exception as e:
        if _is_openrgb_disconnect(e):
            raise
        logger.warning(f"   ⚠️  Could not set mode: {type(e).__name__}: {e}")


def apply_brightness_saturation(r, g, b, brightness=100, saturation=100):
    """
    Apply brightness and saturation adjustments to RGB color.
    
    Args:
        r, g, b: RGB values (0-255)
        brightness: Brightness percentage (0-100)
        saturation: Saturation percentage (0-100)
        
    Returns:
        Tuple of adjusted (r, g, b) values
    """
    # Convert RGB to HSV
    r_norm, g_norm, b_norm = r / 255.0, g / 255.0, b / 255.0
    h, s, v = colorsys.rgb_to_hsv(r_norm, g_norm, b_norm)
    
    # Apply saturation (0-100% -> 0.0-1.0)
    s = s * (saturation / 100.0)
    
    # Apply brightness (0-100% -> 0.0-1.0)
    v = v * (brightness / 100.0)
    
    # Convert back to RGB
    r_adj, g_adj, b_adj = colorsys.hsv_to_rgb(h, s, v)
    
    return (
        int(r_adj * 255),
        int(g_adj * 255),
        int(b_adj * 255)
    )


class RGBController:
    """Core RGB controller class"""
    
    # How long a successful liveness probe is trusted before probing again.
    _VERIFY_TTL = 1.0
    # Keepalive re-sends the mode at most this often (see _reassert_colors_locked).
    _KEEPALIVE_MODE_INTERVAL = 60.0
    # Pause after a mode change before writing colors, so the controller keeps them.
    _MODE_SETTLE = 0.3

    def __init__(self, host='localhost', port=6742):
        """Initialize connection to OpenRGB"""
        self.host = host
        self.port = port
        # One lock for every OpenRGB SDK call. openrgb-python is not thread-safe,
        # and a second client (the old effects thread) racing this one is what
        # made a zone "flash random colors" while you were trying to paint it.
        self.hw_lock = threading.RLock()
        self._last_verified = 0.0
        self._last_keepalive_mode = {}
        self.client = OpenRGBClient(name="KVG_RGB", address=host, port=port)
        self.config = get_config()
        # Use database for persistent color storage
        self.db = ColorDatabase()

    def ensure_connected(self, force=False):
        """
        Make sure the SDK connection can actually reach OpenRGB, reconnecting
        if it can't. Returns True if a reconnect happened.

        Why this is needed: openrgb-python's `connected` is just
        `sock is not None`, and every color write (Zone.set_color ->
        send_header/send_data) is write-only — it never reads a response. So
        when OpenRGB restarts, the machine sleeps, or the SDK server is
        toggled off and on, the socket goes half-open: sock.send() still
        succeeds into the kernel buffer, nothing raises, and we log
        "Device updated" while the lights never change — until the process is
        restarted. A request/response round-trip is the only thing that
        actually detects that, so do one before touching hardware.
        """
        with self.hw_lock:
            if not force and (time.monotonic() - self._last_verified) < self._VERIFY_TTL:
                return False

            if self._probe():
                self._last_verified = time.monotonic()
                return False

            logger.warning("⚠️  OpenRGB connection is dead — reconnecting")
            self._reconnect()
            self._last_verified = time.monotonic()
            return True

    def _probe(self):
        """Round-trip the SDK server to see whether it's really still there."""
        try:
            self.client.comms.requestDeviceNum()
            return True
        except Exception:
            return False

    def _reconnect(self):
        """Drop the dead client and build a fresh one (re-fetches all devices)."""
        try:
            self.client.disconnect()
        except Exception:
            pass
        self.client = OpenRGBClient(name="KVG_RGB", address=self.host, port=self.port)
        logger.warning(f"✅ Reconnected to OpenRGB ({len(self.client.devices)} devices)")

    def disconnect(self):
        """Disconnect from OpenRGB"""
        self.client.disconnect()
    
    def __enter__(self):
        return self
    
    def __exit__(self, exc_type, exc_val, exc_tb):
        self.disconnect()
    
    def get_devices(self, include_excluded=False):
        """
        Get list of RGB devices
        
        Args:
            include_excluded: If True, return all devices. If False, filter out excluded ones.
        """
        self.ensure_connected()
        devices = self.client.devices
        if include_excluded:
            return devices
        return [d for d in devices if not self.config.is_device_excluded(d.name)]

    def get_all_devices(self):
        """Get all devices including excluded ones (for management UI)"""
        self.ensure_connected()
        return self.client.devices
    
    def set_color(self, r, g, b, device_index=None):
        """
        Set device(s) to a specific color
        
        Args:
            r, g, b: RGB values (0-255)
            device_index: Specific device index, or None for all devices
        """
        with self.hw_lock:
            self.ensure_connected()
            if device_index is not None:
                self._set_device_color_locked(device_index, r, g, b)
            else:
                for idx in range(len(self.client.devices)):
                    self._set_device_color_locked(idx, r, g, b)

    def _set_device_color_locked(self, device_index, r, g, b):
        """Paint every zone on one device. Caller holds hw_lock."""
        device = self.client.devices[device_index]
        if self.config.is_device_excluded(device.name):
            return
        logger.warning(f"\n🎨 Setting device color for {device.name}")
        logger.warning(f"   Color: RGB({r}, {g}, {b})")
        logger.warning(f"   Saving to DB for {len(device.zones)} zones:")
        for zone_idx in range(len(device.zones)):
            self.db.set_color(device_index, zone_idx, r, g, b)
            logger.warning(f"   ✓ Zone {zone_idx} → RGB({r}, {g}, {b})")
        self._set_direct_mode(device)
        device = self.client.devices[device_index]

        logger.warning(f"   Applying brightness/saturation to zones:")
        for zone_idx in range(len(device.zones)):
            brightness, saturation = self.db.get_brightness_saturation(device_index, zone_idx)
            adj_r, adj_g, adj_b = apply_brightness_saturation(r, g, b, brightness, saturation)
            logger.warning(f"   Zone {zone_idx}: RGB({r}, {g}, {b}) → RGB({adj_r}, {adj_g}, {adj_b}) [B:{brightness}% S:{saturation}%]")
            device.zones[zone_idx].set_color(RGBColor(adj_r, adj_g, adj_b), fast=True)

        device.update()
        logger.warning(f"   ✅ Device updated\n")
    
    def set_zone_color(self, device_index, zone_index, r, g, b):
        """
        Set color for a specific zone while preserving other zones' colors
        
        Args:
            device_index: Device index
            zone_index: Zone index within the device
            r, g, b: RGB values (0-255)
        """
        with self.hw_lock:
            self._set_zone_color_locked(device_index, zone_index, r, g, b)

    def _set_zone_color_locked(self, device_index, zone_index, r, g, b):
        """Paint one zone, restoring sibling static colors. Caller holds hw_lock."""
        self.ensure_connected()
        device = self.client.devices[device_index]

        if self.config.is_device_excluded(device.name):
            return

        self._set_direct_mode(device)
        device = self.client.devices[device_index]

        if zone_index >= len(device.zones):
            raise ValueError(f"Zone {zone_index} does not exist on {device.name}")

        self.db.set_color(device_index, zone_index, r, g, b)
        logger.warning(f"\n🎨 Setting zone color for {device.name}")
        logger.warning(f"   Zone {zone_index} → RGB({r}, {g}, {b})")

        device_colors = self.db.get_device_colors(device_index)
        zone_colors = {}
        for z_idx, db_r, db_g, db_b in device_colors:
            brightness, saturation = self.db.get_brightness_saturation(device_index, z_idx)
            adj_r, adj_g, adj_b = apply_brightness_saturation(db_r, db_g, db_b, brightness, saturation)
            zone_colors[z_idx] = RGBColor(adj_r, adj_g, adj_b)
            logger.warning(f"   DB: Zone {z_idx} → RGB({db_r}, {db_g}, {db_b}) → Adjusted RGB({adj_r}, {adj_g}, {adj_b}) [B:{brightness}% S:{saturation}%]")

        # Sibling zones with a running software effect or per-LED/gradient
        # control are owned by another writer. Painting a flat color over
        # them (then having that writer immediately paint back) is what made
        # the zone you just changed look like it was flashing random colors.
        logger.warning(f"\n   Applying colors to {len(device.zones)} zones:")
        for z_idx in range(len(device.zones)):
            if z_idx != zone_index:
                effect = self.db.get_effect(device_index, z_idx)
                if effect and effect[0] != 'static':
                    logger.warning(f"   ↷ Zone {z_idx} skipped (effect {effect[0]!r} is running)")
                    continue
                if self.db.is_led_control_enabled(device_index, z_idx):
                    logger.warning(f"   ↷ Zone {z_idx} skipped (per-LED control)")
                    continue
            if z_idx in zone_colors:
                zone_color = zone_colors[z_idx]
                device.zones[z_idx].set_color(zone_color, fast=True)
                logger.warning(f"   ✓ Zone {z_idx} set to RGB({zone_color.red}, {zone_color.green}, {zone_color.blue})")
            else:
                logger.warning(f"   ⚠ Zone {z_idx} - No color in database (skipped)")

        device.update()
        logger.warning(f"   ✅ Device updated\n")
    
    def _set_direct_mode(self, device, save=False, force=False):
        """Put a device into a directly-addressable mode. See assert_direct_mode()."""
        assert_direct_mode(device, save=save, force=force)

    def reassert_colors(self):
        """
        Re-apply stored static colors to hardware that's sitting idle.

        Used by the keepalive: ASUS Aura controllers revert to their onboard
        effect if the SDK stops talking to them, and because the writes are
        one-way nothing reports that it happened. Periodically re-asserting
        mode + color is what keeps an idle board under our control instead
        of drifting back to its default cycle.

        A whole *device* is skipped — not just the individual zone — if any
        of its zones are under active control: a running software effect,
        or LED-level/gradient control. Two reasons:

        1. Mode is a device-wide OpenRGB setting. `_set_direct_mode()`
           resets the device's LED buffer, so reasserting it while the
           effects thread is mid-write to another zone on the same device
           blanks/stutters that zone too — this is what made effects
           "sporadic" and caused other zones to flash dark.
        2. This method only reads the flat `colors` table. A zone with
           LED-level control enabled (gradients, per-LED colors) keeps its
           real data in `led_colors` instead — reasserting `colors` for it
           would stomp the gradient back to a flat color, which is the
           "zones reset to the main pick-color thing" symptom.

        Net effect: a device with anything actively happening on it is left
        alone entirely; only devices that are fully idle get kept alive.
        """
        with self.hw_lock:
            return self._reassert_colors_locked()

    def _reassert_colors_locked(self):
        self.ensure_connected()
        applied = 0
        for device_idx, device in enumerate(self.client.devices):
            if self.config.is_device_excluded(device.name):
                continue

            actively_managed = False
            zone_colors = {}
            for zone_idx in range(len(device.zones)):
                effect = self.db.get_effect(device_idx, zone_idx)
                if effect and effect[0] != 'static':
                    actively_managed = True
                    break
                if self.db.is_led_control_enabled(device_idx, zone_idx):
                    actively_managed = True
                    break
                color = self.db.get_color(device_idx, zone_idx)
                if color:
                    brightness, saturation = self.db.get_brightness_saturation(device_idx, zone_idx)
                    zone_colors[zone_idx] = apply_brightness_saturation(*color, brightness, saturation)

            if actively_managed or not zone_colors:
                continue

            # Re-sending the mode makes ASUS Aura blank its ARGB headers for a
            # moment, and color writes that land during that reset are dropped
            # — every 5s that showed up as fans flashing with whole sections
            # dark. Rewriting the colors alone keeps the board under control,
            # so only re-send the mode occasionally, and give it time to settle.
            last = self._last_keepalive_mode.get(device.name, 0.0)
            if (time.monotonic() - last) >= self._KEEPALIVE_MODE_INTERVAL:
                self._set_direct_mode(device, force=True)
                self._last_keepalive_mode[device.name] = time.monotonic()
                time.sleep(self._MODE_SETTLE)

            for zone_idx, (r, g, b) in zone_colors.items():
                device.zones[zone_idx].set_color(RGBColor(r, g, b), fast=True)
                applied += 1

        return applied
    
    def rainbow_effect(self, duration=60, speed=1.0, device_index=None):
        """
        Create a rainbow effect
        
        Args:
            duration: How long to run (seconds)
            speed: Speed multiplier
            device_index: Specific device or None for all
        """
        if device_index is not None:
            device = self.client.devices[device_index]
            # Check if device is excluded
            if self.config.is_device_excluded(device.name):
                return  # Skip excluded device
            devices = [device]
        else:
            # Get only non-excluded devices
            devices = self.get_devices(include_excluded=False)
        
        # Set all devices to Direct mode
        for device in devices:
            self._set_direct_mode(device)
        
        start_time = time.time()
        
        while time.time() - start_time < duration:
            elapsed = time.time() - start_time
            hue = (elapsed * speed * 60) % 360
            
            # HSV to RGB conversion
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
            
            color = RGBColor(int(r * 255), int(g * 255), int(b * 255))
            
            for device in devices:
                device.set_color(color)
                device.update()
            
            time.sleep(0.05)
    
    def breathing_effect(self, r, g, b, duration=60, speed=1.0, device_index=None):
        """
        Create a breathing effect (fade in/out)
        
        Args:
            r, g, b: Base RGB color (0-255)
            duration: How long to run (seconds)
            speed: Speed multiplier
            device_index: Specific device or None for all
        """
        if device_index is not None:
            device = self.client.devices[device_index]
            # Check if device is excluded
            if self.config.is_device_excluded(device.name):
                return  # Skip excluded device
            devices = [device]
        else:
            # Get only non-excluded devices
            devices = self.get_devices(include_excluded=False)
        
        # Set all devices to Direct mode
        for device in devices:
            self._set_direct_mode(device)
        
        start_time = time.time()
        
        while time.time() - start_time < duration:
            elapsed = time.time() - start_time
            brightness = (math.sin(elapsed * speed * 2) + 1) / 2
            
            color = RGBColor(
                int(r * brightness),
                int(g * brightness),
                int(b * brightness)
            )
            
            for device in devices:
                device.set_color(color)
                device.update()
            
            time.sleep(0.05)
