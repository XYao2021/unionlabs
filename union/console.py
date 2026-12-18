#!/usr/bin/env python3
"""console.py — what an experimenter SEES while their algorithm runs. The top layer.

    ./run.sh --algo fl --channel usrp                 # user view (the default)
    ./run.sh --algo fl --channel usrp --view full     # everything, as before

THE USER VIEW shows exactly two things on the terminal:

    1. the ALGORITHM's own output -- whatever its code prints, tagged or not;
    2. the CHANNEL STATE, one line per transfer, in one format for every PHY:
           [channel] usrp  #3    SNR 7.9 dB  EVM 40.2%  CQI 6  BER 0.0e+00  ok
           [channel] lora  #3    SF9  SNR -4.1 dB  RSSI -112 dBm  airtime 0.41 s  retx 1  ok
       and a summary when the run ends.

Everything else -- the platform's own announcements, the modem's per-block log, the
C++ process's stdout -- goes to a private debug log, named on the first line, and is
never lost: the log holds the run exactly as --view full would have printed it.

WHY THE DECISION IS MADE HERE, AND BY SOURCE RATHER THAN BY TAG.
Algorithms tag their prints however they like ([fl], [env], [net], or nothing), so a
tag says nothing about who is speaking. What does is WHICH CODE called print: a line
written from union/ or drivers/ is the platform; a line from an algorithm's folder is
the algorithm. Libraries (numpy, torch, the standard library) are looked through to
the project code that called them, so a torch warning raised by an algorithm's call is
the algorithm's. The drivers stay out of display decisions entirely -- they only report
numbers, through the info dict transfer() already returns -- so a new PHY gets the user
view for free and no driver has to know it exists.

ERRORS ARE NEVER HIDDEN. An uncaught exception always reaches the terminal: in full if
any frame of it is in the algorithm (it is their bug, they need the traceback), as one
line plus the log's path if it is the platform's. sys.exit() messages and the C++
modem's [ERROR] lines are shown too. A view that can hide a failure is worse than a
noisy one.

CQI. No PHY here reports one, so it is DERIVED from the measured SNR with the LTE
CQI table (CQI 1..15 at 10% BLER in AWGN), and only where the SNR is a symbol-level
SNR -- the in-process USRP modem. The real radio's preamble correlation SNR includes
the correlator's processing gain, and LoRa decodes well below 0 dB by despreading, so
mapping either onto an LTE table would print a number that means nothing; those show
no CQI rather than a wrong one.
"""
import atexit
import io
import os
import re
import sys
import sysconfig
import threading
import time
import traceback

HERE = os.path.dirname(os.path.realpath(__file__))
REPO = os.path.dirname(HERE)
THIS = os.path.realpath(__file__)
PLATFORM_DIRS = tuple(os.path.join(REPO, d) + os.sep for d in ("union", "drivers"))
# The PHY layer's own Python: the drivers, and the in-process modem's wrapper (which
# prints the per-packet [PHY-FEAT] line). --phy-log on shows these with the C++ lines.
PHY_DIRS = (os.path.join(REPO, "drivers") + os.sep,)
PHY_FILES = (os.path.join(REPO, "union", "phy_link.py"),)
_LIB_DIRS = tuple(sorted({os.path.realpath(p) + os.sep
                          for k in ("stdlib", "platstdlib", "purelib", "platlib")
                          for p in [sysconfig.get_paths().get(k)] if p}))

VIEWS = ("user", "full")
REPORTS = ("every", "summary", "off")

ACTIVE = None            # the installed Console, or None in the full view


# ───────────────────────────────────────────────────────── who is printing ──
_KIND = {}               # co_filename -> "self" | "lib" | "platform" | "algo"


def _classify(fn):
    k = _KIND.get(fn)
    if k is None:
        if fn.startswith("<"):                       # <frozen ...>, <string>, <stdin>
            k = "lib"
        else:
            rp = os.path.realpath(fn)
            if rp == THIS:
                k = "self"
            elif ("site-packages" + os.sep in rp or "dist-packages" + os.sep in rp
                  or rp.startswith(_LIB_DIRS)):
                k = "lib"
            elif rp.startswith(PHY_DIRS) or rp in PHY_FILES:
                k = "phy"
            elif rp.startswith(PLATFORM_DIRS):
                k = "platform"
            else:
                k = "algo"
        _KIND[fn] = k
    return k


