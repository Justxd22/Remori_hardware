import logging
import re
import shutil
from datetime import datetime
from pathlib import Path
from signal import SIGINT
from subprocess import DEVNULL, PIPE, Popen, SubprocessError, TimeoutExpired, run
from queue import Empty
from threading import Event, Lock, Thread
from time import monotonic, sleep


RECORDINGS = Path(__file__).with_name("recordings")
WIDTH, HEIGHT, FRAMERATE = 1920, 1080, 30
BITRATE = 8_000_000  # About 60 MB per minute.
MAX_SECONDS = 60 * 60  # Stop automatically after an hour.
MIN_FREE_BYTES = 500 * 1024 * 1024
AUDIO_RATE = 48000  # Mono 16-bit PCM from microphone.py.
FRAME_LATENCY = 1 / FRAMERATE  # The encoder writes a frame about one frame after capture.
NAME = re.compile(r"video-\d{8}-\d{6}\.(mp4|mkv)")


def recording_path(name):
    """Return the file for a recording name, or None if the name isn't one of ours."""
    if not NAME.fullmatch(name or ""):
        return None
    path = RECORDINGS / name
    return path if path.is_file() else None


def audio_alignment(sync):
    """ffmpeg options that line the audio up with the video's first frame."""
    try:
        offset = float(sync.read_text())
    except (OSError, ValueError):
        return []
    if offset >= 0:
        return ["-ss", f"{offset:.3f}"]  # Audio started first: skip its head.
    return ["-itsoffset", f"{-offset:.3f}"]  # Video started first: delay the audio.


