"""Compile a user's edited firmware in a sandbox, and keep what was built.

WHY A SANDBOX. A sketch cannot run on the gateway, but compiling reads files: an
`#include "/home/ece/.ssh/..."` would print a private key into the error log the user
sees. So the compiler runs in a container with no network and no gateway files. Only the
sketch folder is mounted.

Every build is kept under <results>/builds/<id>/: the exact source, the hex and the log.
"""
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid

IMAGE = "lora-compile"
COMPILE_TIMEOUT_S = 240
SKETCH = {"tx": "sx1276_sweep_tx", "rx": "sx1276_sweep_rx"}
FQBN = {"TEENSY40": "teensy:avr:teensy40", "TEENSY41": "teensy:avr:teensy41"}
# The RX firmware's default pins 3/4 clash with the board. Prepending these is how rx_acc
# was built, because a build property did not reach the sketch.
RX_PREFIX = "#define FAST_RSSI_REF_PIN 22\n#define FAST_RSSI_GATE_PIN 23\n"
FILE_NAME = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]*\.(ino|h|hpp|c|cpp)$")
BUILD_ID = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{6}$")
MAX_FILES, MAX_FILE_BYTES, MAX_LOG = 16, 512 * 1024, 40000


class Builder:
    def __init__(self, source_dir, builds_dir):
        self.source_dir, self.builds_dir = source_dir, builds_dir
        self.lock = threading.Lock()        # one compile at a time: each takes minutes of CPU

    def source(self, role):
        """The original sketch, as the page's editor starts from it."""
        if role not in SKETCH:
            raise ValueError("role must be tx or rx")
        folder = os.path.join(self.source_dir, SKETCH[role])
        files = {}
        for name in sorted(os.listdir(folder)):
            if FILE_NAME.match(name):
                with open(os.path.join(folder, name), encoding="utf-8") as f:
                    files[name] = f.read()
        main = SKETCH[role] + ".ino"
        if role == "rx":
            files[main] = RX_PREFIX + files[main]
        return {"role": role, "main": main, "files": files}

    def _check(self, role, mcu, files):
        if role not in SKETCH:
            raise ValueError("role must be tx or rx")
        if mcu not in FQBN:
            raise ValueError("unknown board")
        if not isinstance(files, dict) or not 1 <= len(files) <= MAX_FILES:
            raise ValueError(f"send 1 to {MAX_FILES} files")
        if SKETCH[role] + ".ino" not in files:
            raise ValueError(f"{SKETCH[role]}.ino is required")
        for name, text in files.items():
            if not FILE_NAME.match(name) or not isinstance(text, str):
                raise ValueError(f"bad file: {name}")
            if len(text.encode()) > MAX_FILE_BYTES:
                raise ValueError(f"{name} is over {MAX_FILE_BYTES // 1024} KB")

    def compile(self, role, mcu, files, client):
        self._check(role, mcu, files)
        build_id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:6]
        dest = os.path.join(self.builds_dir, build_id)
        os.makedirs(os.path.join(dest, "src"))
        for name, text in files.items():
            with open(os.path.join(dest, "src", name), "w", encoding="utf-8") as f:
                f.write(text)
        with self.lock:
            ok, log, hex_data = self._run(role, mcu, files)
        meta = {"id": build_id, "role": role, "mcu": mcu, "ok": ok, "client": client,
                "time": time.time()}
        with open(os.path.join(dest, "compile.log"), "w", encoding="utf-8") as f:
            f.write(log)
        if ok:
            with open(os.path.join(dest, "firmware.hex"), "wb") as f:
                f.write(hex_data)
            meta["md5"] = hashlib.md5(hex_data).hexdigest()
            meta["hex_bytes"] = len(hex_data)
        with open(os.path.join(dest, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=1)
        return {**meta, "log": log}

    def _run(self, role, mcu, files):
        sketch = SKETCH[role]
        name = "lora-compile-" + uuid.uuid4().hex[:10]
        work = tempfile.mkdtemp(prefix="lora-compile-")
        try:
            folder = os.path.join(work, sketch)
            os.mkdir(folder)
            for fname, text in files.items():
                with open(os.path.join(folder, fname), "w", encoding="utf-8") as f:
                    f.write(text)
            cmd = ["docker", "run", "--rm", "--name", name, "--network", "none", "--read-only",
                   "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                   "--pids-limit", "256", "--memory", "3g", "--cpus", "4",
                   "--user", f"{os.getuid()}:{os.getgid()}",
                   "--tmpfs", "/tmp:rw,size=1g,exec", "-v", f"{work}:/work",
                   IMAGE, "arduino-cli", "compile", "--fqbn", FQBN[mcu],
                   "--build-path", "/tmp/build", "--output-dir", "/work/out",
                   f"/work/{sketch}"]
            try:
                p = subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                                   timeout=COMPILE_TIMEOUT_S)
            except subprocess.TimeoutExpired:
                subprocess.run(["docker", "rm", "-f", name], capture_output=True)
                return False, f"compile stopped after {COMPILE_TIMEOUT_S} s", b""
            log = (p.stdout + p.stderr).replace(f"/work/{sketch}/", "")[-MAX_LOG:]
            path = os.path.join(work, "out", sketch + ".ino.hex")
            if p.returncode:
                return False, log, b""
            # the container could write here, so only a plain file is trusted
            if not stat.S_ISREG(os.lstat(path).st_mode):
                return False, log + "\nno firmware file was produced", b""
            with open(path, "rb") as f:
                return True, log, f.read()
        except OSError as e:
            return False, f"the compiler could not run: {e}", b""
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def get(self, build_id):
        """A finished build's meta and hex, or ValueError."""
        if not isinstance(build_id, str) or not BUILD_ID.match(build_id):
            raise ValueError("bad build id")
        dest = os.path.join(self.builds_dir, build_id)
        try:
            with open(os.path.join(dest, "meta.json"), encoding="utf-8") as f:
                meta = json.load(f)
            with open(os.path.join(dest, "firmware.hex"), "rb") as f:
                return meta, f.read()
        except OSError:
            raise ValueError(f"no finished build {build_id}: compile it again")
