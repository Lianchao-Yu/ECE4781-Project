"""
BME three-channel (EMG / PPG / EDA) BLE live monitor.

Usage:
    python bme_plot.py [--auto-connect]

Flash the firmware to an ESP32-S3 first, power the board, then click Connect
(or start with --auto-connect). Dependencies are listed in requirements.txt.
"""

from __future__ import annotations

import asyncio
import collections
import csv
import gc
import math
import os
import queue
import struct
import sys
import threading
import time
from dataclasses import dataclass, field

import numpy as np
from PyQt6.QtCore import QLineF, QPointF, QRectF, QStandardPaths, Qt, QTimer
from PyQt6.QtGui import QColor, QFont, QPainter, QPen, QPolygonF
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from bleak import BleakClient, BleakScanner

# ---------------------------------------------------------------- protocol

SERVICE_UUID = "5f9b1c00-3e4a-4d21-9a77-0b1c2d3e4f50"
TX_UUID = "5f9b1c01-3e4a-4d21-9a77-0b1c2d3e4f50"
RX_UUID = "5f9b1c02-3e4a-4d21-9a77-0b1c2d3e4f50"
EVENT_UUID = "5f9b1c03-3e4a-4d21-9a77-0b1c2d3e4f50"
EVENT_BUTTON = 1
DEVICE_NAME = "BME-S3"

MAGIC = b"\xA5\x5A"
# Wire format, little endian, fixed at 31 bytes:
#   magic(2) version(1) flags(1) seq(2) n_emg(1) emg[10](20) ppg(2) eda(2)
FRAME = struct.Struct("<BBBBHB10h2h")
assert FRAME.size == 31

EMG_FS = 1000.0
PPG_FS = 100.0
EDA_FS = 100.0

# How much history the host keeps for the scrollbar (seconds).
HISTORY_S = 60.0

WINDOW_CHOICES = [1, 2, 5, 10, 30]
# Detail is the decimation applied to the 1 kHz EMG stream. Slower channels
# are scaled accordingly so 1/16 does not turn 100 Hz data into 6 Hz.
DETAIL_CHOICES = [("Full", 1), ("1/2", 2), ("1/4", 4), ("1/8", 8), ("1/16", 16), ("1/32", 32)]
# Requested magnification. Per-pane spans are clamped to fit their own signal,
# so a high value never pushes a trace out of the view.
ZOOM_CHOICES = [("1x", 1.0), ("2x", 2.0), ("5x", 5.0), ("10x", 10.0), ("20x", 20.0)]

# Nominal Y span at 1x, in millivolts. 1x covers the ADC full scale, so nothing
# is clipped by default; zoom in for detail.
BASE_SPAN_MV = 3200.0

# ADC: 12 bit over ~3.1 V with 12 dB attenuation; the firmware reports
# (raw - 2048) * 8, so one count is 3.1 / 4095 / 8 V.
MV_PER_COUNT = 3.1 / 4095.0 / 8.0 * 1000.0

# EDA no longer uses the internal ADC: it comes from the TLA2022
# skin-conductance board over I2C (0.5 V constant-voltage front-end).
# The firmware reports absolute conductance with one count = 0.01 uS, so
# the EDA pane is scaled straight to uS instead of mV.
EDA_US_PER_COUNT = 0.01
# 1x zoom covers the board's 0-100 uS window; zoom in for detail.
BASE_SPAN_US = 100.0
# Conductance is a small signal: a fixed 100 uS span makes a 2-5 uS trace
# look dead flat. The first fit picks a tighter span instead, with a floor so
# an open-electrode (0 uS) trace still has a stable, readable axis.
EDA_MIN_SPAN_US = 5.0

# Display conversion per channel: raw frame counts -> plotted unit.
CHANNEL_SCALE = {"emg": MV_PER_COUNT, "ppg": MV_PER_COUNT, "eda": EDA_US_PER_COUNT}
# Nominal Y span at 1x per channel.
BASE_SPANS = {"emg": BASE_SPAN_MV, "ppg": BASE_SPAN_MV, "eda": BASE_SPAN_US}


def impedance_text(value_us: float) -> str | None:
    """Skin impedance equivalent of a conductance reading, for the hover box.

    Z = 1 / G: 10 uS <-> 100 kOhm. An open lead pair reports as no current.
    """
    if value_us <= 0.05:
        return "Z = open"
    return f"Z = {1000.0 / value_us:.0f} kΩ"


# Heart rate is estimated from this much newest PPG history; shorter windows
# do not contain enough beats to be stable (HR shows "--" until then).
HR_WINDOW_S = 12.0
HR_MIN_S = 12.0


def _moving_average(values: np.ndarray, window: int) -> np.ndarray:
    """Edge-padded boxcar average, used to detrend the PPG before peaks."""
    window = max(1, int(window))
    pad = window // 2
    padded = np.pad(values, (pad, window - 1 - pad), mode="edge")
    return np.convolve(padded, np.ones(window, np.float32) / window, mode="valid")


def _hr_from_peaks(values: np.ndarray, fs: float,
                   baseline_s: float) -> float | None:
    """One peak-detection pass; baseline_s sets the detrend cutoff."""
    if values.size < int(fs * HR_MIN_S):
        return None
    y = values - _moving_average(values, int(fs * baseline_s))
    y = y - y.mean()
    std = float(y.std())
    if std <= 1e-9:
        return None
    y /= std
    # The pulse has a steep systolic upstroke, so the valid polarity has a
    # positive skew. Empatica BVP and some PPG front ends are inverted.
    if float(np.mean(y ** 3)) < 0.0:
        y = -y

    lo, hi = np.percentile(y, [1.0, 99.0])
    level = 0.15 * float(hi - lo)
    if level <= 0.0:
        return None

    candidates = np.flatnonzero((y[1:-1] > y[:-2]) & (y[1:-1] >= y[2:])) + 1
    half = max(1, int(0.2 * fs))
    peaks: list[int] = []
    for i in candidates:
        if y[i] < level:
            continue
        # Prominence above the local trough rejects baseline wobble.
        trough = y[max(0, i - half): min(y.size, i + half + 1)].min()
        if y[i] - trough < 0.5 * level:
            continue
        peaks.append(i)

    min_gap = 0.33 * fs  # up to ~180 bpm
    kept: list[int] = []
    for i in peaks:
        if kept and i - kept[-1] < min_gap:
            if y[i] > y[kept[-1]]:
                kept[-1] = i
        else:
            kept.append(i)
    if len(kept) < 4:
        return None
    rr = np.diff(np.asarray(kept, np.float64)) / fs
    rr = rr[(rr >= 0.33) & (rr <= 1.6)]
    if rr.size < 3:
        return None
    return 60.0 / float(np.median(rr))


def estimate_heart_rate(values: np.ndarray, fs: float) -> float | None:
    """Median heart rate (bpm) from the newest PPG window.

    Several baseline cutoffs are tried because the best one depends on the
    pulse rate and on slow drift; the median keeps the estimate stable.
    """
    estimates = []
    for baseline_s in (0.75, 1.5, 2.0):
        hr = _hr_from_peaks(values, fs, baseline_s)
        if hr is not None:
            estimates.append(hr)
    if not estimates:
        return None
    return float(np.median(estimates))

CMD_START = b"\x01"
CMD_STOP = b"\x00"

BG_COLOR = QColor("#ffffff")
GRID_COLOR = QColor(0, 0, 0, 26)
AXIS_COLOR = QColor("#66666f")
TITLE_COLOR = QColor("#1e1e24")
BORDER_COLOR = QColor(0, 0, 0, 45)
HOVER_BOX_COLOR = QColor(255, 255, 255, 220)
HOVER_LINE_COLOR = QColor(0, 0, 0, 80)
MARKER_BOX_COLOR = QColor(255, 255, 255, 225)
MARKER_TEXT_COLOR = QColor("#a35f00")

# Width of the signal traces, in pixels.
TRACE_WIDTH = 2.0

# ---------------------------------------------------------------- ring buffer


class Ring:
    """Fixed-size circular buffer of float32 samples."""

    def __init__(self, size: int):
        self.buf = np.zeros(size, np.float32)
        self.size = size
        self.head = 0  # next write position
        self.count = 0
        self.total = 0  # samples ever pushed, never wraps

    def clear(self) -> None:
        self.head = 0
        self.count = 0
        self.total = 0
        self.buf[:] = 0

    def push(self, value: float) -> None:
        self.buf[self.head] = value
        self.head = (self.head + 1) % self.size
        if self.count < self.size:
            self.count += 1
        self.total += 1

    def push_many(self, values: np.ndarray) -> None:
        n = len(values)
        if n == 0:
            return
        if n >= self.size:
            self.buf[:] = values[-self.size :]
            self.head = 0
            self.count = self.size
            return
        end = self.head + n
        if end <= self.size:
            self.buf[self.head : end] = values
        else:
            first = self.size - self.head
            self.buf[self.head :] = values[:first]
            self.buf[: end - self.size] = values[first:]
        self.head = end % self.size
        self.count = min(self.count + n, self.size)
        self.total += n

    def tail(self, n: int, offset: int = 0) -> np.ndarray:
        """Return the newest `n` samples ending `offset` samples before the head.

        `offset` is measured in samples from the newest one, which is how the
        history slider walks backwards. The result may be shorter than `n` when
        the ring has not filled up yet or the request reaches past the oldest
        buffered sample.
        """
        available = self.count - offset
        if available <= 0:
            return np.empty(0, np.float32)
        n = min(n, available)
        end = (self.head - offset) % self.size
        start = (end - n) % self.size
        if start < end:
            # Contiguous slice, no copy.
            return self.buf[start:end]
        # Wrapped around the end of the buffer: stitch the two halves in order.
        return np.concatenate((self.buf[start:], self.buf[:end]))


