#!/usr/bin/env python3
"""gateway.py — the LoRa gateway: a web page that runs LoRa jobs on the Pis.

    python3 gateway.py                       # serve on this machine's Tailscale IP :8080
    python3 gateway.py --host 127.0.0.1      # local only, for development
    python3 gateway.py --ssh-key ~/.ssh/lora_gateway

WHY IT EXISTS. The Pis cannot join the UnionLabs platform, so they cannot be reserved or
logged into from it. Instead this one service, on a lab machine inside the tailnet, holds
the ONLY credential for the Pis (its SSH key) and offers jobs, not shells: a user picks a
TX Pi, one or more RX Pis and the radio settings; the gateway runs it and returns every
log. No password or key ever reaches the user.

WHAT A JOB DOES
    1. every Pi is checked: visible to this user, online, right firmware, not busy, and
       the channel is not in use by another running job
    2. pi_agent.py is shipped over SSH to each RX Pi, which starts listening
    3. once all report ready, the same agent goes to the TX Pi, which sends `count` packets
    4. more receivers may join while it runs (POST /api/jobs/<id>/receivers)
    5. every log streams back, labelled by Pi name; a summary per receiver is saved
    6. each agent restores its board's own settings (the boards belong to LoRa_Sensing)

Jobs on different Pis and different channels run at the same time.

Standard library only, so the host needs python3 and `tailscale` and nothing else.
"""
import argparse
import base64
import hashlib
import json
import math
import os
import re
import shlex
import subprocess
import threading
import time
import uuid
from firmware_build import Builder
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT = os.path.join(HERE, "pi_agent.py")
PI_NAME = re.compile(r"^raspberrypi-(\d+)$")

BWS = (62500, 125000, 250000, 500000)
LIMITS = dict(sf=(7, 12), cr=(5, 8), pow=(2, 17), size=(6, 255), count=(1, 5000),
              duration_s=(1, 600), freq_mhz=(902.0, 928.0), period_ms=(20, 10000))
MAX_JOB_S = 600             # one job holds two radios for at most this long
RX_TAIL_S = 2.0             # RX keeps listening this long after the TX stops

# ROLE SWAPS. A board's firmware either sends or receives, so using a Pi in the other role
# means flashing it for that job and flashing its own firmware back afterwards. ONLY the
# boards named here are ever flashed, and only with these exact files (--firmware, the
# LoRa_Sensing backup folder; checked by md5 at startup). Adding a Pi here needs its board
# type and its own firmware confirmed first: another MCU needs another build.
FLASHABLE = {"raspberrypi-01": ("TEENSY41", "tx"),      # UART carrier board (PORTS), 2026-12-16
             "raspberrypi-02": ("TEENSY40", "tx"),      # pi name -> (board, its own role)
             "raspberrypi-03": ("TEENSY40", "rx"),      # 02-05: USB bcdDevice 0279 = Teensy 4.0,
             "raspberrypi-04": ("TEENSY40", "rx"),      # roles from their firmware (2026-12-03)
             "raspberrypi-05": ("TEENSY40", "rx"),
             "raspberrypi-06": ("TEENSY41", "rx"),      # USB bcdDevice 0280 = Teensy 4.1 (2026-12-16)
             "raspberrypi-07": ("TEENSY41", "rx"),      # USB bcdDevice 0280 = Teensy 4.1 (checked 2026-12-16)
             "raspberrypi-08": ("TEENSY41", "tx"),      # USB bcdDevice 0280 = Teensy 4.1 (checked 2026-12-16)
             "raspberrypi-09": ("TEENSY41", "tx"),
             "raspberrypi-16": ("TEENSY40", "rx"),
             "raspberrypi-18": ("TEENSY40", "rx")}
FIRMWARE = {("TEENSY40", "rx"): ("pi07/rx_acc.hex", "9ea8f6c14cc36626a25ed70ffe44f55a"),
            ("TEENSY40", "tx"): ("pi08/sx1276_sweep_tx_period_t40.hex", "324eba491922f8fb376927ae9f4c349f"),
            ("TEENSY41", "rx"): ("pi09/rx_acc_t41.hex", "e529f01c6939fa6c0834add1a7dcffc2"),
            ("TEENSY41", "tx"): ("pi09/sx1276_sweep_tx_follow_t41.hex", "b96335ee462cbb11e8435faa98968877")}
# HOW THE PI TALKS TO ITS BOARD, when it is not USB serial (/dev/ttyACM0). On our
# carrier board the Teensy's Serial1 (pins 0/1) is wired to the Pi's UART (GPIO14/15),
# so commands never use USB: the board runs a build with `#define Serial Serial1`, and
# the Pi's serial console must be off (cmdline.txt, serial-getty@ttyS0).
PORTS = {"raspberrypi-01": "/dev/serial0"}     # pi name -> port; absent = /dev/ttyACM0
# Such a board CAN still swap roles if its USB cable stays connected: it is flashed over
# USB (FLASH_PORT) with the UART builds below -- the standard sketches compiled with
# `#define Serial Serial1` -- and checked over the UART. Custom firmware is refused on it
# (a user's sketch talks on USB Serial, so the gateway would lose the board).
FLASH_PORT = "/dev/ttyACM0"
FIRMWARE_UART = {("TEENSY41", "tx"): ("uart/tx_uart_t41.hex", "7de0ce9fcecd70aa4dad356ed71201dd"),
                 ("TEENSY41", "rx"): ("uart/rx_uart_t41.hex", "008caaf41ff854a33a3ae9303a07ddec")}
UNAVAILABLE = "unavailable for the test"
NEEDS_REPAIR = "needs repair"


# ───────────────────────────────────────────── reservations (pluggable) ──
HIDE_OTHERS = False         # --hide-others: a group's gateway lists only its own Pis


def visible_pis(request_ctx, pis):
    """Which Pis this user may see and use.

    A GROUP GATEWAY (started by broker.py with --pis <group> --hide-others) shows only
    the Pis of its group: the broker has already given them to one session. Run alone,
    the gateway lists every Pi and marks the ones outside --pis unavailable.
    LATER the broker can take the group from the platform's reservation record."""
    if HIDE_OTHERS:
        return [p for p in pis if p.get("access") != UNAVAILABLE]
    return pis


