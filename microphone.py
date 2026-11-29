import json
import logging
from array import array
from contextlib import contextmanager
from math import log10, sqrt, tanh
from pathlib import Path
from queue import Empty, Full, Queue
from struct import iter_unpack
from subprocess import DEVNULL, PIPE, CalledProcessError, Popen, SubprocessError, TimeoutExpired, run
from sys import byteorder
from threading import Lock, Thread
from time import monotonic

from lameenc import Encoder


DEVICE = "hw:CARD=sndrpigooglevoi,DEV=0"
SAMPLE_RATE = 48000
CAPTURE_FRAMES = SAMPLE_RATE // 2
STREAM_FRAMES = SAMPLE_RATE // 10
WARMUP_FRAMES = SAMPLE_RATE // 8
FRAME_BYTES = 8  # Two signed 32-bit slots per I²S frame.
FULL_SCALE = 2 ** 23
CAPTURE_COMMAND = [
    "arecord", "-q", "-D", DEVICE, "-t", "raw", "-f", "S32_LE",
    "-r", str(SAMPLE_RATE), "-c", "2",
]
UNAVAILABLE = (503, {"status": "unavailable", "level_dbfs": None})

GAIN_FILE = Path(__file__).with_name("gain.json")
HPF_ALPHA = 0.987  # One-pole high-pass at about 100 Hz removes DC and rumble before boosting.
TARGET_DBFS = -20.0  # Automatic gain aims speech at this output level.
MAX_AUTO_DB = 30.0
MAX_MANUAL_DB = 36.0
GATE_DB = 8.0  # Automatic gain adapts only to blocks this far above the noise floor.
ATTACK = 0.5  # Fraction of the way the gain falls toward its target per 100 ms block.
RELEASE_DB = 1.5  # Maximum gain rise per 100 ms block.
PCM16_SCALE = 32767 / FULL_SCALE
LIMIT = 0.8 * 32767  # Soft limiter knee.
HEADROOM = 32767 - LIMIT


def level_dbfs(pcm):
    if len(pcm) != CAPTURE_FRAMES * FRAME_BYTES:
        raise ValueError("Incomplete I²S capture")
    return sample_level(left_samples(pcm[WARMUP_FRAMES * FRAME_BYTES:]))


def left_samples(pcm):
    # L/R is grounded, so the mic fills the left slot. Its 24 bits are left-aligned.
    return [left >> 8 for left, _ in iter_unpack("<ii", pcm)]


def sample_level(samples):
    average = sum(samples) / len(samples)
    mean_square = sum((sample - average) ** 2 for sample in samples) / len(samples)
    if not mean_square:
        return None
    return round(10 * log10(mean_square / FULL_SCALE ** 2), 1)


def level_reading(level):
    if level is None:
        return 503, {"status": "no_signal", "level_dbfs": None}
    return 200, {"status": "ok", "level_dbfs": level}


def publish(listener, packet):
    try:
        listener.put_nowait(packet)
    except Full:
        # Keep a slow listener near the live position.
        try:
            listener.get_nowait()
        except Empty:
            pass
        listener.put_nowait(packet)


class Gain:
    """High-pass, automatic or manual gain, and a soft limiter for the live stream."""

    def __init__(self):
        self.lock = Lock()
        self.mode = "auto"
        self.manual_db = 12.0
        try:
            saved = json.loads(GAIN_FILE.read_text())
            self.apply(saved.get("mode"), saved.get("manual_gain_db"))
        except (OSError, ValueError, TypeError):
            pass
        self.reset()

    def reset(self):
        self.x1 = self.y1 = 0.0
        self.db = 12.0 if self.mode == "auto" else self.manual_db
        self.noise_db = None

    def apply(self, mode=None, manual_db=None):
        if mode is not None and mode not in ("auto", "manual"):
            raise ValueError("mode must be auto or manual")
        if manual_db is not None:
            manual_db = float(manual_db)
            if not 0 <= manual_db <= MAX_MANUAL_DB:
                raise ValueError(f"gain_db must be between 0 and {MAX_MANUAL_DB:g}")
        with self.lock:
            if mode is not None:
                self.mode = mode
            if manual_db is not None:
                self.manual_db = manual_db

    def update(self, mode=None, manual_db=None):
        self.apply(mode, manual_db)
        settings = self.settings()
        try:
            GAIN_FILE.write_text(json.dumps({k: settings[k] for k in ("mode", "manual_gain_db")}))
        except OSError as error:
            logging.warning("Could not save gain settings: %s", error)
        return settings

    def settings(self):
        with self.lock:
            return {
                "mode": self.mode,
                "manual_gain_db": self.manual_db,
                "current_gain_db": round(self.db, 1),
                "max_manual_gain_db": MAX_MANUAL_DB,
            }

    def process(self, samples):
        with self.lock:
            mode, manual_db = self.mode, self.manual_db

        filtered = [0.0] * len(samples)
        x1, y1, energy = self.x1, self.y1, 0.0
        for index, x in enumerate(samples):
            y1 = HPF_ALPHA * (y1 + x - x1)
            x1 = x
            filtered[index] = y1
            energy += y1 * y1
        self.x1, self.y1 = x1, y1

        rms = sqrt(energy / len(samples))
        block_db = 20 * log10(rms / FULL_SCALE) if rms else -150.0
        current = self.db
        if mode == "manual":
            target = manual_db
        else:
            # Track the background level: drop to quiet blocks at once, rise slowly.
            self.noise_db = block_db if self.noise_db is None else min(self.noise_db + 0.05, block_db)
            target = current
            if block_db > self.noise_db + GATE_DB:
                wanted = min(max(TARGET_DBFS - block_db, 0.0), MAX_AUTO_DB)
                if wanted < current:
                    target = current + (wanted - current) * ATTACK
                else:
                    target = min(wanted, current + RELEASE_DB)

        # Ramp the gain across the block so changes don't click.
        gain = 10 ** (current / 20) * PCM16_SCALE
        step = (10 ** (target / 20) * PCM16_SCALE - gain) / len(samples)
        pcm16 = array("h", bytes(2 * len(samples)))
        for index, y in enumerate(filtered):
            value = y * gain
            gain += step
            if value > LIMIT:
                value = LIMIT + HEADROOM * tanh((value - LIMIT) / HEADROOM)
            elif value < -LIMIT:
                value = -LIMIT - HEADROOM * tanh((-value - LIMIT) / HEADROOM)
            pcm16[index] = int(value)
        with self.lock:
            self.db = target
        return pcm16