def origin(frame):
    """'phy' | 'platform' | 'algo' | None: the first PROJECT frame on the stack. None means no
    project code is writing -- the interpreter printing a sys.exit() message, say --
    and an unknown speaker is shown, never hidden."""
    while frame is not None:
        k = _classify(frame.f_code.co_filename)
        if k in ("phy", "platform", "algo"):
            return k
        frame = frame.f_back
    return None


# ──────────────────────────────────────────────────────────── channel state ──
# LTE CQI 1..15: the SNR (dB) at which each reaches 10% BLER in AWGN. An indicator
# of how good the channel is in a unit people already read, not a reported CQI.
CQI_SNR_DB = (-6.7, -4.7, -2.3, 0.2, 2.4, 4.3, 5.9, 8.1, 10.3, 11.7, 14.1, 16.3,
              18.7, 21.0, 22.7)


def cqi_from_snr(snr_db):
    if snr_db is None:
        return None
    return sum(1 for t in CQI_SNR_DB if snr_db >= t)


def _num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v


def _mean(xs):
    xs = [x for x in xs if _num(x)]
    return sum(xs) / len(xs) if xs else None


def channel_line(phy, n, info):
    """One transfer as one line. Fields a PHY does not have are left out, never shown
    as zero: a missing RSSI is not an RSSI of 0 dBm."""
    out = [f"[channel] {phy:<5} #{n:<4}"]
    if phy == "usrp":                                  # in-process modem + AWGN
        snr = info.get("snr_measured_db")
        if _num(snr):
            out.append(f"SNR {snr:.1f} dB")
        if _num(info.get("evm_pct")):
            out.append(f"EVM {info['evm_pct']:.1f}%")
        c = cqi_from_snr(snr if _num(snr) else None)
        if c is not None:
            out.append(f"CQI {c}")
        if _num(info.get("ber")):
            out.append(f"BER {info['ber']:.1e}")
    elif phy == "lora":
        if info.get("sf"):
            out.append(f"SF{info['sf']}")
        if _num(info.get("snr_db")):
            out.append(f"SNR {info['snr_db']:.1f} dB")
        if _num(info.get("rssi_dbm")):
            out.append(f"RSSI {info['rssi_dbm']:.0f} dBm")
        if _num(info.get("airtime_ms")):
            out.append(f"airtime {info['airtime_ms'] / 1000:.2f} s")
        if info.get("retx"):
            out.append(f"retx {info['retx']}")
    elif phy == "radio":                               # the real USRP, two processes
        if info.get("chunk"):
            out.append(f"chunk {info['chunk']}/{info.get('total', '?')}")
        if _num(info.get("snr_est_db")):               # decision-directed, from the EVM
            out.append(f"SNR {info['snr_est_db']:.1f} dB")
        if _num(info.get("evm_pct")):
            out.append(f"EVM {info['evm_pct']:.1f}%")
        if _num(info.get("cfo_hz")):
            out.append(f"CFO {info['cfo_hz']:+.0f} Hz")
        if _num(info.get("peak")):
            out.append(f"peak {info['peak']:.0f}")
        if _num(info.get("preamble_snr_db")):
            out.append(f"preamble SNR {info['preamble_snr_db']:.1f} dB")
        if info.get("attempts"):
            out.append(f"after {info['attempts']} attempt"
                       f"{'s' if info['attempts'] != 1 else ''}")
        if info.get("dup"):
            out.append("(duplicate)")
    else:
        for k, v in info.items():
            if _num(v):
                out.append(f"{k}={v:g}")
    out.append("ok" if info.get("crc_ok", True) else "LOST")
    return "  ".join(out)