class Camera:
    def __init__(self, microphone=None):
        RECORDINGS.mkdir(exist_ok=True)
        self.microphone = microphone
        self.audio_stop = None
        self.audio_thread = None
        self.lock = Lock()
        self.process = None
        self.started = 0.0
        self.stem = None
        self.state = "idle"
        self.message = ""
        self.last_file = None
        self.saver = None
        # Finish any recording left behind by a crash or power loss.
        orphans = sorted(RECORDINGS.glob("video-*.h264"))
        if orphans:
            Thread(target=lambda: [self.finish(path.with_suffix("")) for path in orphans], daemon=True).start()

    def status(self):
        with self.lock:
            elapsed = round(monotonic() - self.started) if self.state == "recording" else None
            return {
                "status": self.state,
                "elapsed_s": elapsed,
                "max_s": MAX_SECONDS,
                "message": self.message,
                "last_file": self.last_file,
            }

    def start(self):
        with self.lock:
            if self.state in ("starting", "recording", "processing"):
                return 409, {"status": self.state, "message": f"The camera is already {self.state}."}
            if shutil.disk_usage(RECORDINGS).free < MIN_FREE_BYTES:
                return 507, {"status": "error", "message": "Less than 500 MB free. Delete some recordings first."}

            self.stem = RECORDINGS / datetime.now().strftime("video-%Y%m%d-%H%M%S")
            self.state = "starting"
            self.message = "Starting the camera…"
            command = [
                "rpicam-vid", "-n", "-t", "0", "--codec", "h264", "--inline",
                "--width", str(WIDTH), "--height", str(HEIGHT), "--framerate", str(FRAMERATE),
                "--bitrate", str(BITRATE), "--flush", "--save-pts", f"{self.stem}.pts",
                "-o", f"{self.stem}.h264",
            ]
            stem = self.stem

        # Start the microphone first so the video's first frame always has audio under it.
        audio_ready, self.audio_stop = Event(), Event()
        audio_start = []
        if self.microphone is not None:
            self.audio_thread = Thread(
                target=self.record_audio, args=(stem, audio_ready, self.audio_stop, audio_start), daemon=True,
            )
            self.audio_thread.start()
            audio_ready.wait(timeout=3)

        try:
            process = Popen(command, stdin=DEVNULL, stdout=DEVNULL, stderr=PIPE)
        except OSError as error:
            self.end_audio()
            with self.lock:
                self.cleanup(stem)
                return self.fail(f"Could not start rpicam-vid: {error}")
        Thread(target=self.watch_first_frame, args=(stem, process, audio_start), daemon=True).start()

        # A missing or busy camera makes rpicam-vid exit within a second or two.
        for _ in range(20):
            sleep(0.1)
            if process.poll() is not None:
                detail = process.stderr.read().decode(errors="replace").strip().splitlines()
                self.end_audio()
                with self.lock:
                    self.cleanup(stem)
                    return self.fail(detail[-1] if detail else "rpicam-vid stopped immediately.")

        with self.lock:
            self.process = process
            self.started = monotonic()
            self.state = "recording"
            self.message = "" if audio_start else "Recording without sound: the microphone is unavailable."
            # Drain stderr so rpicam-vid never blocks on a full pipe.
            Thread(target=self.drain, args=(process,), daemon=True).start()
            Thread(target=self.time_limit, args=(process,), daemon=True).start()
        return 200, self.status()

    def stop(self):
        with self.lock:
            if self.state != "recording":
                return 409, {"status": self.state, "message": "The camera is not recording."}
            process, stem = self.process, self.stem
            self.process = None
            self.state = "processing"
            self.message = "Saving the video…"

        process.send_signal(SIGINT)  # rpicam-vid flushes and closes its files on SIGINT.
        try:
            process.wait(timeout=5)
        except TimeoutExpired:
            process.kill()
            process.wait()
        self.end_audio()
        self.saver = Thread(target=self.finish, args=(stem,), daemon=True)
        self.saver.start()
        return 200, self.status()

    def finish(self, stem):
        h264, pts, mkv, mp4, pcm, sync = (
            stem.with_suffix(s) for s in (".h264", ".pts", ".mkv", ".mp4", ".pcm", ".sync")
        )
        try:
            if not h264.exists() or h264.stat().st_size == 0:
                raise RuntimeError("The camera produced no video.")
            # mkvmerge applies the real frame timestamps; ffmpeg then repackages as MP4 without re-encoding.
            run(["mkvmerge", "-q", "-o", str(mkv), "--timestamps", f"0:{pts}", str(h264)],
                check=True, capture_output=True, timeout=600)
            result = mkv
            if shutil.which("ffmpeg"):
                command = ["ffmpeg", "-loglevel", "error", "-y", "-i", str(mkv)]
                if pcm.exists() and pcm.stat().st_size:
                    command += [*audio_alignment(sync), "-f", "s16le", "-ar", str(AUDIO_RATE), "-ac", "1",
                                "-i", str(pcm), "-map", "0:v", "-map", "1:a", "-c:a", "aac", "-b:a", "128k",
                                "-shortest"]
                command += ["-c:v", "copy", "-movflags", "+faststart", str(mp4)]
                run(command, check=True, capture_output=True, timeout=1800)
                mkv.unlink()
                result = mp4
        except (OSError, SubprocessError, RuntimeError) as error:
            detail = getattr(error, "stderr", b"") or b""
            logging.warning("Saving %s failed: %s %s", stem.name, error, detail.decode(errors="replace").strip())
            with self.lock:
                self.state = "error"
                self.message = f"Saving the video failed: {error}"
            return
        finally:
            for leftover in (h264, pts, pcm, sync):
                leftover.unlink(missing_ok=True)

        with self.lock:
            self.state = "idle"
            self.message = f"Saved {result.name}"
            self.last_file = result.name

    def record_audio(self, stem, ready, stop, audio_start):
        """Write the boosted microphone stream to <stem>.pcm until stop is set."""
        try:
            with self.microphone.listen(pcm=True) as blocks, stem.with_suffix(".pcm").open("wb") as out:
                while True:
                    try:
                        block = blocks.get(timeout=0.2)
                    except Empty:
                        if stop.is_set():
                            break
                        continue
                    if block is None:
                        logging.warning("Microphone stream ended during a recording")
                        break
                    arrived, data = block
                    if not audio_start:
                        # The block arrived when its last sample was captured.
                        audio_start.append(arrived - len(data) / 2 / AUDIO_RATE)
                        ready.set()
                    out.write(data)
                    if stop.is_set() and blocks.empty():
                        break
        except OSError as error:
            logging.warning("Recording audio failed: %s", error)
        finally:
            ready.set()

    def end_audio(self):
        if self.audio_stop is not None:
            self.audio_stop.set()
        if self.audio_thread is not None:
            self.audio_thread.join(timeout=5)
        self.audio_thread = self.audio_stop = None

    def watch_first_frame(self, stem, process, audio_start):
        """Note when the first frame reaches the file, to line the audio up with it."""
        h264 = stem.with_suffix(".h264")
        deadline = monotonic() + 15
        while process.poll() is None and monotonic() < deadline:
            if h264.exists() and h264.stat().st_size:
                if audio_start:
                    offset = monotonic() - FRAME_LATENCY - audio_start[0]
                    stem.with_suffix(".sync").write_text(f"{offset:.3f}\n")
                return
            sleep(0.005)

    def drain(self, process):
        for line in process.stderr:
            pass

    def time_limit(self, process):
        while process.poll() is None:
            sleep(1)
            with self.lock:
                if self.process is not process:
                    return
                over = monotonic() - self.started > MAX_SECONDS
            if over:
                logging.info("Recording reached %s s, stopping", MAX_SECONDS)
                self.stop()
                return
        # rpicam-vid exited by itself, for example when the camera was unplugged.
        with self.lock:
            if self.process is not process:
                return
            self.process = None
            stem = self.stem
            self.state = "processing"
            self.message = "The camera stopped. Saving what was recorded…"
        self.end_audio()
        self.finish(stem)

    def fail(self, message):
        self.state = "error"
        self.message = message
        logging.warning("Camera: %s", message)
        return 503, {"status": "error", "message": message}

    def cleanup(self, stem):
        for suffix in (".h264", ".pts", ".pcm", ".sync"):
            stem.with_suffix(suffix).unlink(missing_ok=True)

    def recordings(self):
        with self.lock:
            busy = self.stem.name if self.stem and self.state in ("recording", "processing") else None
        files = []
        for path in sorted(RECORDINGS.iterdir(), reverse=True):
            if NAME.fullmatch(path.name) and path.stem != busy:
                stat = path.stat()
                files.append({
                    "name": path.name,
                    "size_bytes": stat.st_size,
                    "created": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
                })
        return {"status": "ok", "recordings": files, "free_bytes": shutil.disk_usage(RECORDINGS).free}

    def delete(self, name):
        path = recording_path(name)
        if path is None:
            return 404, {"status": "error", "message": "No such recording."}
        path.unlink()
        return 200, {"status": "ok"}

    def close(self):
        with self.lock:
            recording = self.state == "recording"
        if recording:
            self.stop()
        if self.saver is not None:
            self.saver.join(timeout=60)