@dataclass
class Buffers:
    """Written by the BLE thread, read by the Qt thread; guarded by lock."""

    lock: threading.Lock = field(default_factory=threading.Lock)
    emg: Ring = field(default_factory=lambda: Ring(int(EMG_FS * HISTORY_S)))
    ppg: Ring = field(default_factory=lambda: Ring(int(PPG_FS * HISTORY_S)))
    eda: Ring = field(default_factory=lambda: Ring(int(EDA_FS * HISTORY_S)))
    emg_rate: float = 0.0
    frames: int = 0
    lost: int = 0
    last_seq: int | None = None
    bench: bool = False
    saturated: bool = False
    eda_absent: bool = False
    # Set while an imported file is playing: the BLE decoder then drops any
    # late notification instead of mixing live data into the offline rings.
    offline: bool = False

    def clear(self) -> None:
        with self.lock:
            self.emg.clear()
            self.ppg.clear()
            self.eda.clear()
            self.frames = 0
            self.lost = 0
            self.last_seq = None
            self.emg_rate = 0.0
            self.eda_absent = False

    def oldest_seconds(self) -> float:
        with self.lock:
            return self.emg.count / EMG_FS


class Decoder:
    """Frame parser that tolerates split notifications and garbage bytes."""

    def __init__(self, bufs: Buffers):
        self.bufs = bufs
        self.buf = bytearray()
        self.rate_t0 = time.monotonic()
        self.rate_samples = 0

    def feed(self, data: bytes) -> None:
        """Consume one BLE notification; may contain a frame split, or garbage."""
        self.buf += data
        while True:
            # Resynchronise on the magic word rather than trusting the stream.
            idx = self.buf.find(MAGIC)
            if idx < 0:
                # Keep the last byte: it may be the first half of a magic word.
                del self.buf[: max(0, len(self.buf) - 1)]
                return
            if idx > 0:
                del self.buf[:idx]
            if len(self.buf) < FRAME.size:
                return
            raw = bytes(self.buf[: FRAME.size])
            (m0, m1, ver, flags, seq, n_emg, *rest) = FRAME.unpack(raw)
            emg = np.array(rest[:10], np.float32)
            ppg = float(rest[10])
            eda = float(rest[11])

            with self.bufs.lock:
                if self.bufs.offline:
                    # Imported playback owns the rings; drop late BLE frames
                    # that arrive while the link is still shutting down.
                    del self.buf[: FRAME.size]
                    continue
                if self.bufs.last_seq is not None:
                    gap = (seq - self.bufs.last_seq) & 0xFFFF
                    # A huge gap means the device rebooted and seq restarted,
                    # which is not packet loss.
                    if 1 < gap < 6000:
                        self.bufs.lost += gap - 1
                self.bufs.last_seq = seq
                self.bufs.frames += 1
                self.bufs.bench = bool(flags & 0x01)
                self.bufs.saturated = bool(flags & 0x02)
                self.bufs.eda_absent = bool(flags & 0x04)
                self.bufs.emg.push_many(emg)
                self.bufs.ppg.push(ppg)
                self.bufs.eda.push(eda)

            # Rate is averaged over at least one second; individual
            # notification spacing is far too bursty to use directly.
            self.rate_samples += n_emg
            now = time.monotonic()
            dt = now - self.rate_t0
            if dt >= 1.0:
                with self.bufs.lock:
                    self.bufs.emg_rate = self.rate_samples / dt
                self.rate_t0 = now
                self.rate_samples = 0

            del self.buf[: FRAME.size]

    def reset_sequence(self) -> None:
        """Drop the sequence baseline so a new session is not counted as loss."""
        with self.bufs.lock:
            self.bufs.last_seq = None

# ---------------------------------------------------------------- BLE thread


class BLERunner:
    """Runs an asyncio loop in a worker thread; the UI only submits requests.

    Disconnects trigger an automatic rescan, so unplugging the board or moving
    it to a standalone power supply needs no manual reconnect.
    """

    RECONNECT_DELAY = 1.5

    def __init__(self, decoder: Decoder, log, on_event=None) -> None:
        self.decoder = decoder
        self.log = log
        self.on_event = on_event
        self.loop = asyncio.new_event_loop()
        self.client: BleakClient | None = None
        self._want_stop = True
        self._waiting_logged = False
        self.thread = threading.Thread(target=self._run, daemon=True, name="ble-loop")
        self.thread.start()

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro) -> None:
        asyncio.run_coroutine_threadsafe(coro, self.loop)

    def connect(self) -> None:
        self._want_stop = False
        self.submit(self._connect_loop())

    def disconnect(self) -> None:
        self._want_stop = True
        self.submit(self._disconnect())

    def shutdown(self) -> None:
        self._want_stop = True
        try:
            self.loop.call_soon_threadsafe(self.loop.stop)
        except RuntimeError:
            pass

    async def _connect_loop(self) -> None:
        """Keep scanning until connected, so a power cycle reconnects by itself."""
        while not self._want_stop:
            if await self._try_connect():
                return
            if self._want_stop:
                return
            await asyncio.sleep(self.RECONNECT_DELAY)

    async def _try_connect(self) -> bool:
        """One scan + connect attempt. Returns True when notifications started."""
        try:
            def is_target(dev, adv):
                # The name lives in the scan response, which Windows normally
                # merges; the service UUID is a fallback for adapters that do not.
                name = adv.local_name or dev.name or ""
                if name.startswith(DEVICE_NAME):
                    return True
                return any(u.lower() == SERVICE_UUID for u in (adv.service_uuids or []))

            device = await BleakScanner.find_device_by_filter(is_target, timeout=8.0)
            if device is None:
                if not self._waiting_logged:
                    self.log(f"Waiting for {DEVICE_NAME} to advertise ... (auto reconnect)")
                    self._waiting_logged = True
                return False

            self.log(f"Device found, connecting to {device.name or device.address} ...")
            client = BleakClient(device, disconnected_callback=self._on_disconnect)
            await client.connect()
            if self._want_stop:
                # Disconnect/import happened while the scan was finishing;
                # do not let live data mix into an offline playback session.
                try:
                    await client.disconnect()
                except Exception:
                    pass
                return False
            self.client = client
            # New session: seq restarts at 0, do not count that as packet loss.
            self.decoder.reset_sequence()

            await client.start_notify(TX_UUID, self._on_notify)
            if self.on_event is not None:
                try:
                    await client.start_notify(EVENT_UUID, self._on_event)
                except Exception as exc:
                    # Older firmware has no event channel: markers are optional.
                    self.log(f"No event channel: {exc}")
            try:
                await client.write_gatt_char(RX_UUID, CMD_START, response=False)
            except Exception as exc:  # the start command is optional
                self.log(f"Failed to send start command: {exc}")

            self._waiting_logged = False
            self.log(f"Connected, MTU={getattr(client, 'mtu_size', None)}")
            return True
        except Exception as exc:
            self.client = None
            self.log(f"Connect failed: {exc}, retrying in {self.RECONNECT_DELAY:.1f} s")
            return False

    async def _disconnect(self) -> None:
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                pass
            self.client = None
        self.log("Disconnected")

    def send_command(self, payload: bytes) -> None:
        """Write a command to the RX characteristic."""
        async def _send() -> None:
            if self.client is None:
                return
            try:
                await self.client.write_gatt_char(RX_UUID, payload, response=False)
            except Exception as exc:
                self.log(f"Command failed: {exc}")

        self.submit(_send())

    def _on_disconnect(self, _client) -> None:
        self.client = None
        if self._want_stop:
            return
        self.log("Link lost, waiting for the device to come back ...")
        self.loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._connect_loop()))

    def _on_notify(self, _char, data: bytearray) -> None:
        self.decoder.feed(bytes(data))

    def _on_event(self, _char, data: bytearray) -> None:
        """Button/event notification: 6 bytes, see BME_EVENT_PACKET_LEN."""
        if len(data) < 6 or self.on_event is None:
            return
        version, kind = data[0], data[1]
        uptime_ms = int.from_bytes(data[2:6], "little")
        if version == 1 and kind == EVENT_BUTTON:
            self.on_event(uptime_ms)


# ---------------------------------------------------------------- plotting


