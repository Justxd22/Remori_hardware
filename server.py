import json
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from math import radians
from pathlib import Path
from queue import Empty
from struct import unpack
from threading import Lock
from time import monotonic, sleep

from adafruit_bus_device.i2c_device import I2CDevice
from adafruit_extended_bus import ExtendedI2C
from adafruit_mpu6050 import MPU6050
from adafruit_vl53l0x import VL53L0X

from camera import Camera, recording_path
from microphone import Microphone


DISTANCE_BUS = 3
MPU_BUS = 1
HTTP_PORT = 8080
MAX_DISTANCE_MM = 2000
SENSOR_ERRORS = (OSError, RuntimeError, ValueError)


class SensorReader:
    def __init__(self, name, bus, connect, sample, unavailable):
        self.name = name
        self.bus = bus
        self.connect = connect
        self.sample = sample
        self.unavailable = unavailable
        self.lock = Lock()
        self.i2c = None
        self.sensor = None
        self.retry_at = 0

    def read(self):
        with self.lock:
            if monotonic() < self.retry_at:
                return 503, self.unavailable
            try:
                if self.sensor is None:
                    self.i2c = ExtendedI2C(self.bus)
                    self.sensor = self.connect(self.i2c)
                reading = self.sample(self.sensor)
            except SENSOR_ERRORS as error:
                if not self.retry_at:
                    logging.warning("%s on I2C bus %s: %s", self.name, self.bus, error)
                self.disconnect()
                self.retry_at = monotonic() + 2
                return 503, self.unavailable

            self.retry_at = 0
            return 200, reading

    def disconnect(self):
        self.sensor = None
        if self.i2c is not None:
            self.i2c.deinit()
            self.i2c = None

    def close(self):
        with self.lock:
            self.disconnect()


def connect_distance(i2c):
    return VL53L0X(i2c, address=0x29, io_timeout_s=0.5)


def sample_distance(sensor):
    distance = sensor.range
    if 0 < distance <= MAX_DISTANCE_MM:
        return {"status": "ok", "distance_mm": distance}
    return {"status": "out_of_range", "distance_mm": None}


class MPU6500:
    def __init__(self, device):
        self.device = device
        self.data = bytearray(14)
        with self.device as bus:
            # PWR_MGMT_1 and PWR_MGMT_2: wake the chip and enable all axes.
            bus.write(b"\x6b\x01\x00")
            # GYRO_CONFIG and ACCEL_CONFIG: use ±250 °/s and ±2 g.
            bus.write(b"\x1b\x00\x00")
        sleep(0.1)

    def read(self):
        with self.device as bus:
            bus.write_then_readinto(b"\x3b", self.data)
        ax, ay, az, temperature, gx, gy, gz = unpack(">7h", self.data)
        acceleration = tuple(raw * 9.80665 / 16384 for raw in (ax, ay, az))
        gyroscope = tuple(radians(raw / 131.0) for raw in (gx, gy, gz))
        return acceleration, gyroscope, 21.0 + temperature / 333.87


def connect_mpu_address(i2c, address):
    device = I2CDevice(i2c, address, probe=False)
    identity = bytearray(1)
    with device as bus:
        bus.write_then_readinto(b"\x75", identity)

    if identity[0] == 0x70:
        return "MPU6500", MPU6500(device).read
    if identity[0] == 0x68:
        sensor = MPU6050(i2c, address=address)
        return "MPU6050", lambda: (sensor.acceleration, sensor.gyro, sensor.temperature)
    raise ValueError(f"Unsupported MPU chip ID 0x{identity[0]:02x}")


def connect_mpu(i2c):
    try:
        return connect_mpu_address(i2c, 0x68)
    except SENSOR_ERRORS as first_error:
        try:
            return connect_mpu_address(i2c, 0x69)
        except SENSOR_ERRORS as second_error:
            raise RuntimeError(f"0x68: {first_error}, 0x69: {second_error}") from second_error


def sample_mpu(sensor):
    model, read = sensor
    acceleration, gyroscope, temperature = read()
    return {
        "status": "ok",
        "model": model,
        "acceleration_m_s2": acceleration,
        "gyroscope_rad_s": gyroscope,
        "temperature_c": temperature,
    }