# ───────────────────────────────────────── the real radio: read the C++ log ──
# The two-process USRP link runs the C++ modem as a child process; its stdout is the
# only place its link quality is stated. These are the lines it prints for every
# chunk (drivers/usrp/include/synchronization.hpp, ACQ_stop_and_wait.hpp, main.cpp).
RE_CSNR = re.compile(r"\[ACQ\]\s+Correlation SNR = (-?[\d.]+(?:e-?\d+)?) dB")
RE_RX_OK = re.compile(r"\[RX\] chunk (\d+)/(\d+)\s+\[CRC OK, (new|dup)\]")
RE_TX = re.compile(r"\[SOURCE\] TX chunk (\d+)/(\d+)")
RE_ACK = re.compile(r"\[SOURCE\] ACK received for chunk (\d+)\s+\(attempt (\d+)\)")
RE_GAVE_UP = re.compile(r"\[SOURCE\] GAVE UP on chunk (\d+) after (\d+) attempts")
RE_RX_SUM = re.compile(r"\[RX\] bursts=(\d+)\s+CRC-pass=(\d+)\s+CRC-fail\(dropped\)=(\d+)")
# The receiver's per-burst channel state. Printed for EVERY burst it demodulates, in this
# order: peak, CFO, EVM; then a [SINK] line only if the burst passed CRC. So an [EVM]
# with no [SINK] before the next [EVM] is a burst that arrived but did not decode.
RE_PEAK = re.compile(r"\[ACQ\]\s+Peak correlation = (-?[\d.]+(?:[eE][-+]?\d+)?)")
RE_CFO = re.compile(r"\[CFOCorrector\] Estimated CFO = (-?[\d.]+(?:[eE][-+]?\d+)?) Hz")
RE_EVM = re.compile(r"\[EVM\] block=\d+ scheme=\S+ evm=([\d.]+(?:[eE][-+]?\d+)?)% "
                    r"snr_est=(-?[\d.]+(?:[eE][-+]?\d+)?)dB")
RE_SINK_OK = re.compile(r"\[SINK\] Received chunk (\d+)/(\d+)\s.*\[CRC OK\]")
SHOW_NATIVE = re.compile(r"\[ERROR\]|^\s*(Error|ERROR|Fatal|FATAL|terminate called)")

# THE RAW LINK (./run.sh radio --topology): no algorithm runs, so the modem's own
# outcome IS the result -- the message it decoded, whether it is complete, what the
# source sent. Shown only there; under an algorithm these lines describe the platform's
# transport of the algorithm's payload, and the algorithm prints its own result.
RE_RAW_RESULT = re.compile(
    r"\[RX\] all \d+ chunks CRC-verified"        # sink: the message is complete
    r"|\[RX\] WARNING: only \d+/\d+ chunks"        # sink: it is not
    r"|\[RX\] no new bursts for"                   # sink: why it stopped
    r"|\[SOURCE\] Done\. Sent=")                   # source: totals
RE_DECODED_BEGIN = re.compile(r"=+ DECODED MESSAGE =+")
RE_DECODED_END = re.compile(r"^=+\s*$")


class _Router(io.TextIOBase):
    """sys.stdout / sys.stderr in the user view: every write is routed by who made it."""

    def __init__(self, con, err):
        self.con, self.err = con, err

    encoding = "utf-8"
    errors = "replace"

    def writable(self):
        return True

    def write(self, s):
        if s:
            f = sys._getframe(0).f_back
            self.con.route(s, origin(f), self.err)
        return len(s)

    def flush(self):
        pass

    def isatty(self):
        return self.con.tty

    def fileno(self):
        # The descriptor behind it is the capture pipe, so anything handed this
        # (a subprocess's stdout=sys.stdout) lands in the log, like the rest of the
        # platform's plumbing.
        return 2 if self.err else 1