class WavePane(QWidget):
    """A fixed-gain waveform pane painted directly with QPainter.

    The X axis is an absolute time axis: the window shows [t0, t1] seconds
    since the first sample, so the tick labels advance as data streams in.
    """

    LEFT, RIGHT, TOP, BOTTOM = 62, 12, 24, 38

    def __init__(self, title: str, color: str, base_span: float,
                 unit: str = "mV", y_label: str = "Amplitude (mV)",
                 decimals: int = 0, hover_extra=None):
        super().__init__()
        self.setMinimumHeight(140)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Ignored)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._title = title
        self._color = QColor(color)
        self._base_span = base_span
        self._unit = unit
        self._y_label = y_label
        self._decimals = decimals
        # Optional callable(value) -> str appended to the hover readout
        # (the EDA pane shows the impedance equivalent of its conductance).
        self._hover_extra = hover_extra
        self._window_s = 5.0
        self._t0 = 0.0
        self._t1 = 5.0
        self._start_s = 0.0
        self._center = 0.0
        self._span = base_span
        self._values = np.empty(0, np.float32)
        self._fs = 1000.0
        self._font = QFont("Segoe UI", 8)
        self._hover_x: float | None = None
        self._markers: list[tuple[float, str]] = []
        self.setMouseTracking(True)

    # ---- configuration

    def set_window(self, window_s: float) -> None:
        if abs(window_s - self._window_s) > 1e-9:
            self._window_s = window_s
            self.update()

    def set_time_window(self, t0: float, t1: float) -> None:
        if abs(t0 - self._t0) > 1e-6 or abs(t1 - self._t1) > 1e-6:
            self._t0 = t0
            self._t1 = t1
            # Only the plot and the time labels depend on the window. A full
            # update here would repaint the Y labels and title every frame and
            # triples the paint cost.
            plot = self._plot_rect()
            bottom = QRectF(plot.left(), plot.bottom(), plot.width(), self.BOTTOM)
            self.update(plot.toAlignedRect().united(bottom.toAlignedRect()))

    def set_level(self, center_mv: float, span_mv: float) -> None:
        if abs(center_mv - self._center) > 0.01 or abs(span_mv - self._span) > 1e-6:
            self._center = center_mv
            self._span = span_mv
            self.update()

    def set_trace(self, values_mv: np.ndarray, fs_eff: float, start_s: float) -> None:
        self._values = values_mv
        self._fs = fs_eff
        self._start_s = start_s
        # The X grid and its labels move with time, so the plot plus the time
        # strip are refreshed; the Y labels only change when the level does.
        plot = self._plot_rect()
        bottom = QRectF(plot.left(), plot.bottom(), plot.width(), self.BOTTOM)
        self.update(plot.toAlignedRect().united(bottom.toAlignedRect()))

    def set_title(self, title: str) -> None:
        if title != self._title:
            self._title = title
            self.update()

    def set_markers(self, markers: list[tuple[float, str]]) -> None:
        """Event markers (absolute seconds). Repaints if the list changed, so a
        marker still shows up while the view is paused."""
        if markers != self._markers:
            self._markers = markers
            self.update()

    def _plot_rect(self) -> QRectF:
        return QRectF(
            self.LEFT,
            self.TOP,
            max(1, self.width() - self.LEFT - self.RIGHT),
            max(1, self.height() - self.TOP - self.BOTTOM),
        )

    # ---- mouse readout

    def mouseMoveEvent(self, event) -> None:
        x = event.position().x()
        plot = self._plot_rect()
        if plot.left() <= x <= plot.right():
            self._hover_x = x
        else:
            self._hover_x = None
        self.update(plot.toAlignedRect())
        super().mouseMoveEvent(event)

    def leaveEvent(self, event) -> None:
        self._hover_x = None
        self.update(self._plot_rect().toAlignedRect())
        super().leaveEvent(event)

    def _draw_cursor(self, p: QPainter, plot: QRectF, lo: float) -> None:
        """Vertical cursor with the exact time and value under the mouse."""
        if self._hover_x is None:
            return

        hit = self._marker_near(self._hover_x, plot)
        if hit is not None:
            t, label = hit
            span = max(1e-9, self._t1 - self._t0)
            x = plot.left() + (t - self._t0) / span * plot.width()
            p.setPen(QPen(QColor(255, 179, 71, 255), 2))
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))

            text = f"{label} · t = {t:.2f} s"
            metrics = p.fontMetrics()
            width = metrics.horizontalAdvance(text) + 12
            x0 = min(max(x - width / 2, plot.left() + 4), plot.right() - width - 4)
            box = QRectF(x0, plot.top() + 6, width, 18)
            p.fillRect(box, MARKER_BOX_COLOR)
            p.setPen(MARKER_TEXT_COLOR)
            p.drawText(box, int(Qt.AlignmentFlag.AlignCenter), text)
            return

        frac = (self._hover_x - plot.left()) / plot.width()
        t = self._t0 + frac * (self._t1 - self._t0)

        if self._values.size < 2:
            return

        # Nearest sample of the drawn trace.
        idx = int(round((t - self._start_s) * self._fs))
        idx = max(0, min(idx, self._values.size - 1))
        value = float(self._values[idx])

        p.setPen(QPen(HOVER_LINE_COLOR, 1, Qt.PenStyle.DashLine))
        p.drawLine(QPointF(self._hover_x, plot.top()),
                   QPointF(self._hover_x, plot.bottom()))

        p.setFont(self._font)
        text = f"t = {t:.2f} s   {value:.{self._decimals}f} {self._unit}"
        if self._hover_extra is not None:
            extra = self._hover_extra(value)
            if extra:
                text += f"   {extra}"
        metrics = p.fontMetrics()
        width = metrics.horizontalAdvance(text) + 12
        box = QRectF(plot.left() + 6, plot.top() + 6, width, 18)
        p.fillRect(box, HOVER_BOX_COLOR)
        p.setPen(AXIS_COLOR)
        p.drawText(box, int(Qt.AlignmentFlag.AlignCenter), text)

    def _marker_near(self, x: float, plot: QRectF) -> tuple[float, str] | None:
        """Return the marker whose line is within a few pixels of `x`."""
        span = max(1e-9, self._t1 - self._t0)
        best = None
        for t, label in self._markers:
            if t < self._t0 or t > self._t1:
                continue
            mx = plot.left() + (t - self._t0) / span * plot.width()
            dist = abs(mx - x)
            if dist <= 6.0 and (best is None or dist < best[0]):
                best = (dist, t, label)
        return (best[1], best[2]) if best is not None else None

    def _draw_markers(self, p: QPainter, plot: QRectF) -> None:
        """Amber dashed lines behind the trace; the curve always stays on top."""
        if not self._markers:
            return
        span = max(1e-9, self._t1 - self._t0)
        for t, _label in self._markers:
            if t < self._t0 or t > self._t1:
                continue
            x = plot.left() + (t - self._t0) / span * plot.width()

            p.setPen(QPen(QColor(255, 179, 71, 190), 1, Qt.PenStyle.DashLine))
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))

            # Small flag at the top so the marker is obvious but does not cover
            # the waveform.
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(QColor(255, 179, 71, 220))
            p.drawPolygon(QPolygonF([
                QPointF(x - 4, plot.top()),
                QPointF(x + 4, plot.top()),
                QPointF(x, plot.top() + 6),
            ]))
            p.setBrush(Qt.BrushStyle.NoBrush)

    # ---- painting

    def _ticks(self, lo: float, hi: float, target: int) -> list[float]:
        span = hi - lo
        if span <= 0:
            return []
        raw = span / target
        mag = 10 ** math.floor(math.log10(raw))
        step = 10.0 * mag
        for m in (1.0, 2.0, 2.5, 5.0, 10.0):
            if raw <= m * mag:
                step = m * mag
                break
        start = math.ceil(lo / step) * step
        out = []
        value = start
        while value <= hi + 1e-9:
            out.append(value)
            value += step
        return out

    def _x_step(self) -> float:
        for candidate in (0.5, 1.0, 2.0, 5.0, 10.0, 15.0, 30.0):
            if self._window_s / candidate <= 8:
                return candidate
        return 30.0

    def _draw_x_labels(self, p: QPainter, plot: QRectF) -> None:
        """Time labels move with the stream, so they are redrawn per frame."""
        p.setFont(self._font)
        p.setPen(AXIS_COLOR)
        step = self._x_step()
        value = math.ceil(self._t0 / step) * step
        while value <= self._t1 + 1e-9:
            x = plot.left() + (value - self._t0) / (self._t1 - self._t0) * plot.width()
            text = f"{value:.1f}" if step < 1 else f"{value:.0f}"
            p.drawText(QRectF(x - 30, plot.bottom() + 2, 60, 14),
                       int(Qt.AlignmentFlag.AlignCenter), text)
            value += step
        p.drawText(QRectF(0, self.height() - 18, self.width(), 16),
                   int(Qt.AlignmentFlag.AlignCenter), "Time (s)")

    def _draw_chrome(self, p: QPainter, plot: QRectF, lo: float, hi: float) -> None:
        """Y labels, titles and border; only redrawn when those areas are dirty."""
        p.setFont(self._font)
        p.setPen(AXIS_COLOR)
        for value in self._ticks(lo, hi, 5):
            y = plot.bottom() - (value - lo) / (hi - lo) * plot.height()
            text = f"{value:.0f}" if abs(value) >= 10 or value == 0 else f"{value:.1f}"
            p.drawText(QRectF(0, y - 8, self.LEFT - 8, 16),
                       int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), text)

        p.setPen(TITLE_COLOR)
        p.setFont(QFont("Segoe UI", 9))
        p.drawText(QRectF(plot.left(), 2, plot.width(), self.TOP - 4),
                   int(Qt.AlignmentFlag.AlignCenter), self._title)

        p.setPen(AXIS_COLOR)
        p.setFont(self._font)
        p.save()
        p.translate(14, plot.center().y())
        p.rotate(-90)
        p.drawText(QRectF(-plot.height() / 2, -12, plot.height(), 16),
                   int(Qt.AlignmentFlag.AlignCenter), self._y_label)
        p.restore()

    def paintEvent(self, event) -> None:
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        p.fillRect(event.rect(), BG_COLOR)

        # Only the dirty rectangle is repainted; `dirty` decides which labels
        # have to be redrawn as well (see below).
        dirty = QRectF(event.rect())
        plot = self._plot_rect()
        lo = self._center - self._span / 2.0
        hi = self._center + self._span / 2.0

        # Grid lines live inside the plot area; they move with the time axis so
        # they are cheap enough to redraw every frame.
        p.save()
        p.setClipRect(plot.intersected(dirty))
        p.setPen(QPen(GRID_COLOR, 1))
        for value in self._ticks(lo, hi, 5):
            y = plot.bottom() - (value - lo) / (hi - lo) * plot.height()
            p.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
        step = self._x_step()
        value = math.ceil(self._t0 / step) * step
        while value <= self._t1 + 1e-9:
            x = plot.left() + (value - self._t0) / (self._t1 - self._t0) * plot.width()
            p.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            value += step
        p.restore()

        p.setPen(QPen(BORDER_COLOR, 1))
        p.drawRect(plot)

        # Time labels move with the stream, so their strip is refreshed every
        # frame; the Y labels, axis titles and panel title only when their own
        # areas are dirty (they would otherwise force a full relayout).
        bottom_strip = QRectF(0, plot.bottom(), self.width(), self.BOTTOM)
        if dirty.intersects(bottom_strip):
            self._draw_x_labels(p, plot)
        left_strip = QRectF(0, 0, self.LEFT, self.height())
        top_strip = QRectF(0, 0, self.width(), self.TOP)
        if dirty.intersects(left_strip) or dirty.intersects(top_strip):
            self._draw_chrome(p, plot, lo, hi)

        values = self._values
        if values.size >= 2:
            p.save()
            p.setClipRect(plot.intersected(dirty))
            if values.size >= plot.width():
                self._draw_envelope(p, plot, lo)
            else:
                self._draw_polyline(p, plot, lo)
            p.restore()

        # Markers go on top of the grid but under the hover readout.
        self._draw_markers(p, plot)

        self._draw_cursor(p, plot, lo)
        p.end()

    def _draw_polyline(self, p: QPainter, plot: QRectF, lo: float) -> None:
        """Fewer points than pixels: a plain polyline is the clearest."""
        n = self._values.size
        scale_y = plot.height() / self._span
        scale_x = plot.width() / max(1e-9, self._t1 - self._t0)
        ts = self._start_s + np.arange(n) / self._fs
        xs = plot.left() + (ts - self._t0) * scale_x
        ys = plot.bottom() - (self._values - lo) * scale_y
        points = [QPointF(x, y) for x, y in zip(xs.tolist(), ys.tolist())]
        p.setPen(QPen(self._color, TRACE_WIDTH))
        p.drawPolyline(QPolygonF(points))

    def _draw_envelope(self, p: QPainter, plot: QRectF, lo: float) -> None:
        """One vertical segment per pixel column with that column's min/max.

        This keeps every spike visible (no sample is skipped) while drawing
        only ~1 line per pixel instead of thousands of QPointF objects, which
        is what made high-detail modes slow.
        """
        values = self._values
        n = values.size
        width = max(2, int(plot.width()))
        scale_x = plot.width() / max(1e-9, self._t1 - self._t0)
        scale_y = plot.height() / self._span

        ts = self._start_s + np.arange(n, dtype=np.float64) / self._fs
        ix = np.floor((ts - self._t0) * scale_x).astype(np.int32)
        iy = np.rint(plot.bottom() - (values - lo) * scale_y).astype(np.int32)

        keep = (ix >= 0) & (ix < width)
        if not keep.any():
            return
        ix = ix[keep]
        iy = iy[keep]

        # ix is non-decreasing because the samples are in time order, so the
        # bin boundaries are just the positions where the column index changes;
        # reduceat then gives min/max per column in one vectorised pass.
        starts = np.concatenate(([0], np.flatnonzero(np.diff(ix)) + 1))
        cols = ix[starts]
        ymin = np.minimum.reduceat(iy, starts)
        ymax = np.maximum.reduceat(iy, starts)

        # Bridge neighbouring columns so steep edges do not show gaps.
        if cols.size > 1:
            prev_min = ymin[:-1].copy()
            prev_max = ymax[:-1].copy()
            ymin[1:] = np.minimum(ymin[1:], prev_max)
            ymax[1:] = np.maximum(ymax[1:], prev_min)

        # One vertical segment per column: ~1000 QLineF instead of one QPointF
        # per sample (tens of thousands), which is the whole point of this path.
        left = plot.left()
        lines = [
            QLineF(left + cols[i] + 0.5, ymin[i], left + cols[i] + 0.5, ymax[i] + 1)
            for i in range(cols.size)
        ]
        p.setPen(QPen(self._color, TRACE_WIDTH))
        p.drawLines(lines)