class Microphone:
    def __init__(self):
        self.lock = Lock()
        self.last_reading = None
        self.next_capture = 0
        self.stream_process = None
        self.listeners = set()  # MP3 packets for browsers.
        self.pcm_listeners = set()  # (arrival time, 16-bit PCM) blocks for video recordings.
        self.gain = Gain()

    def read(self):
        with self.lock:
            if self.stream_process is not None:
                return self.last_reading or UNAVAILABLE
            if self.last_reading is not None and monotonic() < self.next_capture:
                return self.last_reading

            try:
                capture = run(
                    [*CAPTURE_COMMAND, "--samples", str(CAPTURE_FRAMES)],
                    capture_output=True,
                    check=True,
                    timeout=2.5,
                )
                level = level_dbfs(capture.stdout)
            except (OSError, SubprocessError, ValueError) as error:
                if self.last_reading is None or self.last_reading[1]["status"] != "unavailable":
                    detail = str(error)
                    if isinstance(error, CalledProcessError) and error.stderr:
                        detail = error.stderr.decode(errors="replace").strip()
                    logging.warning("INMP441 capture failed: %s", detail)
                self.last_reading = UNAVAILABLE
            else:
                self.last_reading = level_reading(level)

            self.next_capture = monotonic() + 0.25
            return self.last_reading

    @contextmanager
    def listen(self, pcm=False):
        """Yield a queue of MP3 packets, or of (arrival time, PCM bytes) blocks when pcm is true.

        Both kinds share one arecord process, because the I²S device opens only once.
        None in the queue means the stream ended.
        """
        listener = Queue(maxsize=600 if pcm else 12)  # A recording tolerates 60 s of backlog.
        group = self.pcm_listeners if pcm else self.listeners
        with self.lock:
            if self.stream_process is None:
                self.gain.reset()
                encoder = Encoder()
                encoder.set_in_sample_rate(SAMPLE_RATE)
                encoder.set_out_sample_rate(SAMPLE_RATE)
                encoder.set_channels(1)
                encoder.set_bit_rate(64)
                encoder.set_quality(5)
                encoder.silence()
                capture = Popen(
                    [*CAPTURE_COMMAND, "--period-size=1024", "--buffer-size=4096"],
                    stdout=PIPE,
                    stderr=DEVNULL,
                )
                self.stream_process = capture
                Thread(target=self.pump_audio, args=(capture, encoder), daemon=True).start()
            group.add(listener)

        try:
            yield listener
        finally:
            with self.lock:
                group.discard(listener)
                if not self.listeners and not self.pcm_listeners:
                    self.stop_stream()

    def pump_audio(self, capture, encoder):
        try:
            with capture.stdout as audio:
                audio.read(WARMUP_FRAMES * FRAME_BYTES)
                size = STREAM_FRAMES * FRAME_BYTES
                while len(pcm := audio.read(size)) == size:
                    samples = left_samples(pcm)
                    pcm16 = self.gain.process(samples)
                    if byteorder != "little":
                        pcm16.byteswap()
                    data = pcm16.tobytes()
                    arrived = monotonic()
                    with self.lock:
                        browsers = bool(self.listeners)
                    packet = encoder.encode(data) if browsers else b""
                    reading = level_reading(sample_level(samples))
                    if reading[0] == 200:
                        reading[1]["gain_db"] = round(self.gain.db, 1)
                    with self.lock:
                        if self.stream_process is not capture:
                            return
                        self.last_reading = reading
                        if packet:
                            for listener in self.listeners:
                                publish(listener, packet)
                        for listener in self.pcm_listeners:
                            publish(listener, (arrived, data))
        except (OSError, RuntimeError, ValueError) as error:
            logging.warning("INMP441 stream stopped: %s", error)
        finally:
            with self.lock:
                if self.stream_process is capture:
                    self.stop_stream()

    def stop_stream(self):
        process = self.stream_process
        if process is None:
            return
        self.stream_process = None
        self.next_capture = 0
        for listener in (*self.listeners, *self.pcm_listeners):
            publish(listener, None)
        self.listeners.clear()
        self.pcm_listeners.clear()

        process.terminate()
        try:
            process.wait(timeout=0.5)
        except TimeoutExpired:
            process.kill()
            process.wait()

    def close(self):
        with self.lock:
            self.stop_stream()