class Console:
    def __init__(self, log_path, report="every", header="", raw_link=False,
                 phy_log=False):
        self.log_path, self.report = log_path, report
        self.raw_link, self.phy_log = raw_link, phy_log
        self._in_decoded = False
        self.lock = threading.Lock()
        self.n = 0
        self.by_phy = {}
        self.stats = dict(ok=0, lost=0, snr=[], rssi=[], cqi=[], airtime_ms=0.0, retx=0,
                          evm=[], cfo=[])
        # snr/peak/cfo: the burst being acquired; pend: a demodulated burst (its EVM
        # seen) whose CRC verdict is still to come
        self._radio = dict(snr=None, total=None, peak=None, cfo=None, pend=None,
                           sink=False)
        self._win_reset()
        self._closed = False
        self._read_n = self._done_n = 0          # bytes the pump has read / finished
        self.log = open(log_path, "ab", buffering=0)
        self._log(f"# {time.strftime('%Y-%m-%d %H:%M:%S')}  {' '.join(sys.argv)}\n")
        sys.stdout.flush()
        sys.stderr.flush()
        # Keep the terminal, then point fd 1 and 2 at a pipe we read: the C++ modem,
        # pyphy's own std::cout and every child process inherit the pipe, so nothing
        # native reaches the screen except through here.
        self.out, self.err = os.dup(1), os.dup(2)
        self.tty = os.isatty(self.out)
        r, w = os.pipe()
        os.dup2(w, 1)
        os.dup2(w, 2)
        os.close(w)
        self._pipe = r
        self._pump_t = threading.Thread(target=self._pump, name="console-pump",
                                        daemon=True)
        self._pump_t.start()
        self._orig = (sys.stdout, sys.stderr, sys.excepthook, threading.excepthook)
        sys.stdout, sys.stderr = _Router(self, False), _Router(self, True)
        sys.excepthook = self._excepthook
        threading.excepthook = lambda a: self._excepthook(a.exc_type, a.exc_value,
                                                          a.exc_traceback)
        atexit.register(self.close)
        if header:
            self.show(header)

    # ── the two destinations ──
    def _log(self, s):
        try:
            self.log.write(s.encode("utf-8", "replace") if isinstance(s, str) else s)
        except (OSError, ValueError):
            pass

    def show(self, s, err=False):
        """To the terminal (and the log, so the log stays the whole record)."""
        if not s.endswith("\n"):
            s += "\n"
        with self.lock:
            self._log(s)
            self._term(s, err)

    def _term(self, s, err=False):
        try:
            os.write(self.err if err else self.out, s.encode("utf-8", "replace"))
        except OSError:
            pass

    def route(self, s, who, err):
        hidden = who == "platform" or (who == "phy" and not self.phy_log)
        if not hidden:
            self._catch_up()
        with self.lock:
            self._log(s)
            if not hidden:                  # the algorithm, unknown, or --phy-log on
                self._term(s, err)

    def _pending(self):
        try:
            import fcntl, struct, termios
            got = fcntl.ioctl(self._pipe, termios.FIONREAD, b"\0\0\0\0")
            return struct.unpack("i", got)[0]
        except (ImportError, OSError):
            return 0

    def _catch_up(self, limit_s=0.2):
        """Let the pump finish what the modem already wrote before the algorithm
        speaks. The C++ process has exited by the time the algorithm sees its payload,
        but its last lines may still sit in the pipe or mid-parse in the pump thread,
        and printing past them puts the algorithm's line above the channel state that
        produced it. Bounded, so a chatty child cannot stall the algorithm."""
        if threading.current_thread() is self._pump_t:
            return
        end = time.monotonic() + limit_s
        while time.monotonic() < end:
            if self._pending() == 0 and self._read_n == self._done_n:
                time.sleep(0.001)                       # a read in flight lands here
                if self._pending() == 0 and self._read_n == self._done_n:
                    return
            time.sleep(0.002)

    # ── native output: log it, read the radio's link quality out of it ──
    def _pump(self):
        buf = b""
        while True:
            try:
                chunk = os.read(self._pipe, 65536)
            except OSError:
                break
            if not chunk:
                break
            self._read_n += len(chunk)
            buf += chunk
            *lines, buf = buf.split(b"\n")
            for ln in lines:
                self._native(ln + b"\n")
            self._done_n += len(chunk)
        if buf:
            self._native(buf)

    def _native(self, raw):
        with self.lock:
            self._log(raw)
        t = raw.decode("utf-8", "replace").rstrip("\n")
        # --phy-log on: EVERY line the C++ PHY prints, whatever its tag ([ACQ], [SYNC],
        # [MODULATION], [DEMODULATION], [AGC], ... over fifty, and growing), so no tag
        # list can fall behind the modem. It is still read for channel state below;
        # the lines that would be shown anyway are then not shown twice.
        shown = self.phy_log
        if shown:
            self._term(t + "\n")
        if SHOW_NATIVE.search(t):
            if not shown:
                self._term(t + "\n", err=True)
            return
        if self.raw_link:
            # the decoded-message block, shown whole: its text can be anything, so it
            # is matched before -- never against -- the patterns below
            if self._in_decoded:
                if not shown:
                    self._term(t + "\n")
                if RE_DECODED_END.search(t):
                    self._in_decoded = False
                return
            if RE_DECODED_BEGIN.search(t):
                self._in_decoded = True
                if not shown:
                    self._term(t.lstrip("\n") + "\n")
                return
            if RE_RAW_RESULT.search(t):
                if not shown:
                    self._term(t + "\n")
                return
        m = RE_PEAK.search(t)
        if m:
            self._radio["peak"] = float(m.group(1))
            return
        m = RE_CFO.search(t)
        if m:
            self._radio["cfo"] = float(m.group(1))
            return
        m = RE_EVM.search(t)
        if m:
            r = self._radio
            if r["pend"] is not None and r["sink"]:   # the previous one never passed CRC
                self.channel_state("radio", dict(crc_ok=False, **self._csi()))
            r["pend"] = {k: v for k, v in (
                ("evm_pct", float(m.group(1))), ("snr_est_db", float(m.group(2))),
                ("cfo_hz", r["cfo"]), ("peak", r["peak"]), ("preamble_snr_db", r["snr"]))
                if v is not None}
            r.update(snr=None, peak=None, cfo=None)
            return
        m = RE_SINK_OK.search(t)
        if m:
            self._radio["sink"] = True
            self.channel_state("radio", dict(
                crc_ok=True, chunk=int(m.group(1)), total=int(m.group(2)), **self._csi()))
            return
        m = RE_CSNR.search(t)
        if m:
            v = float(m.group(1))
            # the brute-force acquisition does not compute it and prints a fixed 0
            self._radio["snr"] = v if v != 0.0 else None
            return
        m = RE_TX.search(t)
        if m:
            self._radio["total"] = int(m.group(2))
            return
        m = RE_RX_OK.search(t)
        if m:
            csi = self._csi()
            self.channel_state("radio", dict(
                crc_ok=True, chunk=int(m.group(1)), total=int(m.group(2)),
                dup=(m.group(3) == "dup"), **csi))
            return
        m = RE_ACK.search(t)
        if m:
            self.channel_state("radio", dict(crc_ok=True, chunk=int(m.group(1)),
                                             total=self._radio["total"],
                                             attempts=int(m.group(2))))
            return
        m = RE_GAVE_UP.search(t)
        if m:
            self.channel_state("radio", dict(crc_ok=False, chunk=int(m.group(1)),
                                             total=self._radio["total"],
                                             attempts=int(m.group(2))))
            return
        m = RE_RX_SUM.search(t)
        if m and int(m.group(3)):
            self.stats["lost"] += int(m.group(3))        # bursts that failed CRC

    def _csi(self):
        """The receiver's channel state for the burst just decided, then cleared."""
        r = self._radio
        if r["pend"] is not None:
            d, r["pend"] = r["pend"], None
            return d
        d = {k: v for k, v in (("cfo_hz", r["cfo"]), ("peak", r["peak"]),
                               ("preamble_snr_db", r["snr"])) if v is not None}
        r.update(snr=None, peak=None, cfo=None)
        return d

    def _win_reset(self):
        self.win = dict(ok=0, lost=0, snr=[], evm=[], cfo=[])

    def window_report(self, label, extra=""):
        """Average channel state over the transfers since the last report (one client's
        turn in one FL round, say), as one line. Shown unless --channel-report off."""
        self._catch_up(1.0)                 # the modem's last lines of this window
        r = self._radio
        if r["pend"] is not None and r["sink"]:   # a last burst that never passed CRC
            self.channel_state("radio", dict(crc_ok=False, **self._csi()))
        with self.lock:
            w = self.win
            self._win_reset()
        n = w["ok"] + w["lost"]
        if self.report == "off" or not n:
            return
        out = [f"[channel] {label}: {n} bursts, {w['ok']} ok, {w['lost']} lost"]
        if w["snr"]:
            out.append(f"SNR mean {_mean(w['snr']):.1f} dB (min {min(w['snr']):.1f}, "
                       f"max {max(w['snr']):.1f})")
        if w["evm"]:
            out.append(f"EVM mean {_mean(w['evm']):.1f}%")
        if w["cfo"]:
            out.append(f"CFO mean {_mean(w['cfo']):+.0f} Hz")
        self.show("; ".join(out) + extra)

    # ── one transfer's channel state, from any PHY ──
    def channel_state(self, phy, info):
        info = info or {}
        with self.lock:
            self.n += 1
            n = self.n
            self.by_phy[phy] = self.by_phy.get(phy, 0) + 1
            s = self.stats
            ok = bool(info.get("crc_ok", True))
            s["ok" if ok else "lost"] += 1
            snr = (info.get("snr_measured_db") if phy == "usrp"
                   else info.get("snr_est_db", info.get("preamble_snr_db")) if phy == "radio"
                   else info.get("snr_db"))
            w = self.win
            w["ok" if ok else "lost"] += 1
            if _num(snr):
                s["snr"].append(snr)
                w["snr"].append(snr)
            for k, key in (("evm", "evm_pct"), ("cfo", "cfo_hz")):
                if _num(info.get(key)):
                    s[k].append(info[key])
                    w[k].append(info[key])
                if phy == "usrp":
                    s["cqi"].append(cqi_from_snr(snr))
            if _num(info.get("rssi_dbm")):
                s["rssi"].append(info["rssi_dbm"])
            if _num(info.get("airtime_ms")):
                s["airtime_ms"] += info["airtime_ms"]
            if _num(info.get("retx")):
                s["retx"] += int(info["retx"])
        if self.report == "every" and phy != "ideal":   # a lossless channel has no state
            self.show(channel_line(phy, n, info))

    def summary(self):
        s = self.stats
        total = s["ok"] + s["lost"]
        if not total:
            return None
        phys = ", ".join(sorted(self.by_phy)) or "?"
        out = [f"[channel] summary over {phys}: {total} transfers, {s['ok']} delivered "
               f"({100.0 * s['ok'] / total:.1f}%)"]
        if s["snr"]:
            out.append(f"SNR mean {_mean(s['snr']):.1f} dB "
                       f"(min {min(s['snr']):.1f}, max {max(s['snr']):.1f})")
        if s["evm"]:
            out.append(f"EVM mean {_mean(s['evm']):.1f}%")
        if s["cfo"]:
            out.append(f"CFO mean {_mean(s['cfo']):+.0f} Hz")
        if s["cqi"]:
            c = sorted(s["cqi"])
            out.append(f"CQI median {c[len(c) // 2]}")
        if s["rssi"]:
            out.append(f"RSSI mean {_mean(s['rssi']):.0f} dBm")
        if s["airtime_ms"]:
            out.append(f"airtime {s['airtime_ms'] / 1000:.2f} s")
        if s["retx"]:
            out.append(f"retransmissions {s['retx']}")
        return "; ".join(out)

    # ── crashes: always visible ──
    def _excepthook(self, et, ev, tb):
        full = "".join(traceback.format_exception(et, ev, tb))
        with self.lock:
            self._log(full)
        if issubclass(et, KeyboardInterrupt):
            self._term("\n[unionlabs] interrupted\n", err=True)
            return
        theirs = any(_classify(f.f_code.co_filename) == "algo"
                     for f, _ in traceback.walk_tb(tb))
        if theirs:
            self._term(full, err=True)
        else:
            last = "".join(traceback.format_exception_only(et, ev)).strip()
            self._term(f"[unionlabs] error: {last}\n"
                       f"[unionlabs] full traceback: {self.log_path}\n", err=True)

    def close(self):
        if self._closed:
            return
        self._closed = True
        sys.stdout, sys.stderr, sys.excepthook, threading.excepthook = self._orig
        try:
            sys.__stdout__.flush()
            sys.__stderr__.flush()
        except (OSError, ValueError, AttributeError):
            pass
        try:                                  # C stdio, which std::cout writes through
            import ctypes
            ctypes.CDLL(None).fflush(None)
        except (OSError, AttributeError, TypeError):
            pass
        # 1 and 2 go to the LOG, not back to the terminal: native code still prints
        # while the interpreter shuts down (a C++ extension's buffered std::cout, a
        # destructor), and that is the modem's output like the rest. Replacing them
        # closes our ends of the pipe, so the pump reads EOF once every child has
        # exited too. The terminal is still ours through self.out / self.err.
        os.dup2(self.log.fileno(), 1)
        os.dup2(self.log.fileno(), 2)
        self._pump_t.join(timeout=3.0)
        if self.report != "off":
            line = self.summary()
            if line:
                self._term(line + "\n")
                self._log(line + "\n")
        self._term(f"[unionlabs] debug log: {self.log_path}\n")
        try:
            self.log.close()
        except OSError:
            pass