def short(name):
    return re.sub(r"^raspberrypi-", "pi", name)


def full_name(name):
    """pi02, 02, 2 or raspberrypi-02 -> raspberrypi-02"""
    m = re.match(r"^(?:raspberrypi-|pi)?0*(\d+)$", str(name).strip())
    return f"raspberrypi-{int(m.group(1)):02d}" if m else str(name).strip()


def foreign_live(peers_url):
    """Channels in use by OTHER groups' running jobs, from the broker. The air is shared
    even when the Pis are not, so a group must not transmit on another group's channel
    by accident. [] when run alone or when the broker does not answer."""
    if not peers_url:
        return []
    try:
        from urllib.request import urlopen
        with urlopen(peers_url, timeout=5) as r:
            return json.load(r).get("live", [])
    except Exception:                                         # noqa: BLE001
        return []


# ─────────────────────────────────────────────────────────── airtime ──
def airtime_ms(sf, bw, cr, size, preamble=8):
    """Semtech SX1276 time on air (explicit header, CRC on). Checked against the
    firmware's own measurement: SF9 / 125 kHz / 16 B -> 164.9 ms vs 165.1 ms measured."""
    tsym = (2 ** sf) / bw * 1000.0
    de = 1 if tsym > 16 else 0
    n = 8 + max(math.ceil((8 * size - 4 * sf + 28 + 16) / (4 * (sf - 2 * de))) * cr, 0)
    return (preamble + 4.25) * tsym + n * tsym