# ---------------------------------------------------------------- main window


class MainWindow(QMainWindow):
    FRAME_MS = 25.0

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("BME 3-Channel Live Monitor (EMG / PPG / EDA)")
        geo = QApplication.primaryScreen().availableGeometry()
        self.resize(min(1200, geo.width() - 60), min(900, geo.height() - 80))

        # Live plotting allocates many short-lived arrays. Freezing the startup
        # objects and raising the thresholds keeps the collector from causing
        # the occasional ~100 ms hitch.
        gc.freeze()
        gc.set_threshold(20000, 50, 50)

        self.bufs = Buffers()
        self.decoder = Decoder(self.bufs)
        self.ble = BLERunner(self.decoder, self._log, on_event=self._on_button_event)
        # Event markers: absolute time in seconds + label, shared by the panes.
        self._markers: list[tuple[float, str]] = []
        self._marker_q: "queue.Queue[float]" = queue.Queue()
        # PPG heart rate: smoothed median of the last few estimates.
        self._hr_bpm: float | None = None
        self._hr_hist: collections.deque[float] = collections.deque(maxlen=5)
        self._hr_t = 0.0

        self.window_s = 5.0
        self.detail = 16
        self.zoom = 1.0
        self._centers = {"emg": None, "ppg": None, "eda": None}
        # Effective span per pane: the selected zoom is an upper bound, each
        # channel is clamped so its own waveform always fits.
        self._spans = {key: BASE_SPANS[key] for key in ("emg", "ppg", "eda")}
        # 1x span for each pane. Live data uses the hardware full scale;
        # importing a file replaces this with the file's own range.
        self._pane_base_spans = {key: BASE_SPANS[key]
                                 for key in ("emg", "ppg", "eda")}
        # 1x span hint for EDA; tightened to the observed conductance range on
        # the first fit (see _apply_levels/_autofit).
        self._eda_base_span = BASE_SPAN_US
        self._applied = {key: (None, None) for key in ("emg", "ppg", "eda")}
        self._status_t = 0.0
        self._paused = False
        self._paused_end_s = 0.0
        self._fitting = False
        self._device_stopped = False
        self._last_latest_s = 0.0
        # Playback clock: the head advances at the measured sample rate and
        # stays a little behind the newest sample, so bursty BLE delivery does
        # not turn into stop-and-jump motion on screen.
        self._play_last_t: float | None = None
        self._play_last_index = 0.0
        self._play_pos = 0.0
        self._rate_est = EMG_FS
        self._rate_hist = collections.deque()
        self.PLAY_MARGIN_S = 0.15

        # Offline CSV playback: the file is fed into the same ring buffers at
        # real time, so plotting, pausing, scrubbing and export all keep
        # working exactly as they do for a live BLE stream.
        self._file_emg: np.ndarray | None = None
        self._file_ppg: np.ndarray | None = None
        self._file_eda: np.ndarray | None = None
        self._file_times: np.ndarray | None = None
        self._file_pos = 0
        self._file_elapsed = 0.0
        self._file_clock = 0.0
        self._file_duration = 0.0
        self._file_done = False
        self._file_paused = False
        self._file_name = ""

        central = QWidget()
        layout = QVBoxLayout(central)

        # ---- row 1: session buttons
        bar = QHBoxLayout()
        self.btn_connect = QPushButton("Connect")
        self.btn_disconnect = QPushButton("Disconnect")
        self.btn_stop = QPushButton("Stop sampling")
        self.btn_stop.setCheckable(True)
        self.btn_clear = QPushButton("Clear")
        self.btn_import = QPushButton("Import CSV")
        self.btn_import.setToolTip(
            "Play a recorded CSV (time_s, emg_mv, ppg_mv, eda_us) in real time")
        self.btn_export = QPushButton("Export CSV")
        self.btn_export.setToolTip(
            "Save the buffered history (up to 60 s) as a CSV table")
        for b in (self.btn_connect, self.btn_disconnect, self.btn_stop,
                  self.btn_clear, self.btn_import, self.btn_export):
            bar.addWidget(b)
        self.status = QLabel("Not connected")
        # A fixed width keeps the toolbar from re-laying out whenever the
        # numbers change; per-frame relayout is surprisingly expensive.
        self.status.setMinimumWidth(430)
        bar.addStretch(1)
        bar.addWidget(self.status)
        layout.addLayout(bar)

        # ---- row 2: view controls
        controls = QHBoxLayout()

        controls.addWidget(QLabel("Window"))
        self.cmb_window = QComboBox()
        for w in WINDOW_CHOICES:
            self.cmb_window.addItem(f"{w} s", w)
        self.cmb_window.setCurrentIndex(WINDOW_CHOICES.index(5))
        controls.addWidget(self.cmb_window)

        controls.addSpacing(12)
        controls.addWidget(QLabel("Detail"))
        self.cmb_detail = QComboBox()
        for label, factor in DETAIL_CHOICES:
            self.cmb_detail.addItem(label, factor)
        self.cmb_detail.setCurrentIndex(4)  # 1/16
        controls.addWidget(self.cmb_detail)

        controls.addSpacing(12)
        controls.addWidget(QLabel("Zoom"))
        self.cmb_zoom = QComboBox()
        for label, factor in ZOOM_CHOICES:
            self.cmb_zoom.addItem(label, factor)
        self.cmb_zoom.setCurrentIndex(0)  # 1x
        controls.addWidget(self.cmb_zoom)

        controls.addSpacing(12)
        self.btn_center = QPushButton("Center")
        controls.addWidget(self.btn_center)

        controls.addStretch(1)
        self.delay_label = QLabel("Delay: 0.0 s")
        # Playback progress changes every frame; a fixed width stops the whole
        # control row from re-laying out on each update.
        self.delay_label.setMinimumWidth(260)
        controls.addWidget(self.delay_label)
        layout.addLayout(controls)

        # ---- plots
        self.panes = {
            "emg": WavePane("EMG 1 kHz", "#4fc3f7", BASE_SPAN_MV),
            "ppg": WavePane("PPG 100 Hz · HR --", "#ef5350", BASE_SPAN_MV),
            # EDA comes from the I2C skin-conductance board: conductance in
            # uS, hover shows the impedance equivalent (Z = 1 / G).
            "eda": WavePane("EDA 100 Hz (smoothed) · skin conductance",
                            "#9ccc65", BASE_SPAN_US,
                            unit="µS", y_label="Conductance (µS)",
                            decimals=1, hover_extra=impedance_text),
        }
        for pane in self.panes.values():
            layout.addWidget(pane, 1)

        # ---- row 3: history scrubber
        scrub = QHBoxLayout()
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(0, 1000)
        self.slider.setValue(1000)
        self.slider.setToolTip("Right end is live; drag left to review the last 60 s")
        self.btn_latest = QPushButton("Latest")
        scrub.addWidget(self.slider, 1)
        scrub.addWidget(self.btn_latest)
        layout.addLayout(scrub)

        self.setCentralWidget(central)

        # ---- signals
        self.btn_connect.clicked.connect(self._connect_live)
        self.btn_disconnect.clicked.connect(self.ble.disconnect)
        self.btn_clear.clicked.connect(self._clear)
        self.btn_import.clicked.connect(self._import_csv)
        self.btn_export.clicked.connect(self._export_csv)
        self.btn_latest.clicked.connect(lambda: self.slider.setValue(1000))
        self.slider.valueChanged.connect(self._on_slider)
        self.btn_center.clicked.connect(self._center_now)
        self.btn_stop.toggled.connect(self._toggle_sampling)
        self.cmb_window.currentIndexChanged.connect(self._on_window_changed)
        self.cmb_detail.currentIndexChanged.connect(self._on_detail_changed)
        self.cmb_zoom.currentIndexChanged.connect(self._on_zoom_changed)

        for pane in self.panes.values():
            pane.set_window(self.window_s)

        self.timer = QTimer(self)
        # Single-shot scheduling: the next frame is booked only after the
        # current one finishes, so a slow frame can never pile up repaints and
        # freeze the UI.
        self.timer.setSingleShot(True)
        self.timer.timeout.connect(self._refresh)
        self.timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.timer.start(int(self.FRAME_MS))

        self._log("Ready, click Connect to start")

    # ---- control callbacks

    def _on_window_changed(self) -> None:
        self.window_s = float(self.cmb_window.currentData())
        for pane in self.panes.values():
            pane.set_window(self.window_s)
        self._autofit()

    def _on_detail_changed(self) -> None:
        self.detail = int(self.cmb_detail.currentData())
        self._autofit()

    def _on_zoom_changed(self) -> None:
        self.zoom = float(self.cmb_zoom.currentData())
        self._autofit()

    def _toggle_sampling(self, stopped: bool) -> None:
        """Stop/resume the device stream without closing anything.

        The link, the window and the buffered history stay alive; only new
        samples stop arriving. Pressing the button again resumes the stream.
        In CSV playback mode the same button pauses the file feed.
        """
        if self._file_emg is not None:
            if stopped:
                self._file_elapsed = self._file_elapsed_now()
                self._file_paused = True
                # Hold the view exactly at the newest played sample.
                self._play_pos = float(self.bufs.emg.total)
                self._play_last_t = None
                self._log("Playback paused, press Resume to continue")
            else:
                self._file_clock = time.monotonic()
                self._file_paused = False
                self._log("Playback resumed")
            self.btn_stop.setText(
                "Resume playback" if stopped else "Pause playback")
            return

        self._device_stopped = stopped
        self.ble.send_command(CMD_STOP if stopped else CMD_START)
        self.btn_stop.setText("Resume sampling" if stopped else "Stop sampling")

        if stopped:
            # Freeze the playback head where it is so the trace stops on the
            # next frame instead of drifting to the end of the buffer.
            latest = self.bufs.emg.total
            self._play_pos = max(0.0, latest - self.PLAY_MARGIN_S * EMG_FS)
            self._play_last_t = None  # re-anchor from here when resuming
            self._log("Sampling stopped, press Resume to continue")
        else:
            self._log("Sampling resumed")

    def _on_slider(self, value: int) -> None:
        """Right end = live; any other position freezes the view there."""
        latest = self.bufs.emg.total / EMG_FS
        if value >= 999:
            self._paused = False
            self._paused_end_s = latest
            return
        # Only the buffered history can be reviewed; older data no longer exists.
        history = self.bufs.emg.count / EMG_FS
        max_delay = max(0.0, history - self.window_s)
        delay = max_delay * (1.0 - value / 1000.0)
        self._paused = True
        self._paused_end_s = max(0.0, latest - delay)

    @staticmethod
    def _range_phys(values: np.ndarray, key: str) -> tuple[float, float]:
        """Robust min/max in the channel's display unit: ignores the extreme
        0.5 % on both ends."""
        phys = values * CHANNEL_SCALE[key]
        return float(np.percentile(phys, 0.5)), float(np.percentile(phys, 99.5))

    @staticmethod
    def _extent_phys(values: np.ndarray, key: str) -> tuple[float, float]:
        """Full min/max in the channel's display unit, used when fitting so
        nothing is clipped."""
        phys = values * CHANNEL_SCALE[key]
        return float(phys.min()), float(phys.max())

    def _center_now(self) -> None:
        end_s = self._paused_end_s if self._paused else self.bufs.emg.total / EMG_FS
        views = {}
        for key in self.panes:
            values, _ = self._channel_view(key, end_s)
            views[key] = values
            if values.size:
                lo, hi = self._range_phys(values, key)
                self._centers[key] = (lo + hi) / 2
        self._apply_levels(views, force=True)

    def _autofit(self) -> None:
        """Fit each pane to its own signal after a Detail/Zoom change.

        The zoom combo is an upper bound: a channel that would be clipped at
        that level keeps the finest span that still shows all of its data, so
        5x/10x/20x stay usable even though the three channels differ a lot in
        amplitude. Spans are only recomputed here, never continuously, so the
        trace does not breathe while it scrolls.
        """
        if self._fitting:
            return
        self._fitting = True
        try:
            end_s = self._paused_end_s if self._paused else self.bufs.emg.total / EMG_FS
            views = {}
            for key in self.panes:
                values, _ = self._channel_view(key, end_s)
                views[key] = values
                if not values.size:
                    continue
                lo, hi = self._extent_phys(values, key)
                self._centers[key] = (lo + hi) / 2
                needed = max(hi - lo, 1.0) * 1.10
                # 1x covers each pane's base span: the hardware full scale for
                # live data, or the imported file's own range.
                base = self._eda_base_span if key == "eda" else self._pane_base_spans[key]
                if key == "eda":
                    base = min(BASE_SPAN_US, max(EDA_MIN_SPAN_US, needed))
                    self._eda_base_span = base
                self._spans[key] = max(base / self.zoom, needed)
            self._apply_levels(views, force=True)
        finally:
            self._fitting = False

    def _log(self, msg: str) -> None:
        self.status.setText(msg)
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)

    def _on_button_event(self, uptime_ms: int) -> None:
        """Called from the BLE thread when the device reports a button press.

        The device uptime is useful for logging, but the marker has to land on
        the sample timeline, so anchor it to the current sample counter. BLE
        latency shifts it by a few milliseconds at most.
        """
        index = self.bufs.emg.total
        self._marker_q.put(index / EMG_FS)
        print(f"[{time.strftime('%H:%M:%S')}] button press (device {uptime_ms} ms)", flush=True)

    def _drain_markers(self, latest_s: float) -> None:
        """Move queued presses into the marker list and drop expired ones."""
        while True:
            try:
                t = self._marker_q.get_nowait()
            except queue.Empty:
                break
            self._markers.append((t, "Button pressed"))

        oldest = latest_s - HISTORY_S - 2.0
        if self._markers and self._markers[0][0] < oldest:
            self._markers = [m for m in self._markers if m[0] >= oldest]
        if len(self._markers) > 200:
            self._markers = self._markers[-200:]

    def _update_heart_rate(self) -> None:
        """Refresh the PPG pane's heart-rate estimate twice a second."""
        now = time.monotonic()
        if now - self._hr_t < 0.5:
            return
        self._hr_t = now
        with self.bufs.lock:
            count = self.bufs.ppg.count
            n = min(count, int(PPG_FS * HR_WINDOW_S))
            values = (self.bufs.ppg.tail(n).copy() if n
                      else np.empty(0, np.float32))
        hr = estimate_heart_rate(values, PPG_FS)
        if hr is None:
            if count < int(PPG_FS * HR_MIN_S):
                self._hr_hist.clear()
                self._hr_bpm = None
            return
        self._hr_hist.append(hr)
        self._hr_bpm = float(np.median(self._hr_hist))

    def _playhead_s(self, latest_s: float) -> float:
        """Smoothly advancing playback position, in seconds.

        Windows delivers BLE notifications in bursts (measured p95 gap ~58 ms,
        max ~118 ms) even though the average is 100 frames/s. Drawing the
        newest sample directly therefore produced stop-and-jump motion. The
        playhead walks forward at the measured sample rate, roughly 0.3-0.5 s
        behind the newest sample, so the bursts are absorbed by that buffer.
        """
        latest_index = latest_s * EMG_FS
        now = time.monotonic()
        margin = self.PLAY_MARGIN_S * EMG_FS

        if self._play_last_t is None:
            # First frame: start exactly one margin behind.
            self._play_last_t = now
            self._play_pos = max(0.0, latest_index - margin)
            self._rate_hist.append((now, latest_index))
            return self._play_pos / EMG_FS

        dt = now - self._play_last_t
        self._play_last_t = now
        self._rate_hist.append((now, latest_index))

        # Long-window rate estimate: bursty delivery makes per-frame deltas
        # useless, a couple of seconds averages them out.
        while len(self._rate_hist) > 2 and now - self._rate_hist[0][0] > 4.0:
            self._rate_hist.popleft()
        oldest_t, oldest_index = self._rate_hist[0]
        span = now - oldest_t
        if span > 1.5:
            rate = (latest_index - oldest_index) / span
            if 200.0 < rate < 5000.0:
                self._rate_est = rate

        self._play_pos += dt * self._rate_est

        # Slow pull towards newest - margin. Without it a 1 % rate error would
        # accumulate into a multi-second lag and periodic jumps. The gain is
        # small enough to stay invisible (±1 sample per burst).
        error = (latest_index - margin) - self._play_pos
        self._play_pos += error * 0.004

        # Hard bounds: never overtake the buffer, never fall more than 2 s back.
        self._play_pos = min(self._play_pos, latest_index - 0.05 * EMG_FS)
        if latest_index - self._play_pos > 2.0 * EMG_FS:
            self._play_pos = latest_index - margin
        self._play_pos = max(0.0, self._play_pos)
        return self._play_pos / EMG_FS

    def _clear(self, offline: bool = False) -> None:
        with self.bufs.lock:
            self.bufs.offline = offline
        self.bufs.clear()
        self._centers = {"emg": None, "ppg": None, "eda": None}
        self._spans = {key: BASE_SPANS[key] for key in self.panes}
        self._pane_base_spans = {key: BASE_SPANS[key] for key in self.panes}
        self._applied = {key: (None, None) for key in self.panes}
        self._markers.clear()
        while not self._marker_q.empty():
            try:
                self._marker_q.get_nowait()
            except queue.Empty:
                break
        self._hr_bpm = None
        self._hr_hist.clear()
        self._hr_t = 0.0
        self.panes["ppg"].set_title("PPG 100 Hz · HR --")
        self._paused = False
        self._play_last_t = None
        self._play_pos = 0.0
        self._rate_est = EMG_FS
        self._rate_hist.clear()
        self._last_latest_s = 0.0
        self.slider.setValue(1000)
        self._reset_file_playback()

    # ---- CSV import / playback

    def _connect_live(self) -> None:
        """Start the BLE stream, dropping any offline playback first."""
        if self._file_emg is not None:
            self._clear()
        self.ble.connect()

    def _reset_file_playback(self) -> None:
        """Leave CSV playback mode and restore the live-sampling button text."""
        had_file = self._file_emg is not None
        self._file_emg = None
        self._file_ppg = None
        self._file_eda = None
        self._file_times = None
        self._file_pos = 0
        self._file_elapsed = 0.0
        self._file_clock = 0.0
        self._file_duration = 0.0
        self._file_done = False
        self._file_paused = False
        self._file_name = ""
        if had_file:
            self.btn_stop.blockSignals(True)
            self.btn_stop.setChecked(False)
            self.btn_stop.blockSignals(False)
            self.btn_stop.setText("Stop sampling")

    def _file_elapsed_now(self) -> float:
        """Seconds of file content that should have been played by now."""
        if self._file_paused:
            return self._file_elapsed
        return self._file_elapsed + (time.monotonic() - self._file_clock)

    def _import_csv(self) -> None:
        """Load a recorded CSV and play it back in real time."""
        # Prefer the bundled sample folder, then Documents, so the simulation
        # file is one click away in a normal checkout.
        repo_signal = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(
                os.path.abspath(__file__)))), "signal")
        documents = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation)
        start_dir = repo_signal if os.path.isdir(repo_signal) else (
            documents or os.getcwd())
        # Preselect the real sample when it is present; any other CSV is still
        # one click away in the same dialog.
        sample = os.path.join(start_dir, "real_bme_20s.csv")
        start_path = sample if os.path.isfile(sample) else start_dir
        path, _ = QFileDialog.getOpenFileName(
            self, "Import signal CSV", start_path,
            "CSV files (*.csv);;All files (*)")
        if path:
            self._load_playback(path)

    def _load_playback(self, path: str) -> None:
        """Parse `path` and start playing it; called by Import CSV."""
        try:
            times, emg, ppg, eda, markers = self._read_signal_csv(path)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(
                self, "Import failed",
                f"Could not read {os.path.basename(path)}:\n{exc}")
            return

        # A live BLE stream would mix into the same rings, so go offline first.
        self.ble.disconnect()
        self._clear(offline=True)
        self._file_emg = emg
        self._file_ppg = ppg
        self._file_eda = eda
        self._file_times = times
        self._file_pos = 0
        self._file_elapsed = 0.0
        self._file_clock = time.monotonic()
        self._file_duration = float(times[-1]) + 1.0 / EMG_FS
        self._file_done = False
        self._file_paused = False
        self._file_name = os.path.basename(path)
        self._markers = list(markers)
        self._device_stopped = False
        self.btn_stop.blockSignals(True)
        self.btn_stop.setChecked(False)
        self.btn_stop.blockSignals(False)
        self.btn_stop.setText("Pause playback")
        # The file is only millivolts/µS wide: fit the panes to it so 1x shows
        # the whole recording instead of a flat line on the ADC full scale.
        self.cmb_zoom.blockSignals(True)
        self.cmb_zoom.setCurrentIndex(0)
        self.cmb_zoom.blockSignals(False)
        self.zoom = 1.0
        self._fit_playback_levels(emg, ppg, eda)
        self._log(f"Playing {self._file_name} "
                  f"({self._file_duration:.1f} s, {emg.size} EMG samples)")

    def _fit_playback_levels(self, emg: np.ndarray, ppg: np.ndarray,
                             eda: np.ndarray) -> None:
        """Fit every pane to the whole file before playback starts."""
        for key, raw in (("emg", emg), ("ppg", ppg), ("eda", eda)):
            phys = raw * CHANNEL_SCALE[key]
            lo, hi = float(phys.min()), float(phys.max())
            center = (lo + hi) / 2.0
            span = max(hi - lo, 1.0) * 1.10
            self._centers[key] = center
            self._spans[key] = span
            self._pane_base_spans[key] = span
            self._applied[key] = (center, span)
            self.panes[key].set_level(center, span)
            if key == "eda":
                self._eda_base_span = span

    @staticmethod
    def _read_signal_csv(
            path: str) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray,
                                list[tuple[float, str]]]:
        """Parse the viewer CSV format: time_s, emg_mv, ppg_mv, eda_us[, marker].

        Rows are 1 ms EMG samples and PPG/EDA are held for ten rows, matching
        Export CSV. Raw-count files from the web viewer (emg, ppg, eda columns)
        are accepted too. Returns counts (the unit the buffers store),
        normalized so the first row starts at t = 0.
        """
        physical = ("emg_mv", "ppg_mv", "eda_us")
        raw_counts = ("emg", "ppg", "eda")
        times: list[float] = []
        emg: list[float] = []
        ppg: list[float] = []
        eda: list[float] = []
        markers: list[tuple[float, str]] = []

        with open(path, newline="", encoding="utf-8-sig") as fh:
            reader = csv.DictReader(fh)
            if reader.fieldnames is None:
                raise ValueError("empty file")
            reader.fieldnames = [name.strip().lower() for name in reader.fieldnames]
            fields = set(reader.fieldnames)
            if "time_s" not in fields:
                raise ValueError("missing column: time_s")
            if set(physical) <= fields:
                value_names = physical
            elif set(raw_counts) <= fields:
                value_names = raw_counts
            else:
                raise ValueError(
                    "need emg_mv/ppg_mv/eda_us (physical units) "
                    "or emg/ppg/eda (raw counts)")
            columns = ("time_s", *value_names)
            for line_no, row in enumerate(reader, start=2):
                raw = [(row.get(name) or "").strip() for name in columns]
                if not any(raw):
                    continue
                try:
                    t, e, p, d = (float(v) for v in raw)
                except ValueError:
                    raise ValueError(f"non-numeric value on line {line_no}") from None
                times.append(t)
                emg.append(e)
                ppg.append(p)
                eda.append(d)
                label = (row.get("marker") or "").strip()
                if label:
                    markers.append((t, label))

        if len(times) < 20:
            raise ValueError("need at least 20 rows (two 100 Hz frames)")

        t = np.asarray(times, np.float64)
        diff = np.diff(t)
        if np.any(diff < 0.0):
            raise ValueError("time_s must not go backwards")
        step = float(np.median(diff)) if diff.size else 0.0
        # The desktop export has exact 1 ms rows, so timestamps drive playback.
        # The web viewer stamps each BLE notification instead: the ten EMG
        # samples of a burst share one timestamp, so those files are paced on
        # the 1 kHz row grid instead.
        timestamped = bool(np.all(diff > 0.0) and 0.0005 <= step <= 0.0015)

        frames = len(times) // 10
        keep = frames * 10
        t0 = float(t[0])
        if timestamped:
            rel_t = t[:keep] - t0
        else:
            rel_t = np.arange(keep, dtype=np.float64) / EMG_FS
        if value_names == raw_counts:
            emg_raw = np.asarray(emg[:keep], np.float32)
            ppg_raw = np.asarray(ppg[:keep:10], np.float32)
            eda_raw = np.asarray(eda[:keep:10], np.float32)
        else:
            emg_raw = (np.asarray(emg[:keep], np.float32)
                       / np.float32(CHANNEL_SCALE["emg"]))
            ppg_raw = (np.asarray(ppg[:keep:10], np.float32)
                       / np.float32(CHANNEL_SCALE["ppg"]))
            eda_raw = (np.asarray(eda[:keep:10], np.float32)
                       / np.float32(CHANNEL_SCALE["eda"]))
        last_t = float(rel_t[-1])
        if timestamped:
            markers = [(mt - t0, label) for mt, label in markers
                       if 0.0 <= mt - t0 <= last_t + 1e-9]
        else:
            markers = [
                (min(max(int(np.searchsorted(t, mt, side="left")), 0),
                     keep - 1) / EMG_FS, label)
                for mt, label in markers
                if t0 <= mt <= t[keep - 1]
            ]
        return rel_t, emg_raw, ppg_raw, eda_raw, markers

    def _pump_file_playback(self) -> None:
        """Feed the imported file into the ring buffers at real time."""
        if (self._file_emg is None or self._file_times is None
                or self._file_done or self._file_paused):
            return
        elapsed = self._file_elapsed_now()
        rows = int(np.searchsorted(self._file_times, elapsed, side="right"))
        rows = min(rows, self._file_emg.size)
        rows -= rows % 10
        if rows > self._file_pos:
            frame0 = self._file_pos // 10
            frame1 = rows // 10
            with self.bufs.lock:
                self.bufs.emg.push_many(self._file_emg[self._file_pos:rows])
                self.bufs.ppg.push_many(self._file_ppg[frame0:frame1])
                self.bufs.eda.push_many(self._file_eda[frame0:frame1])
                self.bufs.frames += frame1 - frame0
                self.bufs.emg_rate = EMG_FS
                self.bufs.bench = False
                self.bufs.saturated = False
                self.bufs.eda_absent = False
            self._file_pos = rows
        if self._file_pos >= self._file_emg.size:
            self._file_done = True
            self._file_elapsed = self._file_duration
            self._log(f"Playback finished: {self._file_name}")

    # ---- CSV export

    def _export_csv(self) -> None:
        """Save the buffered history (up to 60 s) as a CSV table."""
        name = time.strftime("bme_%Y%m%d_%H%M%S.csv")
        documents = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DocumentsLocation)
        start_path = os.path.join(documents, name) if documents else name
        path, _ = QFileDialog.getSaveFileName(
            self, "Export buffered data", start_path, "CSV files (*.csv)")
        if not path:
            return
        if not path.lower().endswith(".csv"):
            path += ".csv"

        emg, ppg, eda, first_sample = self._snapshot_history()
        if emg.size == 0:
            QMessageBox.information(self, "Export CSV",
                                    "No data has been received yet.")
            return
        try:
            rows = self._write_csv(path, emg, ppg, eda, first_sample)
        except OSError as exc:
            QMessageBox.warning(self, "Export failed",
                                f"Could not write the file:\n{exc}")
            return
        self._log(f"Exported {rows} samples ({rows / EMG_FS:.1f} s) to {path}")

    def _snapshot_history(self) -> tuple[np.ndarray, np.ndarray, np.ndarray, int]:
        """Copy the newest common history of all three channels.

        EMG runs at 1 kHz while PPG/EDA run at 100 Hz, so the slice is cut to
        a whole number of 10-sample frames and the three arrays start at the
        same instant. The copy happens under the buffer lock; the file itself
        is written afterwards without blocking the BLE thread.
        """
        with self.bufs.lock:
            frames = min(self.bufs.ppg.count, self.bufs.eda.count,
                         self.bufs.emg.count // 10)
            if frames > 0:
                emg = self.bufs.emg.tail(frames * 10).copy()
                ppg = self.bufs.ppg.tail(frames).copy()
                eda = self.bufs.eda.tail(frames).copy()
            else:
                emg = np.empty(0, np.float32)
                ppg = np.empty(0, np.float32)
                eda = np.empty(0, np.float32)
            first_sample = self.bufs.emg.total - emg.size
        return emg, ppg, eda, first_sample

    def _write_csv(self, path: str, emg: np.ndarray, ppg: np.ndarray,
                   eda: np.ndarray, first_sample: int) -> int:
        """Write one row per EMG sample, as in the web viewer's CSV.

        PPG/EDA are sampled once per 10 EMG samples; their value is held for
        that whole frame. Event markers land on the nearest row.
        """
        n = emg.size
        emg_mv = emg * CHANNEL_SCALE["emg"]
        ppg_mv = ppg * CHANNEL_SCALE["ppg"]
        eda_us = eda * CHANNEL_SCALE["eda"]

        marker_rows: dict[int, str] = {}
        for t, label in self._markers:
            row = int(round(t * EMG_FS)) - first_sample
            if 0 <= row < n:
                old = marker_rows.get(row)
                marker_rows[row] = f"{old};{label}" if old else label

        with open(path, "w", newline="", encoding="utf-8") as fh:
            writer = csv.writer(fh)
            writer.writerow(["time_s", "emg_mv", "ppg_mv", "eda_us", "marker"])
            for i in range(n):
                writer.writerow([
                    f"{(first_sample + i) / EMG_FS:.3f}",
                    f"{emg_mv[i]:.3f}",
                    f"{ppg_mv[i // 10]:.3f}",
                    f"{eda_us[i // 10]:.3f}",
                    marker_rows.get(i, ""),
                ])
        return n

    # ---- data access

    def _channel_view(self, key: str, end_s: float,
                      margin_s: float = 0.25) -> tuple[np.ndarray, float]:
        """Samples ending at absolute time end_s, plus the time of the first one.

        A little extra history is included on the left so the polyline always
        extends past the clip edge; otherwise the leftmost vertex sits exactly
        on the boundary and pops out of view one sample at a time.
        """
        fs = {"emg": EMG_FS, "ppg": PPG_FS, "eda": EDA_FS}[key]
        ring = getattr(self.bufs, key)
        # Clamp to what has actually been received: during the first seconds,
        # or when paused near the oldest sample, the request is longer than the
        # buffer and tail() returns a shorter array.
        end_index = min(int(round(end_s * fs)), ring.total)
        start_index = max(0, end_index - int((self.window_s + margin_s) * fs))
        n = end_index - start_index
        with self.bufs.lock:
            values = ring.tail(n, ring.total - end_index)
        # Report the real time of the first returned sample so the renderer's
        # x mapping stays correct even when the window was clamped.
        return values, (end_index - values.size) / fs

    def _prepare_trace(self, values: np.ndarray, start_s: float, fs: float,
                       key: str) -> tuple[np.ndarray, float, float]:
        """Turn one raw window into the samples that will be drawn.

        Pipeline: optional EDA smoothing -> per-channel decimation factor ->
        align the first sample to the absolute bin grid -> average each bin.
        Returns (values, effective_sample_rate, time_of_first_sample).
        """
        if values.size < 2:
            return values, fs, start_s

        if key == "eda":
            # Causal 0.25 s average: the newest sample keeps the same value as
            # the previous one, so the right edge no longer jumps.
            k = 25
            padded = np.pad(values, (k - 1, 0), mode="edge")
            values = np.convolve(padded, np.ones(k, np.float32) / k, mode="valid")

        # Detail is defined for the 1 kHz EMG stream; scale it for slower
        # channels. Otherwise 1/16 would reduce 100 Hz data to 6.25 Hz and
        # destroy the PPG/EDA waveform.
        scale = max(1, int(round(EMG_FS / fs)))
        factor = max(1, self.detail // scale)
        if key != "emg":
            # 100 Hz channels carry no useful content above ~50 Hz; keeping
            # fewer points matters far more for painting cost than fidelity.
            factor = max(factor, int(math.ceil(fs / 50.0)))
        if factor <= 1 or values.size <= factor * 2:
            return values, fs, start_s

        # Snap the first sample to a multiple of `factor` in absolute sample
        # numbers. Skipping `abs_idx0 % factor` samples (the previous version)
        # moved the start *forward* by that amount, leaving the grid at
        # (idx0 + phase) % factor != 0, so the decimation pattern slid on every
        # frame and the stored waveform appeared to dance.
        abs_idx0 = int(round(start_s * fs))
        offset = (factor - (abs_idx0 % factor)) % factor
        if offset:
            values = values[offset:]
            start_s += offset / fs

        n_bins = values.size // factor
        if n_bins < 2:
            return values, fs, start_s

        trimmed = values[: n_bins * factor].reshape(n_bins, factor)
        # Mean of each bin. A min/max envelope would preserve single-sample
        # spikes, but on this broadband bench signal it paints a solid band
        # (each bin spans a large range) and triples the paint cost.
        return trimmed.mean(axis=1), fs / factor, start_s

    def _grow_to_fit(self, key: str, values: np.ndarray) -> None:
        """Expand one pane when its signal leaves the box.

        Spans are otherwise fixed by the zoom control so the trace cannot
        breathe while it scrolls. Growth is one-way and only happens when a
        sample would actually be clipped; Detail / Zoom / Center re-fit the
        panes from scratch, so they can still shrink again.
        """
        center = self._centers[key] if self._centers[key] is not None else 0.0
        span = self._spans[key]
        lo = center - span / 2.0
        hi = center + span / 2.0
        vmin, vmax = self._extent_phys(values, key)
        if vmin >= lo and vmax <= hi:
            return
        # 5 % headroom keeps the trace off the border, where it would trigger
        # another growth on the very next frame.
        new_lo = min(lo, vmin)
        new_hi = max(hi, vmax)
        pad = max((new_hi - new_lo) * 0.05, 1e-9)
        self._centers[key] = (new_lo + new_hi) / 2.0
        self._spans[key] = (new_hi - new_lo) + 2.0 * pad

    def _apply_levels(self, views: dict[str, np.ndarray], force: bool = False) -> None:
        """Apply the Y level; the centre only moves when the user asks.

        Unlike a typical auto-range plot, the span is decided by the zoom
        control (clamped per pane in `_autofit`) and the centre only changes on
        Center / zoom / detail, so the trace does not drift vertically while it
        scrolls. The one exception is overflow: when a sample leaves the box
        the pane grows just enough to show it (see `_grow_to_fit`).
        """
        for key, pane in self.panes.items():
            values = views[key]
            if values.size and self._centers[key] is None:
                # Initial centring only; no automatic tracking afterwards.
                lo, hi = self._range_phys(values, key)
                self._centers[key] = (lo + hi) / 2
                if key == "eda":
                    # First EDA data: fit the span to the actual conductance
                    # instead of leaving the trace pinned to the 100 uS scale.
                    need = max(hi - lo, 1.0) * 1.3
                    self._eda_base_span = min(BASE_SPAN_US,
                                              max(EDA_MIN_SPAN_US, need))
                    self._spans[key] = max(self._eda_base_span / self.zoom, need)

            if values.size:
                self._grow_to_fit(key, values)

            center = self._centers[key] if self._centers[key] is not None else 0.0
            span = self._spans[key]

            last_center, last_span = self._applied[key]
            if (force or last_span != span or last_center is None
                    or abs(center - last_center) > 1e-6):
                pane.set_level(center, span)
                self._applied[key] = (center, span)

    # ---- periodic redraw

    def _refresh(self) -> None:
        """One UI frame; books the next one only after this one finishes."""
        frame_t0 = time.monotonic()
        try:
            self._refresh_frame()
        finally:
            # Adaptive pacing: keep ~40 FPS when frames are cheap, back off
            # automatically when one is expensive.
            elapsed_ms = (time.monotonic() - frame_t0) * 1000.0
            self.timer.start(int(max(5.0, self.FRAME_MS - elapsed_ms)))

    def _refresh_frame(self) -> None:
        # Advance CSV playback before reading the head; it pushes into the same
        # rings a live device would, so everything below is source-agnostic.
        self._pump_file_playback()
        latest_s = self.bufs.emg.total / EMG_FS

        # If samples keep arriving while the button says "stopped", the device
        # was restarted or reconnected: resync the button instead of lying.
        if self._device_stopped and latest_s > self._last_latest_s + 0.2:
            self._device_stopped = False
            self.btn_stop.blockSignals(True)
            self.btn_stop.setChecked(False)
            self.btn_stop.blockSignals(False)
            self.btn_stop.setText("Stop sampling")
        self._last_latest_s = latest_s

        # ---- where to look: live playhead or a frozen history position
        # The slider is a timeline: far right is live, dragging left freezes
        # the view at that moment while acquisition keeps running.
        if self._paused:
            end_s = min(self._paused_end_s, latest_s)
        elif self._device_stopped or self._file_paused:
            # No new samples: hold the frozen position exactly, without letting
            # the playhead advance to the end of the buffered data.
            end_s = self._play_pos / EMG_FS
        elif self._file_done:
            # The file has no newest-sample margin to hide, so show its end.
            end_s = latest_s
        else:
            end_s = self._playhead_s(latest_s)
        # Never ask for a window that reaches further back than the buffer.
        history = self.bufs.emg.count / EMG_FS
        oldest_end = max(0.0, latest_s - max(0.0, history - self.window_s))
        end_s = max(end_s, oldest_end)
        max_delay = max(0.0, latest_s - oldest_end)
        if self._paused and max_delay <= 0.5:
            # Nothing older to review (window covers the whole buffer): go live.
            self._paused = False
            self.slider.blockSignals(True)
            self.slider.setValue(1000)
            self.slider.blockSignals(False)
        want_enabled = max_delay > 0.5
        if self.slider.isEnabled() != want_enabled:
            self.slider.setEnabled(want_enabled)

        delay = max(0.0, latest_s - end_s)
        if self._file_emg is not None:
            state = (" [DONE]" if self._file_done
                     else " [PAUSED]" if self._file_paused else "")
            review = " [REVIEW]" if self._paused else ""
            text = (f"Playback {self._file_pos / EMG_FS:5.1f} / "
                    f"{self._file_duration:5.1f} s{state}{review}")
        elif self._paused:
            text = f"Delay: {delay:5.1f} s  [PAUSED]"
        elif self._device_stopped:
            text = "Sampling stopped"
        else:
            text = "Live"
        if self.delay_label.text() != text:
            self.delay_label.setText(text)

        # Before the buffer covers a full window the axis stays [0, W] and the
        # trace grows left to right; afterwards t0/t1 scroll with the data.
        if end_s <= self.window_s:
            t0, t1 = 0.0, float(self.window_s)
        else:
            t0, t1 = end_s - self.window_s, end_s

        self._drain_markers(latest_s)
        for pane in self.panes.values():
            pane.set_markers(self._markers)

        # Heart rate is computed from the newest PPG samples, so it keeps
        # updating while the visible window is scrolled back.
        self._update_heart_rate()
        hr_text = (f"HR {self._hr_bpm:.0f} bpm"
                   if self._hr_bpm is not None else "HR --")
        self.panes["ppg"].set_title(f"PPG 100 Hz · {hr_text}")

        # ---- fetch one window per channel and apply the fixed Y levels
        views = {}
        starts = {}
        for key in self.panes:
            values, start_s = self._channel_view(key, end_s)
            views[key] = values
            starts[key] = start_s
            self.panes[key].set_time_window(t0, t1)

        self._apply_levels(views)

        # Surface a missing EDA board in the pane itself: a flat 0 uS line is
        # otherwise indistinguishable from a genuinely open electrode pair.
        with self.bufs.lock:
            eda_absent = self.bufs.eda_absent
        self.panes["eda"].set_title(
            "EDA 100 Hz (smoothed) · skin conductance"
            + (" · no board detected" if eda_absent else ""))

        # ---- prepare (smooth/decimate/align) and hand the samples to the panes
        for key, pane in self.panes.items():
            values = views[key]
            if values.size < 2:
                continue
            fs = {"emg": EMG_FS, "ppg": PPG_FS, "eda": EDA_FS}[key]
            values, fs_eff, start_s = self._prepare_trace(values, starts[key], fs, key)
            pane.set_trace(values * CHANNEL_SCALE[key], fs_eff, start_s)

        # ---- status line
        with self.bufs.lock:
            frames = self.bufs.frames
            bench = self.bufs.bench
            saturated = self.bufs.saturated
            eda_absent = self.bufs.eda_absent
            rate = self.bufs.emg_rate
            lost = self.bufs.lost

        if frames:
            now = time.monotonic()
            if now - self._status_t < 0.5:
                return
            self._status_t = now
            loss_pct = 100.0 * lost / max(1, frames + lost)
            if self._file_emg is not None:
                mode = "file"
            else:
                mode = "bench" if bench else "live"
            sat_text = " | saturated" if saturated else ""
            eda_text = " | EDA: no board" if eda_absent else ""
            stop_text = " | stopped" if self._device_stopped else ""
            self.status.setText(
                f"{mode} | {rate:5.0f} Hz | frames {frames} | loss {loss_pct:4.1f}%"
                f"{sat_text}{eda_text}{stop_text}"
            )

    def closeEvent(self, event) -> None:
        self.ble.shutdown()
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    # --auto-connect: scan and connect on startup (handy for demos/autostart).
    if "--auto-connect" in sys.argv or "-a" in sys.argv:
        QTimer.singleShot(300, win.ble.connect)
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())