# ─────────────────────────────────────────────────────────── entry points ──
def default_view():
    v = os.environ.get("UNION_VIEW", "user").strip().lower()
    return v if v in VIEWS else "user"


def log_dir():
    """Private by default: /workspace is shared between sessions, and a debug log
    carries addresses and serials that the platform keeps out of shared files."""
    for d in (os.environ.get("UNION_LOG_DIR"), os.path.expanduser("~/.unionlabs/logs")):
        if not d:
            continue
        try:
            os.makedirs(d, exist_ok=True)
            if os.access(d, os.W_OK):
                return d
        except OSError:
            continue
    import tempfile
    return tempfile.gettempdir()


def default_phy_log():
    """--phy-log's default: UNION_PHY_LOG=on|off (also 1/0, true/false, yes/no)."""
    v = os.environ.get("UNION_PHY_LOG", "off").strip().lower()
    return "on" if v in ("on", "1", "true", "yes") else "off"


def install(view="user", report="every", algo="run", role="", phy="", raw_link=False,
            phy_log="off"):
    """Start the user view. Returns the Console, or None for the full view (or if the
    terminal cannot be taken over, in which case the run proceeds unfiltered)."""
    global ACTIVE
    if view != "user" or ACTIVE is not None:
        return ACTIVE
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = re.sub(r"[^\w.-]+", "_", "-".join(x for x in (algo, role) if x))
    path = os.path.join(log_dir(), f"{name}-{stamp}-{os.getpid()}.log")
    what = f"{algo}" + (f" ({role})" if role else "") + (f" over {phy}" if phy else "")
    on = phy_log in ("on", True)
    header = (f"[unionlabs] running {what}; "
              + ("PHY (C++) output shown, platform output goes to a debug log"
                 if on else "platform and PHY output go to a debug log")
              + ", named when the run ends ("
              + ("" if on else "--phy-log on shows the PHY lines, ")
              + "--view full shows everything)")
    try:
        ACTIVE = Console(path, report=report, header=header, raw_link=raw_link,
                         phy_log=on)
    except OSError as e:
        print(f"[unionlabs] user view unavailable ({e}); showing everything")
        ACTIVE = None
    return ACTIVE