# ─────────────────────────────────────────────────────────── the Pis ──
class Fleet:
    def __init__(self, ssh_key=None, probe_ttl=60, enabled=None, firmware_dir=None, state_dir=None):
        self.ssh_key = ssh_key
        # Boards a restore failed on. They stay out of use until someone repairs them, and
        # this survives a gateway restart, so a stuck board is never offered by mistake.
        self.repair_path = os.path.join(state_dir, "needs_repair.json") if state_dir else None
        self.repairs = {}                   # pi name -> {"reason", "saved"}
        if self.repair_path and os.path.exists(self.repair_path):
            with open(self.repair_path, encoding="utf-8") as f:
                self.repairs = json.load(f)
        self.firmware = {}                  # (board, role) -> hex bytes; empty = no role swaps
        if firmware_dir:
            for key, (path, md5) in FIRMWARE.items():
                with open(os.path.join(firmware_dir, path), "rb") as f:
                    data = f.read()
                if hashlib.md5(data).hexdigest() != md5:
                    raise SystemExit(f"{path} is not the expected build (md5 differs)")
                self.firmware[key] = data
        self.firmware_uart = {}             # the same, for boards on a UART (PORTS)
        if firmware_dir:
            for key, (path, md5) in FIRMWARE_UART.items():
                full = os.path.join(firmware_dir, path)
                if not os.path.exists(full):
                    continue                # no UART builds: those boards keep their role
                with open(full, "rb") as f:
                    data = f.read()
                if hashlib.md5(data).hexdigest() != md5:
                    raise SystemExit(f"{path} is not the expected build (md5 differs)")
                self.firmware_uart[key] = data
        # Pis this gateway may touch. Others are listed but never probed or used: their
        # boards may belong to another project, and even a STATUS opens their radio.
        self.enabled = set(enabled) if enabled else None
        self.ttl = probe_ttl
        self.lock = threading.Lock()
        self.busy = {}                      # pi name -> job id
        self.cache = {}                     # pi name -> probe result
        self.cache_t = 0.0

    def ssh_cmd(self, pi, args):
        num = PI_NAME.match(pi["name"]).group(1)
        cmd = ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
               "-o", "StrictHostKeyChecking=accept-new"]
        if self.ssh_key:
            cmd += ["-i", self.ssh_key]
        # The agent travels as a COMMAND ARGUMENT, not on stdin, so stdin stays free as the
        # job's stop channel (see pi_agent.STOP). base64 sidesteps every quoting issue;
        # the file is re-read per call so an edit takes effect on the next job.
        with open(AGENT, "rb") as f:
            code = base64.b64encode(f.read()).decode()
        boot = (f"import base64;exec(compile(base64.b64decode('{code}'),"
                f"'pi_agent.py','exec'))")
        if pi["name"] in PORTS:
            args = list(args) + ["--port", PORTS[pi["name"]]]
            if args and args[0] == "flash":
                args += ["--flash-port", FLASH_PORT]
        # the remote side runs through a shell: every argument is validated, and quoted
        remote = "python3 -c " + shlex.quote(boot) + " " + " ".join(shlex.quote(str(a)) for a in args)
        return cmd + [f"pi{num}@{pi['ip']}", remote]

    def tailnet(self):
        out = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                             text=True, timeout=10).stdout
        d = json.loads(out)
        pis = []
        for p in (d.get("Peer") or {}).values():
            # The tailnet MACHINE name is the first label of DNSName. HostName is the
            # OS hostname, which is plain "raspberrypi" on every Pi.
            name = (p.get("DNSName") or "").split(".")[0]
            if PI_NAME.match(name):
                pis.append({"name": name, "ip": (p.get("TailscaleIPs") or [""])[0],
                            "online": bool(p.get("Online"))})
        return sorted(pis, key=lambda x: int(PI_NAME.match(x["name"]).group(1)))

    def probe(self, pi):
        """Ask the board what it is (read-only STATUS)."""
        try:
            p = subprocess.run(self.ssh_cmd(pi, ["status"]), stdin=subprocess.DEVNULL,
                               capture_output=True, timeout=20)
        except subprocess.TimeoutExpired:
            return {"access": "timeout"}
        if p.returncode == 255:
            return {"access": "no ssh access"}
        for line in p.stdout.decode(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            if ev.get("event") == "status":
                return {"access": "ok", "role": ev.get("role"),
                        "board": {k: ev.get(k) for k in ("freq", "sf", "bw", "cr", "pow")
                                  if ev.get(k) is not None}}
            if ev.get("event") == "error":
                return {"access": "ok", "role": None, "error": ev.get("error")}
        return {"access": "ok", "role": None, "error": "no reply from the board"}

    def list(self, refresh=False):
        pis = self.tailnet()
        stale = refresh or time.time() - self.cache_t > self.ttl
        if stale:
            todo = [p for p in pis if p["online"] and p["name"] not in self.busy
                    and self.allowed(p["name"]) and p["name"] not in self.repairs]
            res = {}
            ts = [threading.Thread(target=lambda p=p: res.__setitem__(p["name"], self.probe(p)))
                  for p in todo]
            for t in ts:
                t.start()
            for t in ts:
                t.join(25)
            with self.lock:
                self.cache.update(res)
                self.cache_t = time.time()
        for p in pis:
            if not self.allowed(p["name"]):
                p["access"] = UNAVAILABLE
            elif p["name"] in self.repairs:
                p["access"] = NEEDS_REPAIR
                p["repair_reason"] = self.repairs[p["name"]]["reason"]
            elif not p["online"]:
                p["access"] = "offline"
            else:
                p.update(self.cache.get(p["name"], {}))
            p["busy"] = self.busy.get(p["name"])
            p["can_swap"] = self.can_swap(p["name"])
            p["mcu"], p["home_role"] = FLASHABLE.get(p["name"], (None, None))
        return pis

    def mark_repair(self, name, reason, saved):
        with self.lock:
            self.repairs[name] = {"reason": reason, "saved": saved}
            self._save_repairs()

    def clear_repair(self, name):
        with self.lock:
            self.repairs.pop(name, None)
            self._save_repairs()

    def _save_repairs(self):
        if self.repair_path:
            os.makedirs(os.path.dirname(self.repair_path), exist_ok=True)
            with open(self.repair_path, "w", encoding="utf-8") as f:
                json.dump(self.repairs, f, indent=1)

    def can_swap(self, name):
        if name in PORTS:                   # a UART board needs its own builds, both roles
            mcu = FLASHABLE.get(name, (None,))[0]
            if not all((mcu, r) in self.firmware_uart for r in ("tx", "rx")):
                return False
        return (bool(self.firmware) and name in FLASHABLE and self.allowed(name)
                and name not in self.repairs)

    def agent(self, pi, args, log, stdin=None, timeout=30):
        """One short agent run (status, flash, apply): its events go to `log`."""
        p = subprocess.run(self.ssh_cmd(pi, args), input=stdin or b"",
                           capture_output=True, timeout=timeout)
        evs = []
        for line in p.stdout.decode(errors="replace").splitlines():
            try:
                evs.append(json.loads(line))
            except ValueError:
                pass
        log.extend(e for e in evs if e.get("event") != "done")
        bad = [e["error"] for e in evs if e.get("event") == "error"]
        if bad or p.returncode:
            raise RuntimeError(f"{pi['name']}: " + (bad[0] if bad else f"agent exit {p.returncode}"))
        return evs

    def read_status(self, pi, log):
        evs = self.agent(pi, ["status"], log)
        st = next((e for e in evs if e.get("event") == "status"), None)
        if not st:
            raise RuntimeError(f"{pi['name']}: no STATUS")
        return {k: v for k, v in st.items() if k not in ("event", "t")}

    def flash(self, pi, role, log, data=None):
        """Load a role's firmware, or `data`, a user's build compiled for this board."""
        mcu = FLASHABLE[pi["name"]][0]      # KeyError = refuse: never flash an unlisted Pi
        if pi["name"] in PORTS:
            if data:
                raise RuntimeError(f"{pi['name']} talks over a UART: custom firmware is not "
                                   f"supported on it")
            data = self.firmware_uart[(mcu, role)]
        self.agent(pi, ["flash", "--role", role, "--mcu", mcu], log,
                   stdin=data or self.firmware[(mcu, role)], timeout=120)

    def apply(self, pi, state, log):
        evs = self.agent(pi, ["apply", "--state", json.dumps(state)], log)
        return any(e.get("event") == "restored" and e.get("ok") for e in evs)

    def allowed(self, name):
        return self.enabled is None or name in self.enabled

    def claim(self, names, job_id):
        with self.lock:
            taken = [n for n in names if n in self.busy]
            if taken:
                return taken
            for n in names:
                self.busy[n] = job_id
            return []

    def release(self, names):
        with self.lock:
            for n in names:
                self.busy.pop(n, None)


# ──────────────────────────────────────────────────────────── jobs ──
# ONE TX, ONE OR MORE RX. A LoRa transmission is a broadcast: every receiver tuned to the
# channel hears it, so a job is one transmitter and the receivers listening to it. More
# receivers can JOIN a running job (POST /api/jobs/<id>/receivers); each is scored only on
# the packets sent after it started listening.
#
# SEVERAL JOBS AT ONCE, on disjoint Pis. A Pi belongs to one job at a time (Fleet.claim).
# Two jobs on overlapping channels are refused UNLESS the new one asks for it
# (share_channel): an interference or coexistence test wants exactly that. The firmware
# puts no transmitter id in a packet -- only its sequence number, its SF/BW byte and the
# TX power -- so while a channel is shared each receiver counts only packets carrying its
# own job's SF/BW AND power. Two sharing jobs with the same SF, BW and power cannot be
# told apart except by sequence number, which can overlap; the job says so.
MAX_RX = 4                  # receivers per job (and the series the page can tell apart)
FINAL = ("done", "failed")


class Job:
    def __init__(self, spec, tx, rxs):
        self.id = time.strftime("%Y%m%d-%H%M%S-") + uuid.uuid4().hex[:4]
        self.spec, self.tx = spec, tx
        self.state = "queued"
        self.error = None
        self.lock = threading.Lock()
        self.pis = {tx["name"]: tx}         # name -> pi record, every Pi in the job
        self.logs = {tx["name"]: []}
        self.receivers = {}                 # rx name -> {state, joined, ready_gt, error}
        self.ready = {}                     # rx name -> Event, set on ready or error
        for r in rxs:
            self.add_receiver(r, joined=False)
        self.summary = None
        self.created = time.time()
        self.procs = {}                     # pi name -> its ssh process (stdin = stop channel)
        self.saved = {}                     # pi name -> its STATUS before a firmware swap
        self.helpers = []                   # threads of receivers that joined late
        self.closing = False                # set once: no receiver may start after it
        self.stop_requested = False

    def add_receiver(self, pi, joined):
        """Caller holds self.lock, or is the constructor."""
        n = pi["name"]
        self.pis[n] = pi
        self.logs[n] = []
        self.receivers[n] = {"state": "waiting", "joined": joined, "ready_gt": None,
                             "error": None}
        self.ready[n] = threading.Event()

    @property
    def rx_names(self):
        return list(self.receivers)

    def live(self):
        return self.state not in FINAL

    def tell(self, name, line):
        p = self.procs.get(name)
        if p and p.poll() is None:
            try:
                p.stdin.write((line + "\n").encode())
                p.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                pass

    def stop(self):
        """The Stop button: the TX stops sending; the receivers are stopped by run_job
        after their tail, so the last packets in flight are still counted."""
        self.stop_requested = True
        self.tell(self.tx["name"], "stop")

    def tx_event(self, kind):
        return next((e for e in self.logs[self.tx["name"]] if e.get("event") == kind), None)

    def view(self, full=True, since=None):
        with self.lock:
            rec = {n: dict(i, seq_from=seq_from(self, n)) for n, i in self.receivers.items()}
            logs = list(self.logs.items())
        v = {"id": self.id, "state": self.state, "error": self.error, "spec": self.spec,
             "tx": self.tx["name"], "rx": list(rec), "receivers": rec,
             "summary": self.summary, "created": self.created,
             "stop_requested": self.stop_requested, "now": round(time.time(), 3),
             "can_join": self.live() and not self.closing and len(rec) < MAX_RX}
        if full:
            # `since` = how many events of each log the caller already has, so a page
            # polling a long run fetches only what is new
            since = since or {}
            v["logs"] = {n: evs[since.get(n, 0):] for n, evs in logs}
            v["log_len"] = {n: len(evs) for n, evs in logs}
        return v

    def brief(self):
        """The numbers the page's tiles show, without the logs: what a terminal polls.
        While running: packets sent so far and, per receiver, unique CRC-ok packets of
        this job so far. The exact final figures are in `summary` once it is done."""
        v = self.view(full=False)
        tx = self.logs[self.tx["name"]]
        prog = [e for e in tx if e.get("event") in ("progress", "sent")]
        started = self.tx_event("started")
        live = {"sent": prog[-1]["sent"] if prog else 0, "receivers": {}}
        for n in self.rx_names:
            pk = [e for e in self.logs[n] if e.get("event") == "packet" and own_packet(self, e)
                  and (started is None or e["seq"] >= started["seq_first"])]
            live["receivers"][n] = {"crc_ok": len({e["seq"] for e in pk if e.get("crc_ok")}),
                                    "crc_fail": sum(1 for e in pk if not e.get("crc_ok"))}
        v["live"] = live
        return v


def seq_from(job, name):
    """The first sequence number this receiver is accountable for.

    A receiver there from the start owes every packet. One that JOINED owes only those
    sent after it began listening: the TX's seq counter at that moment, worked out from
    the gateway's own clock (`gt`, stamped as each line arrives, so the two Pis' clocks
    never have to agree). A packet still on air at that moment is not owed. The page
    lowers this further if the receiver did decode an earlier packet."""
    started = job.tx_event("started")
    if not started:
        return None
    first = started["seq_first"]
    info = job.receivers[name]
    if not info["joined"]:
        return first
    if info["ready_gt"] is None:
        return None
    s = job.spec
    late = info["ready_gt"] - started["gt"] - s["airtime_ms"] / 1000
    return first + max(0, math.ceil(late / (s["period_ms"] / 1000)))


def channel_of(spec):
    half = spec["bw"] / 2e6
    return spec["freq_mhz"] - half, spec["freq_mhz"] + half


def clashes(spec, jobs):
    """Live jobs whose channel overlaps this one's (centre +- bw/2)."""
    lo, hi = channel_of(spec)
    out = []
    for j in jobs:
        jlo, jhi = channel_of(j.spec)
        if lo < jhi and jlo < hi:
            out.append(j)
    return out


def free_freq(spec, jobs):
    """The nearest centre frequency, 0.1 MHz steps, that overlaps no live job."""
    f_lo, f_hi = LIMITS["freq_mhz"]
    want = spec["freq_mhz"]
    for k in range(int((f_hi - f_lo) * 10) + 1):
        for f in (want + k / 10, want - k / 10):
            f = round(f, 1)
            if f_lo <= f <= f_hi and not clashes(dict(spec, freq_mhz=f), jobs):
                return f
    return None


def role_check(fleet, p, want):
    """Can this Pi play `want` in a job? Raises if not; returns True when it has to be
    flashed for it (a board found away from home is taken home afterwards too)."""
    if p.get("access") != "ok":
        raise ValueError(f"{p['name']}: {p.get('access', 'unknown')}")
    if p.get("busy"):
        raise ValueError(f"{p['name']} is busy with job {p['busy']}")
    role, home = p.get("role"), p.get("home_role")
    swappable = fleet.can_swap(p["name"]) and role in ("tx", "rx")
    if role != want and not swappable:
        raise ValueError(f"{p['name']} runs the {role} firmware and cannot be the "
                         f"{want.upper()} end")
    return swappable and (role != want or role != home)


def validate(body, fleet, request_ctx, builder=None):
    def num(k, cast=int):
        try:
            v = cast(body[k])
        except (KeyError, TypeError, ValueError):
            raise ValueError(f"{k}: missing or not a number")
        lo, hi = LIMITS[k]
        if not lo <= v <= hi:
            raise ValueError(f"{k} must be {lo}..{hi}, got {v}")
        return v

    spec = {"sf": num("sf"), "cr": num("cr"), "pow": num("pow"), "size": num("size"),
            "freq_mhz": num("freq_mhz", float)}
    # STOP AFTER: a packet count, or a duration. One of the two, never both.
    spec["stop_by"] = "seconds" if body.get("stop_by") == "seconds" else "packets"
    if spec["stop_by"] == "seconds":
        spec["duration_s"] = num("duration_s", float)
    else:
        spec["count"] = num("count")
    try:
        spec["bw"] = int(body["bw"])
    except (KeyError, TypeError, ValueError):
        raise ValueError("bw: missing or not a number")
    if spec["bw"] not in BWS:
        raise ValueError(f"bw must be one of {BWS}")
    air = airtime_ms(spec["sf"], spec["bw"], spec["cr"], spec["size"])
    spec["airtime_ms"] = round(air, 1)
    if body.get("period_ms") in (None, "", 0, "0"):
        spec["period_ms"] = int(max(air * 1.5 + 50, 100))
    else:
        spec["period_ms"] = num("period_ms")
        if spec["period_ms"] < air + 20:
            raise ValueError(f"period {spec['period_ms']} ms is shorter than one packet on "
                             f"air ({air:.0f} ms) plus 20 ms -- raise it or lower SF/size")
    if spec["stop_by"] == "packets":
        spec["duration_s"] = round(spec["count"] * spec["period_ms"] / 1000, 1)
        if spec["duration_s"] > MAX_JOB_S:
            raise ValueError(f"{spec['count']} packets x {spec['period_ms']} ms is "
                             f"{spec['duration_s']:.0f} s, over the {MAX_JOB_S} s limit -- "
                             f"send fewer packets or use a shorter interval")
    else:
        spec["count_expected"] = int(spec["duration_s"] * 1000 // spec["period_ms"]) + 1

    # rx: one name, a list, or "a,b" -- the page sends a list
    names = body.get("rx")
    if isinstance(names, str):
        names = [n.strip() for n in names.split(",")]
    if not isinstance(names, list):
        names = []
    names = list(dict.fromkeys(full_name(n) for n in names if n))
    pis = {p["name"]: p for p in visible_pis(request_ctx, fleet.list())}
    tx = pis.get(full_name(body.get("tx") or ""))
    rxs = [pis.get(n) for n in names]
    if not tx or not rxs or not all(rxs):
        raise ValueError("choose a TX Pi and at least one RX Pi from the list")
    if tx["name"] in names:
        raise ValueError("the TX Pi cannot also be one of its receivers")
    if len(rxs) > MAX_RX:
        raise ValueError(f"at most {MAX_RX} receivers per job")
    spec["swap"] = [p["name"] for p, want in [(tx, "tx")] + [(r, "rx") for r in rxs]
                    if role_check(fleet, p, want)]
    # A user's build replaces the firmware for this job, so it must fit the board, and the
    # board must be one the gateway can flash back afterwards. Custom RX code goes on
    # EVERY receiver the job starts with.
    spec["client"] = request_ctx.get("client")
    spec["custom"] = {}
    for want, group in (("tx", [tx]), ("rx", rxs)):
        build_id = body.get("custom_" + want)
        if not build_id:
            continue
        if not builder:
            raise ValueError("this gateway cannot load custom firmware")
        meta, _ = builder.get(build_id)
        if meta["role"] != want:
            raise ValueError(f"build {build_id} is {meta['role'].upper()} firmware, not {want.upper()}")
        for p in group:
            if p["name"] in PORTS:
                raise ValueError(f"{p['name']} talks to its board over a UART: custom "
                                 f"firmware is not supported on it")
            if not fleet.can_swap(p["name"]):
                raise ValueError(f"{p['name']} cannot take custom firmware")
            if meta["mcu"] != p["mcu"]:
                raise ValueError(f"build {build_id} is for {meta['mcu']} but {p['name']} is "
                                 f"{p['mcu']}: compile it again for this Pi")
            if p["name"] not in spec["swap"]:
                spec["swap"].append(p["name"])
        spec["custom"][want] = {"build": build_id, "md5": meta["md5"]}
    spec["share_channel"] = bool(body.get("share_channel"))
    spec["tx"], spec["rx"] = tx["name"], names
    return spec, tx, rxs


def job_args(s):
    freq = int(round(s["freq_mhz"] * 1e6))
    common = ["--sf", s["sf"], "--bw", s["bw"], "--cr", s["cr"], "--freq", freq]
    # RX --seconds is only a backstop: run_job stops it RX_TAIL_S after the TX ends
    rx_args = ["rx", *common, "--seconds", round(s["duration_s"] + 60, 1)]
    tx_args = ["tx", *common, "--pow", s["pow"], "--size", s["size"],
               "--period-us", s["period_ms"] * 1000]
    tx_args += (["--seconds", s["duration_s"]] if s["stop_by"] == "seconds"
                else ["--count", s["count"]])
    return rx_args, tx_args


def pump(job, fleet, pi, args, on_event=None):
    """Run the agent on one Pi and collect its events into the job's log for that Pi.
    Each event gets `gt`, the gateway's clock when it arrived."""
    name = pi["name"]
    proc = subprocess.Popen(fleet.ssh_cmd(pi, args), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    with job.lock:
        job.procs[name] = proc
        late = job.closing
    if late:                                # the job ended while this one was starting
        try:
            proc.stdin.close()
        except OSError:
            pass
    for raw in proc.stdout:
        line = raw.decode(errors="replace").strip()
        try:
            ev = json.loads(line)
        except ValueError:
            ev = {"event": "text", "text": line, "t": round(time.time(), 3)}
        ev["gt"] = round(time.time(), 3)
        job.logs[name].append(ev)
        if on_event:
            on_event(ev)
    proc.wait()
    return proc.returncode


def listen(job, fleet, pi, rx_args):
    """One receiver, for as long as the job runs. Blocks; run it in a thread."""
    name = pi["name"]
    info, ready = job.receivers[name], job.ready[name]

    def seen(ev):
        if ev.get("event") == "ready":
            info["ready_gt"] = ev["gt"]
            info["state"] = "listening"
            ready.set()
        elif ev.get("event") == "error":
            info["state"], info["error"] = "failed", ev.get("error")
            ready.set()

    info["state"] = "starting"
    try:
        pump(job, fleet, pi, rx_args, seen)
    except Exception as e:                                    # noqa: BLE001
        info["state"], info["error"] = "failed", str(e)
    if info["state"] == "listening":
        info["state"] = "stopped"
    elif info["state"] == "starting":
        info["state"], info["error"] = "failed", info["error"] or "stopped before it was ready"
    ready.set()


def prepare(job, fleet, pi, want, builder=None):
    """Save the board's STATUS, then load the firmware its part in the job needs."""
    name, log = pi["name"], job.logs[pi["name"]]
    st = fleet.read_status(pi, log)
    with job.lock:
        job.saved[name] = st
    custom = job.spec["custom"].get(want) if name in job.spec["swap"] else None
    if custom and not (want == "rx" and job.receivers[name]["joined"]):
        fleet.flash(pi, want, log, data=builder.get(custom["build"])[1])
    elif st["role"] != want:
        fleet.flash(pi, want, log)


def in_parallel(fn, items):
    """Run fn on each item at once; return the errors."""
    errs = []

    def one(x):
        try:
            fn(x)
        except Exception as e:                                # noqa: BLE001
            errs.append(str(e))
    ts = [threading.Thread(target=one, args=(x,)) for x in items]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    return errs


def join_receiver(job, fleet, pi, swap):
    """A receiver added to a running job: load RX firmware if needed, then listen."""
    name = pi["name"]
    info = job.receivers[name]
    try:
        if swap:
            info["state"] = "loading RX firmware"
            prepare(job, fleet, pi, "rx")
        if job.closing:
            info["state"], info["error"] = "failed", "the job ended before it was ready"
            return
        listen(job, fleet, pi, job_args(job.spec)[0])
    except Exception as e:                                    # noqa: BLE001
        info["state"], info["error"] = "failed", str(e)
        job.ready[name].set()


def run_job(job, fleet, results_dir, builder=None):
    s = job.spec
    rx_args, tx_args = job_args(s)
    rx_threads = []
    state, error = "failed", "interrupted"
    try:
        todo = [(job.pis[n], "rx") for n in job.rx_names] + [(job.tx, "tx")]
        todo = [(p, w) for p, w in todo if p["name"] in s["swap"]]
        if todo:
            job.state = "loading firmware on " + ", ".join(p["name"] for p, _ in todo)
            errs = in_parallel(lambda pw: prepare(job, fleet, pw[0], pw[1], builder), todo)
            if errs:
                raise RuntimeError("; ".join(errs))
        job.state = "starting receivers"
        first = job.rx_names
        for n in first:
            t = threading.Thread(target=listen, args=(job, fleet, job.pis[n], rx_args))
            t.start()
            rx_threads.append(t)
        for n in first:
            if not job.ready[n].wait(25) or job.receivers[n]["state"] != "listening":
                raise RuntimeError(f"{n} did not start listening"
                                   + (f": {job.receivers[n]['error']}"
                                      if job.receivers[n]["error"] else ""))
        job.state = "transmitting"
        if not job.stop_requested:
            pump(job, fleet, job.tx, tx_args)
        job.state = "collecting"
        time.sleep(RX_TAIL_S)               # let the last packet in flight land
        with job.lock:
            job.closing = True
            names = job.rx_names
        for n in names:
            job.tell(n, "stop")
        for t in rx_threads:
            t.join(30)
        tx_errs = [e["error"] for e in job.logs[job.tx["name"]] if e.get("event") == "error"]
        rx_errs = [f"{n}: {job.receivers[n]['error']}" for n in first
                   if job.receivers[n]["state"] == "failed"]
        errs = [f"{job.tx['name']}: {e}" for e in tx_errs] + rx_errs
        state, error = ("failed" if errs else "done"), "; ".join(errs) or None
    except Exception as e:                                    # noqa: BLE001
        state, error = "failed", str(e)
    finally:
        with job.lock:
            job.closing = True
            procs = list(job.procs.values())
        for p in procs:                     # closing stdin = EOF = the agent stops too
            try:
                p.stdin.close()
            except OSError:
                pass
        for t in job.helpers:               # a late receiver may still be loading firmware
            t.join(180)
        with job.lock:
            procs = list(job.procs.values())
        for p in procs:                     # the serial port must be free before flashing
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.wait(15)
            except subprocess.TimeoutExpired:
                p.kill()
        job.summary = summarize(job)
        # Back to its own firmware and settings, on every path out of the job. Only then
        # is the job finished: the page must not offer a board that is still being flashed.
        for name, st in list(job.saved.items()):
            pi = job.pis[name]
            home = FLASHABLE[name][1]
            job.state = f"restoring {name}"
            ok = False
            try:
                fleet.flash(pi, home, job.logs[name])
                # a board found away from home: its own settings are gone, the firmware is back
                ok = fleet.apply(pi, st, job.logs[name]) if st["role"] == home else True
            except Exception as e:                            # noqa: BLE001
                state = "failed"
                error = "; ".join(x for x in (error, f"{name} NOT restored: {e}") if x)
                fleet.mark_repair(name, str(e), st)
            job.summary["boards_restored"][name] = ok
        job.state, job.error = state, error
        fleet.release(list(job.pis))
        fleet.cache_t = 0.0                 # roles may have changed: ask the boards again
        os.makedirs(results_dir, exist_ok=True)
        with open(os.path.join(results_dir, f"job-{job.id}.json"), "w") as f:
            json.dump(job.view(), f, indent=1)


def own_packet(job, e):
    """Did this job's transmitter send this packet? Its SF/BW must match -- and while the
    channel is shared, its TX power too, the only other thing a packet says about its
    sender."""
    if not e.get("cfg_match"):
        return False
    if job.spec.get("shared_with") and e.get("pow_dbm") is not None:
        return e["pow_dbm"] == job.spec["pow"]
    return True


def summarize(job):
    """Per receiver: delivered = unique CRC-ok sequence numbers it owed / packets it owed."""
    started, tx_ev = job.tx_event("started"), job.tx_event("sent")
    sent = tx_ev["sent"] if tx_ev else None
    hi = tx_ev["seq_end"] if tx_ev else None
    receivers = {}
    for name, info in job.receivers.items():
        pk = [e for e in job.logs[name] if e.get("event") == "packet"]
        lo = seq_from(job, name)
        if started:
            mine = [e for e in pk if own_packet(job, e) and e["seq"] >= started["seq_first"]
                    and (hi is None or e["seq"] < hi)]
            if lo is not None and mine:     # it did hear an earlier packet: owe from there
                lo = min(lo, min(e["seq"] for e in mine))
            mine = [e for e in mine if lo is not None and e["seq"] >= lo]
        else:
            mine = []
        ok = [e for e in mine if e["crc_ok"]]
        uniq = {e["seq"] for e in ok}
        owed = max(hi - lo, 0) if hi is not None and lo is not None else None

        def stat(key):
            v = [e[key] for e in ok]
            return {"mean": round(sum(v) / len(v), 2), "min": min(v), "max": max(v)} if v else None

        receivers[name] = {"joined": info["joined"], "state": info["state"],
                           "error": info["error"], "seq_from": lo, "owed": owed,
                           "received_crc_ok": len(uniq),
                           "crc_fail": sum(1 for e in mine if not e["crc_ok"]),
                           "other_packets": len(pk) - len(mine),
                           "pdr": round(len(uniq) / owed, 3) if owed else None,
                           "rssi_dbm": stat("rssi_dbm"), "snr_db": stat("snr_db"),
                           "fei_hz": stat("fei_hz")}
    restored = {n: next((e.get("ok") for e in evs if e.get("event") == "restored"), None)
                for n, evs in job.logs.items()}
    return {"sent": sent, "receivers": receivers,
            "shared_with": job.spec.get("shared_with") or [],
            "airtime_ms": tx_ev.get("airtime_us", 0) / 1000 if tx_ev else None,
            "boards_restored": restored}


# ───────────────────────────────────────────────────────────── http ──
class Gateway:
    def __init__(self, fleet, results_dir, builder=None, peers_url=None):
        self.fleet, self.results_dir, self.builder = fleet, results_dir, builder
        self.peers_url = peers_url              # the broker's list of other groups' channels
        self.jobs = {}
        self.lock = threading.Lock()        # the channel check and the claim are one step

    def live(self):
        return [j for j in self.jobs.values() if j.live()]

    def submit(self, body, ctx):
        spec, tx, rxs = validate(body, self.fleet, ctx, self.builder)
        if not spec["share_channel"]:
            other = clashes(spec, [_Foreign(x) for x in foreign_live(self.peers_url)])
            if other:
                alt = free_freq(spec, self.live() + [_Foreign(x) for x in
                                                     foreign_live(self.peers_url)])
                raise ValueError(
                    f"{spec['freq_mhz']} MHz at {spec['bw'] / 1000:g} kHz overlaps another "
                    f"group's job ({other[0].spec['freq_mhz']} MHz at "
                    f"{other[0].spec['bw'] / 1000:g} kHz), which is running now. Two "
                    f"transmitters on one channel collide. "
                    + (f"Try {alt} MHz, or tick Share the channel to run on it on purpose."
                       if alt else "Tick Share the channel to run on it on purpose."))
        with self.lock:
            live = self.live()
            hit = clashes(spec, live)
            if hit and not spec["share_channel"]:
                j = hit[0]
                alt = free_freq(spec, live)
                raise ValueError(
                    f"{spec['freq_mhz']} MHz at {spec['bw'] / 1000:g} kHz overlaps job {j.id} "
                    f"({j.tx['name']} → {', '.join(j.rx_names)}, {j.spec['freq_mhz']} MHz at "
                    f"{j.spec['bw'] / 1000:g} kHz), which is running now. Two transmitters on "
                    f"one channel collide. "
                    + (f"Try {alt} MHz, or tick Share the channel to run on it on purpose."
                       if alt else "Tick Share the channel to run on it on purpose."))
            job = Job(spec, tx, rxs)
            # Both jobs record the sharing: the running one's receivers hear the new
            # transmitter too, so its scoring changes the same way.
            spec["shared_with"] = []
            for j in hit:
                same = all(j.spec[k] == spec[k] for k in ("sf", "bw", "pow"))
                spec["shared_with"].append({"job": j.id, "tx": j.tx["name"], "same_signature": same})
                j.spec.setdefault("shared_with", []).append(
                    {"job": job.id, "tx": tx["name"], "same_signature": same})
            taken = self.fleet.claim(list(job.pis), job.id)
            if taken:
                raise ValueError(f"busy with another job: {', '.join(taken)}")
            self.jobs[job.id] = job
        threading.Thread(target=run_job, args=(job, self.fleet, self.results_dir, self.builder),
                         daemon=True).start()
        return job

    def join(self, job_id, body, ctx):
        """Add a receiver to a running job. It hears the same broadcast, and is scored on
        the packets sent after it starts listening."""
        job = self.jobs.get(job_id)
        if not job:
            raise LookupError("no such job")
        name = full_name(body.get("rx") or "")
        if not job.live() or job.closing:
            raise ValueError("this job is no longer running")
        if name in job.pis:
            raise ValueError(f"{name} is already in this job")
        if len(job.receivers) >= MAX_RX:
            raise ValueError(f"this job already has {MAX_RX} receivers")
        pis = {p["name"]: p for p in visible_pis(ctx, self.fleet.list())}
        p = pis.get(name)
        if not p:
            raise ValueError("choose an RX Pi from the list")
        swap = role_check(self.fleet, p, "rx")
        if self.fleet.claim([name], job.id):
            raise ValueError(f"{name} is busy with another job")
        with job.lock:
            if job.closing:
                self.fleet.release([name])
                raise ValueError("this job is no longer running")
            job.add_receiver(p, joined=True)
            if swap:
                job.spec["swap"].append(name)
            t = threading.Thread(target=join_receiver, args=(job, self.fleet, p, swap),
                                 daemon=True)
            job.helpers.append(t)
        t.start()
        return job

    def repair(self, name):
        """Try the restore again, after someone has pressed the board's button."""
        rec = self.fleet.repairs.get(name)
        pi = next((p for p in self.fleet.tailnet() if p["name"] == name), None)
        if not rec or not pi:
            raise ValueError(f"{name} is not waiting for repair")
        if self.fleet.claim([name], "repair"):
            raise ValueError(f"{name} is busy")
        try:
            home, saved, log = FLASHABLE[name][1], rec["saved"], []
            try:
                self.fleet.flash(pi, home, log)
                if saved.get("role") == home:
                    self.fleet.apply(pi, saved, log)
            except Exception as e:                            # noqa: BLE001
                raise ValueError(f"{name} is still not responding: {e}")
            self.fleet.clear_repair(name)
            self.fleet.cache_t = 0.0
        finally:
            self.fleet.release([name])


class _Foreign:
    """Another group's running job, as clashes() and free_freq() need it."""
    def __init__(self, d):
        self.spec = {"freq_mhz": float(d["freq_mhz"]), "bw": int(d["bw"])}


def make_handler(gw):
    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *a):
            pass

        def send(self, code, body, ctype="application/json", extra=None):
            data = body if isinstance(body, bytes) else (
                json.dumps(body).encode() if ctype == "application/json" else body.encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        def ctx(self):
            return {"client": self.client_address[0]}

        def do_GET(self):
            u = urlparse(self.path)
            q = parse_qs(u.query)
            if u.path == "/":
                with open(PAGE_PATH, encoding="utf-8") as f:   # re-read: edits need no restart
                    return self.send(200, f.read(), "text/html")
            if u.path == "/api/pis":
                pis = visible_pis(self.ctx(), gw.fleet.list(refresh="refresh" in q))
                return self.send(200, {"pis": pis, "limits": LIMITS, "bws": BWS})
            if u.path == "/api/source":
                try:
                    if not gw.builder:
                        raise ValueError("this gateway has no firmware source (--firmware)")
                    return self.send(200, gw.builder.source((q.get("role") or [""])[0]))
                except (OSError, ValueError) as e:
                    return self.send(400, {"error": str(e)})
            if u.path == "/api/airtime":
                try:
                    a = airtime_ms(int(q["sf"][0]), int(q["bw"][0]), int(q["cr"][0]),
                                   int(q["size"][0]))
                    return self.send(200, {"airtime_ms": round(a, 1)})
                except (KeyError, ValueError, ZeroDivisionError):
                    return self.send(400, {"error": "sf, bw, cr, size required"})
            if u.path == "/api/jobs":
                js = sorted(gw.jobs.values(), key=lambda j: -j.created)
                return self.send(200, {"jobs": [j.view(full=False) for j in js]})
            m = re.match(r"^/api/jobs/([\w-]+)(/download)?$", u.path)
            if m and m.group(1) in gw.jobs:
                j = gw.jobs[m.group(1)]
                if "brief" in q:
                    return self.send(200, j.brief())
                if m.group(2):
                    return self.send(200, json.dumps(j.view(), indent=1), "application/json",
                                     {"Content-Disposition": f'attachment; filename="lora-job-{j.id}.json"'})
                since = {}
                for part in (q.get("since") or [""])[0].split(","):
                    if ":" in part:
                        n, _, k = part.rpartition(":")
                        if k.isdigit():
                            since[n] = int(k)
                return self.send(200, j.view(since=since))
            return self.send(404, {"error": "not found"})

        def do_POST(self):
            m = re.match(r"^/api/jobs/([\w-]+)/receivers$", urlparse(self.path).path)
            if m:
                try:
                    n = int(self.headers.get("Content-Length", 0))
                    b = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
                    j = gw.join(m.group(1), b, self.ctx())
                    return self.send(200, {"id": j.id, "rx": j.rx_names})
                except LookupError as e:
                    return self.send(404, {"error": str(e)})
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            m = re.match(r"^/api/jobs/([\w-]+)/stop$", urlparse(self.path).path)
            if m:
                j = gw.jobs.get(m.group(1))
                if not j:
                    return self.send(404, {"error": "no such job"})
                j.stop()
                return self.send(200, {"id": j.id, "stop_requested": True})
            path = urlparse(self.path).path
            m = re.match(r"^/api/pis/([\w-]+)/repair$", path)
            if m:
                try:
                    gw.repair(m.group(1))
                    return self.send(200, {"repaired": m.group(1)})
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            if path == "/api/compile":
                try:
                    if not gw.builder:
                        raise ValueError("this gateway cannot compile (--firmware)")
                    n = int(self.headers.get("Content-Length", 0))
                    if n > MAX_COMPILE_BODY:
                        raise ValueError("the sketch is too large")
                    b = json.loads(self.rfile.read(n) or b"{}")
                    return self.send(200, gw.builder.compile(b.get("role"), b.get("mcu"), b.get("files"),
                                                             self.client_address[0]))
                except ValueError as e:
                    return self.send(400, {"error": str(e)})
            if path != "/api/jobs":
                return self.send(404, {"error": "not found"})
            try:
                n = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(min(n, 10000)) or b"{}")
                job = gw.submit(body, self.ctx())
                return self.send(200, {"id": job.id, "spec": job.spec})
            except ValueError as e:
                return self.send(400, {"error": str(e)})
    return H


PAGE_PATH = os.path.join(HERE, "page.html")
MAX_COMPILE_BODY = 8 * 1024 * 1024


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=None,
                    help="address to bind (default: this machine's Tailscale IPv4, so the page "
                         "is reachable only over the tailnet, not the LAN)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--ssh-key", default=None, help="private key for the Pis (default: ssh's own)")
    ap.add_argument("--pis", default=None,
                    help="comma-separated Pis this gateway may use, e.g. raspberrypi-07,raspberrypi-08 "
                         "(default: every Pi in the tailnet). Others are listed, never touched.")
    ap.add_argument("--firmware", default=None,
                    help="the LoRa_Sensing firmware_backup folder; enables role swaps on the "
                         "boards in FLASHABLE. Absent = each board keeps its fixed role.")
    ap.add_argument("--results", default=os.path.expanduser("~/lora-gateway/results"))
    ap.add_argument("--hide-others", action="store_true",
                    help="list only the --pis Pis (a group gateway started by broker.py)")
    ap.add_argument("--peers", default=None,
                    help="URL listing other groups' live channels (set by broker.py)")
    a = ap.parse_args()
    global HIDE_OTHERS
    HIDE_OTHERS = a.hide_others
    host = a.host or subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                                    text=True).stdout.split()[0]
    if not os.path.exists(PAGE_PATH):
        raise SystemExit(f"missing {PAGE_PATH}")
    enabled = [x.strip() for x in a.pis.split(",") if x.strip()] if a.pis else None
    builder = (Builder(os.path.join(a.firmware, "source"), os.path.join(a.results, "builds"))
               if a.firmware else None)
    fleet = Fleet(ssh_key=a.ssh_key, enabled=enabled, firmware_dir=a.firmware, state_dir=a.results)
    gw = Gateway(fleet, a.results, builder, peers_url=a.peers)
    srv = ThreadingHTTPServer((host, a.port), make_handler(gw))
    print(f"[gateway] http://{host}:{a.port}/   results -> {a.results}", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