class DistanceServer(ThreadingHTTPServer):
    def __init__(self):
        self.page = Path(__file__).with_name("index.html").read_bytes()
        self.sensors = {
            "/api/distance": SensorReader(
                "VL53L0X", DISTANCE_BUS, connect_distance, sample_distance,
                {"status": "unavailable", "distance_mm": None},
            ),
            "/api/mpu": SensorReader(
                "MPU", MPU_BUS, connect_mpu, sample_mpu,
                {"status": "unavailable"},
            ),
        }
        self.api = {path: sensor.read for path, sensor in self.sensors.items()}
        self.microphone = Microphone()
        self.api["/api/mic"] = self.microphone.read
        self.camera = Camera(self.microphone)
        self.api["/api/camera"] = lambda: (200, self.camera.status())
        super().__init__(("0.0.0.0", HTTP_PORT), Handler)

    def server_close(self):
        super().server_close()
        self.camera.close()  # Saves a recording in progress while its audio is still flowing.
        self.microphone.close()
        for sensor in self.sensors.values():
            sensor.close()


class Handler(BaseHTTPRequestHandler):
    timeout = 5

    def do_GET(self):
        path = self.path.partition("?")[0]
        if path == "/":
            self.respond(200, "text/html; charset=utf-8", self.server.page)
        elif path == "/api/mic/audio":
            self.stream_audio()
        elif path == "/api/mic/gain":
            self.respond_json(200, self.server.microphone.gain.settings())
        elif path == "/api/camera/recordings":
            self.respond_json(200, self.server.camera.recordings())
        elif path.startswith("/recordings/"):
            self.send_recording(path.removeprefix("/recordings/"))
        elif path in self.server.api:
            status, reading = self.server.api[path]()
            self.respond(status, "application/json", json.dumps(reading).encode())
        else:
            self.send_error(404)

    def do_POST(self):
        routes = {
            "/api/mic/gain": self.post_gain,
            "/api/camera/start": lambda body: self.server.camera.start(),
            "/api/camera/stop": lambda body: self.server.camera.stop(),
            "/api/camera/delete": lambda body: self.server.camera.delete(body.get("name")),
        }
        route = routes.get(self.path.partition("?")[0])
        if route is None:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 1024:
                raise ValueError("Send a small JSON body")
            body = json.loads(self.rfile.read(length)) if length else {}
            if not isinstance(body, dict):
                raise ValueError("Send a JSON object")
            status, reply = route(body)
        except (ValueError, TypeError) as error:
            status, reply = 400, {"status": "error", "message": str(error)}
        self.respond_json(status, reply)

    def post_gain(self, body):
        return 200, self.server.microphone.gain.update(body.get("mode"), body.get("gain_db"))

    def send_recording(self, name):
        path = recording_path(name)
        if path is None:
            self.send_error(404)
            return
        size = path.stat().st_size
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4" if path.suffix == ".mp4" else "video/x-matroska")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
        self.end_headers()
        try:
            with path.open("rb") as video:
                while chunk := video.read(256 * 1024):
                    self.wfile.write(chunk)
        except ConnectionError:
            pass

    def respond_json(self, status, body):
        self.respond(status, "application/json", json.dumps(body).encode())

    def stream_audio(self):
        started = False
        try:
            with self.server.microphone.listen() as chunks:
                packet = chunks.get(timeout=4)
                if packet is None:
                    self.send_error(503, "Microphone stream unavailable")
                    return
                started = True
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "audio/mpeg")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Connection", "close")
                self.end_headers()
                while packet is not None:
                    self.wfile.write(packet)
                    packet = chunks.get(timeout=4)
        except (ConnectionError, TimeoutError):
            pass
        except (Empty, OSError, RuntimeError):
            if not started:
                self.send_error(503, "Microphone stream unavailable")

    def respond(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def log_request(self, code="-", size="-"):
        # Avoid logging every dashboard poll on the Pi.
        if self.path.partition("?")[0] not in self.server.api:
            super().log_request(code, size)


if __name__ == "__main__":
    with DistanceServer() as server:
        print(f"Listening on port {HTTP_PORT}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