def report(phy, info):
    """Drivers' numbers enter here. A no-op in the full view."""
    if ACTIVE is not None:
        ACTIVE.channel_state(phy, info)


def result(line):
    """A result the TOP layer has decided the experimenter must see in the user view,
    which no single transfer carries (a MAC layer's collision rate, say). The full
    view already printed the platform's own line, so this adds nothing there."""
    if ACTIVE is not None:
        ACTIVE.show(line)


def window(label, extra=""):
    """Average channel state since the last call, as one line (e.g. per FL round)."""
    if ACTIVE is not None:
        ACTIVE.window_report(label, extra)


def window_reset():
    """Start a new averaging window (e.g. when a client's turn on the air begins)."""
    if ACTIVE is not None:
        ACTIVE._catch_up(0.5)
        with ACTIVE.lock:
            ACTIVE._win_reset()


class _Watched:
    """A channel whose every transfer() also reports its info dict. Everything else is
    passed straight through, so runners and stats() see the channel unchanged."""

    def __init__(self, ch, phy):
        self._ch, self._phy = ch, phy

    def transfer(self, buf):
        out, info = self._ch.transfer(buf)
        report(self._phy, info)
        return out, info

    def __getattr__(self, k):
        return getattr(self._ch, k)


def watch_channel(ch, phy):
    return ch if ACTIVE is None else _Watched(ch, phy)


def watch_link(link, phy):
    """A link that reports through an on_metrics callback (the LoRa link). The USRP
    radio link needs nothing: its numbers are read from the modem's own output."""
    if ACTIVE is not None and hasattr(link, "on_metrics"):
        link.on_metrics = lambda info: report(phy, info)
    return link
