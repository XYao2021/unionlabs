#!/usr/bin/env python3
"""
phy_link.py — the uniform algorithm <-> PHY abstraction layer.

A user drops an algorithm into  algorithms/<name>/app.py  as a subclass of SdrApp.
The framework grabs the algorithm's OUTPUT at the transmitter, sends it over the
PHY, and hands the RECEIVED message back to the algorithm's INPUT — a synchronous
request/response round-trip. The algorithm never touches the radio.

THE CONTRACT (what an uploaded algorithm implements)
----------------------------------------------------
    class App(SdrApp):
        spec = PayloadSpec("float32", (N,))     # declare output shape + type
        def produce(self) -> np.ndarray | None  # the thing to transmit (None = done)
        def consume(self, msg: np.ndarray)      # the received array, fed back in
        def on_result(self, ack: bool)          # optional: delivered/collision (RL reward)

    self.role is "tx" or "rx" (set by the runner) — branch on it if
    the two ends behave differently (e.g. FL client vs server).

ROUND-TRIP (one step)
    tx:  x = produce() -> [PHY] -> rx.consume(x)
                                          y = rx.produce()
                consume(y) <- [PHY] <-    -----------------------
                on_result(ack)

TRANSPORT BACKENDS
    ideal  : lossless, in-process           (logic check)
    pyphy  : real modem + AWGN, in-process  (radio-free; corrupts payloads)
    radio  : the USRP link (source_arq/sink) + TCP reply   (two hosts)

This generalises the CLIP app's phy_port.py so it is not app-specific.
"""
import os, sys, struct
import numpy as np


def _csi_window(label, extra=""):
    """Per-round channel state in the user view (union/console.py): label None starts a
    new averaging window, a label prints the average since the last start."""
    try:
        import console
    except ImportError:
        return
    if label is None:
        console.window_reset()
    else:
        console.window(label, extra)


# ══════════════════════════════════════════════════════════════════════════════
#  The contract
# ══════════════════════════════════════════════════════════════════════════════

class PayloadSpec:
    """An algorithm DECLARES its output type + shape. shape=None => any length."""
    def __init__(self, dtype="float32", shape=None):
        self.dtype, self.shape = dtype, (tuple(shape) if shape is not None else None)

    def check(self, arr):
        a = np.asarray(arr)
        if str(a.dtype) != self.dtype:
            a = a.astype(self.dtype)
        if self.shape is not None and a.shape != self.shape:
            raise ValueError(f"payload shape {a.shape} != declared {self.shape}")
        return a

    def __repr__(self):
        return f"PayloadSpec(dtype={self.dtype!r}, shape={self.shape})"


class SdrApp:
    """Base class every uploaded algorithm subclasses."""
    spec = PayloadSpec("float32", None)

    def __init__(self, role="tx", **kw):
        self.role = role

    def produce(self):                      # -> np.ndarray | None
        raise NotImplementedError("your App must implement produce()")

    def consume(self, msg):                 # msg: np.ndarray
        pass

    def on_result(self, ack):               # optional (control/RL apps)
        pass


def adapt(obj, role="tx"):
    """Wrap ANY object into an SdrApp — the object needs NO knowledge of this
    framework. It only has to expose 'what to transmit' and 'what to receive':

        transmit() / produce()   -> np.ndarray | None   (the output to send)
        receive(msg) / consume(msg)                      (the received input)
        spec        (optional)   PayloadSpec or (dtype, shape) tuple
        on_result(ack) (optional)

    So a user drops a plain algorithm and a one-line make(role) binding; the PHY,
    codec, round-trip, and radio are all handled here."""
    if isinstance(obj, SdrApp):
        obj.role = getattr(obj, "role", role)
        return obj
    a = SdrApp(role)
    s = getattr(obj, "spec", None)
    if isinstance(s, PayloadSpec):
        a.spec = s
    elif isinstance(s, (tuple, list)):
        a.spec = PayloadSpec(*s)
    else:
        a.spec = PayloadSpec("float32", None)
    tx = getattr(obj, "transmit", None) or getattr(obj, "produce", None)
    if tx is None:
        raise TypeError("algorithm must expose transmit() (what to transmit)")
    rx = getattr(obj, "receive", None) or getattr(obj, "consume", None) or (lambda m: None)
    res = getattr(obj, "on_result", None) or (lambda ok: None)
    a.role = getattr(obj, "role", role)
    a.produce = lambda: tx()
    a.consume = lambda msg: rx(msg)
    a.on_result = lambda ok: res(ok)
    a._src = obj                                # keep a handle to the raw algorithm object
    return a


# ══════════════════════════════════════════════════════════════════════════════
#  Codec — any numpy array <-> self-describing bytes (dtype + shape header)
# ══════════════════════════════════════════════════════════════════════════════
_MAGIC = b"SDRA"
_DT = {"float32": 0, "float64": 1, "int32": 2, "int16": 3,
       "int8": 4, "uint8": 5, "float16": 6}
_DT_INV = {v: k for k, v in _DT.items()}


class Codec:
    @staticmethod
    def pack(arr):
        a = np.ascontiguousarray(arr)
        if str(a.dtype) not in _DT:
            a = a.astype(np.float32)
        hdr = _MAGIC + struct.pack("<BBB", 1, _DT[str(a.dtype)], a.ndim)
        hdr += b"".join(struct.pack("<I", d) for d in a.shape)
        return hdr + a.tobytes()

    @staticmethod
    def unpack(buf):
        if buf[:4] != _MAGIC:
            raise ValueError("bad SDRA frame magic")
        _, code, ndim = struct.unpack_from("<BBB", buf, 4)
        off = 7
        shape = struct.unpack_from("<" + "I" * ndim, buf, off)
        off += 4 * ndim
        dt = np.dtype(_DT_INV[code])
        n = int(np.prod(shape)) if ndim else 1
        arr = np.frombuffer(buf, dt, count=n, offset=off).reshape(shape).copy()
        return arr


# ══════════════════════════════════════════════════════════════════════════════
#  ARQ schemes — the retransmission policy, named explicitly
# ══════════════════════════════════════════════════════════════════════════════
# Exactly one scheme exists today: stop-and-wait, which is what the C++ PHY implements
# (drivers/usrp/include/ACQ_stop_and_wait.hpp) and what the LoRa driver's framing.py
# does. It is still a NAMED CHOICE rather than an assumption, for two reasons: a run
# records which policy it used, and adding go-back-N or selective-repeat later is an
# entry here plus its implementation, not an edit to every call site.
#
# To add one:
#   1. add its name below;
#   2. implement it in the C++ PHY (a sibling of ACQ_stop_and_wait.hpp) and/or in
#      drivers/lora/python/framing.py;
#   3. a PHY that does not implement it should say so rather than silently
#      falling back — see _check_arq().
ARQ_SCHEMES = ("stop-and-wait",)

# ── NO ACKNOWLEDGEMENT (--ack none) ────────────────────────────────────────────
# The ARQ can also be switched off: the modem's plain tx/rx roles instead of
# source_arq/sink_arq. The source sends every chunk NOACK_DEFAULTS["tx_reps"] times,
# NOACK_DEFAULTS["interval"] ms apart, and never waits for anything; the sink keeps
# what passes CRC, stops as soon as the message is complete, or after rx-idle-timeout
# seconds with no new burst. A chunk lost on every repetition stays lost, so the
# message arrives incomplete and the receiving algorithm gets nothing for that
# exchange (its consume() is not called). Both ends MUST use the same --ack.
#
# Repetition replaces retransmission, so the defaults favour getting through: three
# passes, 200 ms apart. Change them with --usrp-set tx_reps=1 interval=100 and so on.
#
# Timing is the one thing an ACK used to settle for free. Nothing tells the source the
# sink is listening, so the source waits `lead` seconds first (--noack-lead: the
# sink's modem has to start, and UHD takes seconds to open a radio); and nothing
# tells a sink that hears nothing that the source has given up, so a receive that
# never completes is abandoned after `guard` seconds.
NOACK_DEFAULTS = {"tx_reps": 3, "interval": 200, "tx_mode": "burst"}
NOACK_RX = {"stop_on_complete": 1}
_ACK_KEYS = ("ack_transport", "ack_port", "timeout", "max_attempts")


def noack_cfg(cfg):
    """The modem options for a plain tx/rx role: the ARQ's own keys removed, since a
    role that takes no acknowledgement rejects options about one."""
    return {k: v for k, v in cfg.items() if k.replace("-", "_") not in _ACK_KEYS}


def noack_send(sdr, buf, path, lead_s=6.0, **opts):
    """Transmit one message with no acknowledgement (the modem's plain tx role)."""
    import time
    with open(path, "wb") as f:
        f.write(buf)
    if lead_s > 0:
        time.sleep(lead_s)
    s = sdr.SDR(role="tx")
    s.set(**NOACK_DEFAULTS)
    s.set(**noack_cfg(opts))                   # --usrp-set tx_reps / interval win
    s.set(payload_file=path)
    s.run()


def noack_recv(sdr, path, guard_s=120.0, **opts):
    """Receive one message with no acknowledgement (the plain rx role). Returns the
    bytes that passed CRC -- possibly an incomplete message, possibly none."""
    import subprocess
    if os.path.exists(path):
        os.remove(path)
    s = sdr.SDR(role="rx")
    s.set(**NOACK_RX)
    s.set(**noack_cfg(opts))
    s.set(out_file=path)
    p = s.popen()
    try:
        p.wait(timeout=guard_s)
    except subprocess.TimeoutExpired:
        print(f"[link] no-ACK receive: nothing complete after {guard_s:g} s; giving up "
              f"on this message (raise --noack-lead on the sender, or check the link)",
              file=sys.stderr)
        p.terminate()
        try:
            p.wait(timeout=5)
        except subprocess.TimeoutExpired:
            p.kill()
    if not os.path.exists(path):
        return b""
    with open(path, "rb") as f:
        return f.read()


def check_arq(scheme, phy, supported=ARQ_SCHEMES):
    """Fail loudly when a PHY is asked for an ARQ policy it does not implement."""
    s = (scheme or "stop-and-wait").lower()
    if s not in supported:
        raise ValueError(
            f"the {phy} PHY does not implement ARQ scheme {scheme!r}; it supports "
            f"{', '.join(supported)}. Implement it first (see ARQ_SCHEMES in "
            f"union/phy_link.py) rather than falling back silently.")
    return s


# ══════════════════════════════════════════════════════════════════════════════
#  Radio-free channels (bytes -> bytes) for loopback testing
# ══════════════════════════════════════════════════════════════════════════════
class IdealChannel:
    name = "ideal"
    def transfer(self, buf):
        return buf, dict(ber=0.0, crc_ok=True)


class PyphyChannel:
    """Push payload BYTES through the repo's REAL modem (pyphy) with AWGN at a
    target Es/N0. No CRC gate: residual bit errors corrupt the payload — a faithful
    radio-free stand-in for the wireless channel. (Generalised from phy_port.py.)"""
    name = "pyphy"

    def __init__(self, scheme="QPSK", fec="turbo", k=256, snr_db=8.0, soft=True, seed=0,
                 features=False):
        try:
            import pyphy
        except ImportError:
            # build.sh writes the extension next to its source, in
            # drivers/usrp/bindings/, and nothing puts that directory on the
            # path. So a correctly built .so sitting right there did not import,
            # and this told the user to build what they had already built. Look
            # there before concluding anything.
            import glob
            bindings = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "..", "drivers", "usrp", "bindings")
            bindings = os.path.normpath(bindings)
            if bindings not in sys.path:
                sys.path.append(bindings)
            try:
                import pyphy
            except ImportError:
                pass

        if "pyphy" not in sys.modules:
            import glob, sysconfig
            built = [os.path.basename(p) for p in
                     glob.glob(os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                            "..", "drivers", "usrp", "bindings", "*.so"))]
            want = sysconfig.get_config_var("EXT_SUFFIX") or ".so"
            # Say WHICH of the two problems this is: nothing built, or built for a
            # different Python. They have different fixes and the old message
            # only ever gave one of them.
            diagnosis = ("nothing is built here yet"
                         if not built else
                         f"what is built does not match this Python (it wants *{want})")
            raise SystemExit(
                "--channel usrp needs the 'pyphy' extension, which is not importable.\n"
                f"  Your Python:   {sys.version.split()[0]} on {sys.platform}\n"
                f"  Built here:    {', '.join(built) if built else '(none)'}\n"
                f"  Diagnosis:     {diagnosis}\n"
                "\n"
                "pyphy is COMPILED, so it only loads in the Python version and platform it\n"
                "was built for. Build it for yours:\n"
                "    drivers/usrp/bindings/build.sh\n"
                "\n"
                "Or skip it entirely — these need no build and no hardware:\n"
                "    ./run.sh --algo <name>                  # --channel ideal, lossless\n"
                "    ./run.sh --algo <name> --channel lora   # the LoRa PHY\n"
                "Check what does work on this machine with:  ./run.sh selftest")
        self.p = sys.modules["pyphy"]
        self.scheme, self.fec, self.k = scheme, (fec or None), k
        self.snr_db, self.soft = snr_db, soft
        # features=True prints one [PHY-FEAT] line per packet. The numbers are
        # computed either way and returned in the metrics dict, since they cost
        # nothing once the symbols are in hand; the flag only controls printing.
        self.features = bool(features)
        self.rng = np.random.RandomState(seed)
        self.bps = {"BPSK": 1, "QPSK": 2, "8-PSK": 3, "16-QAM": 4, "32-QAM": 5,
                    "64-QAM": 6, "128-QAM": 7, "256-QAM": 8, "512-QAM": 9,
                    "1024-QAM": 10, "DBPSK": 1, "DQPSK": 2}.get(scheme.replace("QAM", "-QAM").replace("--", "-"), 2)

    def transfer(self, buf):
        p = self.p
        bits = np.unpackbits(np.frombuffer(buf, np.uint8)); nbits = bits.size
        tx = p.fec_encode(bits.astype(np.uint8), self.fec, self.k) if self.fec else bits.astype(np.uint8)
        pad = (-tx.size) % self.bps
        if pad:
            tx = np.concatenate([tx, np.zeros(pad, np.uint8)])
        syms = p.modulate(tx, self.scheme).astype(np.complex64)
        es = float(np.mean(np.abs(syms) ** 2)) or 1.0
        sigma = np.sqrt(es / (2.0 * 10 ** (self.snr_db / 10.0)))
        rx = (syms + sigma * (self.rng.randn(syms.size) + 1j * self.rng.randn(syms.size))).astype(np.complex64)
        if self.fec and self.soft:
            llr = p.soft_llr(rx, self.scheme, float(2 * sigma ** 2))
            rbits = p.fec_decode_soft(llr, self.fec, self.k, info_len=nbits)
        else:
            hard = p.demodulate(rx, self.scheme)
            rbits = p.fec_decode(hard.astype(np.uint8), self.fec, self.k, info_len=nbits) if self.fec else hard[:nbits]
        rbits = np.asarray(rbits, np.uint8)[:nbits]
        if rbits.size < nbits:
            rbits = np.concatenate([rbits, np.zeros(nbits - rbits.size, np.uint8)])
        ber = float(np.mean(rbits != bits))
        # ── per-packet PHY features ──
        # The transmitted and received symbols are both in scope here, which no
        # other layer can say, so the honest measurements are free: EVM against the
        # symbols actually sent (not a decision, so a wrong decision cannot flatter
        # it), and the SNR of the noise realisation that was actually drawn --
        # which is NOT snr_db. snr_db is what was REQUESTED; over a short packet the
        # realised value differs, and reporting the request as a measurement is how
        # a simulation knob ends up in a results table.
        err = rx - syms
        n_pow = float(np.mean(np.abs(err) ** 2))
        feat = {
            "ber": ber,
            "crc_ok": (ber == 0),
            "snr_db": self.snr_db,                      # requested
            "snr_measured_db": (10.0 * np.log10(es / n_pow) if n_pow > 0 else None),
            "evm_pct": (100.0 * np.sqrt(n_pow / es) if es > 0 else None),
            "bit_errors": int(np.sum(rbits != bits)),
            "bits": int(nbits),
            "symbols": int(syms.size),
            "scheme": self.scheme,
            "fec": self.fec or "none",
        }
        if self.features:
            s = feat["snr_measured_db"]
            e = feat["evm_pct"]
            print(f"[PHY-FEAT] scheme={feat['scheme']} fec={feat['fec']} "
                  f"syms={feat['symbols']} bits={feat['bits']} "
                  f"snr_req={feat['snr_db']:.1f}dB "
                  f"snr_meas={'n/a' if s is None else f'{s:.2f}dB'} "
                  f"evm={'n/a' if e is None else f'{e:.2f}%'} "
                  f"ber={ber:.3e} errs={feat['bit_errors']} "
                  f"crc={'OK' if feat['crc_ok'] else 'FAIL'}", flush=True)
        return np.packbits(rbits).tobytes()[:len(buf)], feat


def make_channel(kind="ideal", **kw):
    """Pick the PHY the runners carry bytes over. Every backend implements the same
    one-line contract, transfer(buf) -> (bytes_at_the_peer, info), which is why the
    algorithms never learn which radio they are running on.

        ideal  lossless, in-process                       drivers/sim
        pyphy  the repo's real C++ modem + AWGN           drivers/usrp
        lora   the LoRa PHY (SX1276): 255-byte MTU,       drivers/lora
               fragmentation + ARQ, real Semtech airtime
    """
    if kind == "ideal":
        return IdealChannel()
    if kind == "pyphy":
        return PyphyChannel(**kw)
    if kind == "lora":
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "..", "drivers", "lora", "python"))
        import lora_driver
        return lora_driver.LoRaChannel(**kw)
    raise ValueError(f"channel must be ideal|pyphy|lora (got {kind!r})")


# ══════════════════════════════════════════════════════════════════════════════
#  Round-trip drivers
# ══════════════════════════════════════════════════════════════════════════════
def _safe_unpack(buf, spec):
    """unpack + sanity; returns (array or None). None => the frame was destroyed."""
    try:
        a = Codec.unpack(buf)
        if not np.all(np.isfinite(a.astype(np.float64))) or np.max(np.abs(a.astype(np.float64))) > 1e30:
            return None
        return a
    except Exception:
        return None


def run_loopback(tx, rx, channel, steps=10, verbose=True):
    """Radio-free synchronous request/response: both apps in one process, the
    channel between them. One step = tx.produce -> rx.consume ->
    rx.produce (reply) -> tx.consume, plus on_result(delivered)."""
    stats = dict(steps=0, delivered=0, req_ber=[], rep_ber=[])
    for t in range(steps):
        x = tx.produce()
        if x is None:
            break
        stats["steps"] += 1
        # ╔═══════════ PORT TO THE PHY (request leg) ═══════════╗
        # ║ the produced burst is carried by the channel = the  ║
        # ║ modem/radio; i1["crc_ok"] = it decoded at the peer. ║
        req, i1 = channel.transfer(Codec.pack(tx.spec.check(x)))
        # ╚═════════════════════════════════════════════════════╝
        stats["req_ber"].append(i1["ber"])
        msg = _safe_unpack(req, rx.spec)
        if msg is None:                                  # request destroyed
            tx.on_result(False); continue
        rx.consume(msg)
        y = rx.produce()
        if y is None:                                    # rx has no reply (one-way / control app)
            ok = i1["crc_ok"]; stats["delivered"] += int(ok); tx.on_result(ok); continue
        rep, i2 = channel.transfer(Codec.pack(rx.spec.check(y)))     # PORT TO THE PHY (reply leg)
        stats["rep_ber"].append(i2["ber"])
        reply = _safe_unpack(rep, tx.spec)
        ack = i1["crc_ok"] and i2["crc_ok"] and reply is not None
        if reply is not None:
            tx.consume(reply)
        tx.on_result(ack)
        stats["delivered"] += int(ack)
        if verbose:
            print(f"  step {t}: req_ber={i1['ber']:.4f} rep_ber={i2['ber']:.4f} "
                  f"delivered={ack}")
    return stats


# ══════════════════════════════════════════════════════════════════════════════
#  Multi-hop extension: a RELAY is a node that receives AND transmits
# ══════════════════════════════════════════════════════════════════════════════
def run_chain(nodes, channel, steps=10, verbose=True):
    """Radio-free MULTI-HOP round-trip over  nodes = [initiator, relay, ..., responder].

    Every hop is carried by the PHY, so an R-relay chain costs 2*(R+1) transmissions
    per round-trip. A relay is consumed-then-produced on the way OUT and again on the
    way BACK, which is exactly what "receives and transmits" means here: a pass-through
    relay just re-emits whatever it last received, while a relay that returns something
    else from produce() is processing in the middle of the link (re-encoding, partial
    aggregation, compression).

        initiator.produce -> [hop] -> relay -> [hop] -> responder.consume
                                                        responder.produce
        initiator.consume <- [hop] <- relay <- [hop] <-
    """
    ini, relays, res = nodes[0], list(nodes[1:-1]), nodes[-1]
    st = dict(steps=0, delivered=0, hops=0, ber=[], relays=len(relays))

    def hop(payload, src, dst):
        """Carry one payload over the PHY from src to dst -> (msg or None, crc_ok)."""
        out, info = channel.transfer(Codec.pack(src.spec.check(payload)))
        st["ber"].append(info["ber"])
        st["hops"] += 1
        return _safe_unpack(out, dst.spec), info["crc_ok"]

    def leg(payload, src, hops_to):
        """Walk payload through a list of nodes, each consuming then producing."""
        ok = True
        for dst in hops_to:
            msg, crc = hop(payload, src, dst)
            ok = ok and crc
            if msg is None:
                return None, src, False
            dst.consume(msg)
            payload, src = dst.produce(), dst
            if payload is None:
                break
        return payload, src, ok

    for t in range(steps):
        x = ini.produce()
        if x is None:
            break
        st["steps"] += 1
        # ── forward leg: initiator -> relays -> responder ──
        payload, src, ok = leg(x, ini, relays + [res])
        if payload is None:                      # nothing coming back (one-way app, or lost)
            st["delivered"] += int(ok)
            ini.on_result(ok)
            continue
        # ── return leg: responder -> relays -> initiator ──
        payload, src, ok2 = leg(payload, src, relays[::-1])
        ok = ok and ok2
        if payload is not None and ok:
            reply, crc = hop(payload, src, ini)
            ok = ok and crc and reply is not None
            if reply is not None:
                ini.consume(reply)
        else:
            ok = False
        ini.on_result(ok)
        st["delivered"] += int(ok)
        if verbose:
            print(f"  step {t}: {2 * (len(relays) + 1)} hops delivered={ok}")
    return st


# ══════════════════════════════════════════════════════════════════════════════
#  Peer-to-peer extension: N nodes gossip over a graph — NO access point, NO server
# ══════════════════════════════════════════════════════════════════════════════
def gossip_edges(n, topology="ring"):
    """Undirected edges of the peer graph — THE EXPERIMENTER'S CHOICE. One edge == one
    symmetric exchange (each end sends its own payload to the other), so an edge costs
    2 PHY transfers.

    Three settings. The two standard graphs are fixed and need no description, and any
    other graph is given as an explicit edge list:

        ring (default)  0-1-2-...-0     each peer talks to 2 neighbours, n edges
        full            every pair      fastest consensus, most traffic, n(n-1)/2 edges
        custom          "0-1,1-2,2-0"   an explicit edge list — any graph at all, e.g.
                                        a line  0-1,1-2,2-3  or a star  0-1,0-2,0-3
    """
    t = str(topology or "ring").strip().lower()
    if n < 2:
        return []
    if t == "full":
        return [(i, j) for i in range(n) for j in range(i + 1, n)]
    if t == "ring":
        return [(0, 1)] if n == 2 else [(i, (i + 1) % n) for i in range(n)]
    # an explicit edge list: "0-1,1-2,2-0"  (also accepts ':' or whitespace as separators)
    if any(c.isdigit() for c in t):
        edges, seen = [], set()
        for part in t.replace(";", ",").split(","):
            part = part.strip()
            if not part:
                continue
            bits = part.replace(":", "-").split("-")
            if len(bits) != 2:
                raise ValueError(f"bad edge {part!r} in --topology (want e.g. 0-1,1-2)")
            try:
                i, j = int(bits[0]), int(bits[1])
            except ValueError:
                raise ValueError(f"bad edge {part!r} in --topology (want e.g. 0-1,1-2)")
            if not (0 <= i < n and 0 <= j < n):
                raise ValueError(f"edge {part!r} refers to a node outside 0..{n-1}")
            if i == j:
                raise ValueError(f"edge {part!r} is a self-loop")
            key = (min(i, j), max(i, j))
            if key not in seen:                       # ignore a repeated edge
                seen.add(key); edges.append(key)
        if not edges:
            raise ValueError("--topology edge list is empty")
        return edges
    raise ValueError(f"unknown topology {topology!r} — use ring, full, or an explicit "
                     f"edge list like 0-1,1-2,2-0")


def run_gossip(nodes, channel, rounds=10, topology="ring", verbose=True):
    """DECENTRALISED round: N peers, no server and no access point. Every round each
    node produces once (its current payload) and that payload is carried over the PHY
    to each of its graph neighbours; what a node receives is mixed in by the algorithm
    itself on its next produce().

    This is the transfer archetype applied edge-by-edge over a graph — no new PHY verb
    is needed, so the same algorithm runs over the radio by pairing up the nodes.

    Neighbours only: a node never sees the whole network, which is the entire point of
    the decentralised setting (consensus has to emerge from local exchanges)."""
    n = len(nodes)
    edges = gossip_edges(n, topology)
    st = dict(rounds=0, exchanges=0, delivered=0, lost=0, hops=0, ber=[],
              topology=topology, nodes=n, edges=len(edges))
    for t in range(rounds):
        payloads = [nd.produce() for nd in nodes]        # each peer mixes, trains, emits
        if any(p is None for p in payloads):
            break
        st["rounds"] += 1
        for (i, j) in edges:
            for a, b in ((i, j), (j, i)):                # symmetric: both directions
                # ╔══════════════════ PORT TO THE PHY ══════════════════╗
                out, info = channel.transfer(Codec.pack(nodes[a].spec.check(payloads[a])))
                # ╚═════════════════════════════════════════════════════╝
                st["ber"].append(info["ber"]); st["hops"] += 1
                msg = _safe_unpack(out, nodes[b].spec)
                ok = bool(info["crc_ok"]) and msg is not None
                st["delivered"] += int(ok); st["lost"] += int(not ok)
                if msg is not None:
                    nodes[b].consume(msg)
                nodes[a].on_result(ok)
            st["exchanges"] += 1
        if verbose:
            print(f"  round {t+1}/{rounds}: {len(edges)} exchanges "
                  f"({2*len(edges)} PHY hops), lost={st['lost']}")
    return st


# ══════════════════════════════════════════════════════════════════════════════
#  Multi-node extension: N agents contend for ONE access point (slotted multi-access)
# ══════════════════════════════════════════════════════════════════════════════
def run_slotted(agents, channel, slots, verbose=True, record_every=0):
    """MULTI-AGENT random access. N agents share one slotted medium + one AP. Each slot every
    agent's produce() returns a burst (transmit) or None (defer). Resolution at the AP:
        0 transmitters -> idle;
        exactly 1      -> that burst is carried by the PHY and ACKed iff it decodes;
        >= 2           -> COLLISION (nobody decodes, no ACK).
    Each agent learns from its own on_result(ack) — it cannot see the collision directly, only
    its own no-ACK, exactly like the real decentralised AP (`ap_multi.py`).

    record_every > 0 -> also return st["traj"], a per-checkpoint trajectory
    (slot, cumulative delivered/collisions/idle, per-agent p_transmit) for plotting."""
    n = len(agents)
    st = dict(slots=0, delivered=0, collisions=0, idle=0)
    traj = []
    for t in range(slots):
        payloads = [a.produce() for a in agents]                 # each agent decides
        txers = [i for i, p in enumerate(payloads) if p is not None]
        acks = [False] * n
        if len(txers) == 0:
            st["idle"] += 1
        elif len(txers) == 1:
            i = txers[0]
            # ╔══════════════════════ PORT TO THE PHY ══════════════════════╗
            # ║ the single winning burst is carried by the modem / radio;   ║
            # ║ crc_ok = it decoded at the access point. (>=2 collide above; ║
            # ║ swap `channel` for the real radio to run it over USRPs.)    ║
            out, info = channel.transfer(Codec.pack(agents[i].spec.check(payloads[i])))
            # ╚═════════════════════════════════════════════════════════════╝
            acks[i] = info["crc_ok"]
            st["delivered"] += int(acks[i])
        else:
            st["collisions"] += 1                                # >=2 overlap -> nothing decodes
        for i, a in enumerate(agents):
            a.on_result(acks[i])                                 # each agent's own reward signal
        st["slots"] += 1
        if record_every and (t + 1) % record_every == 0:
            ptx = [(getattr(a._src, "p_transmit", None) or (lambda: float("nan")))()
                   for a in agents]
            traj.append(dict(slot=t + 1, delivered=st["delivered"],
                             collisions=st["collisions"], idle=st["idle"], p_tx=ptx))
        if verbose and (t + 1) % max(1, slots // 8) == 0:
            print(f"  slot {t+1}/{slots}: throughput={st['delivered']/(t+1):.2f} "
                  f"collision-rate={st['collisions']/(t+1):.2f} idle={st['idle']}")
    if record_every:
        st["traj"] = traj
    return st


# ══════════════════════════════════════════════════════════════════════════════
#  One decentralised node as its OWN PROCESS (its own terminal, or its own computer)
# ══════════════════════════════════════════════════════════════════════════════
class PeerLink:
    """A node of a decentralised network that is BOTH TX AND RX — at different steps.

    NO COORDINATOR. Every node derives the same edge list from (n_nodes, topology), so
    all of them walk the same schedule and the two ends of each edge already agree on
    who transmits first: the node named first in the edge sends, the other receives,
    then they swap. Nodes not on the current edge sit that exchange out. One pass over
    the edge list = one round; the node produces once per round and sends that same
    payload to each of its neighbours.

        node 0 ──── node 1          ./run.sh --algo dl --node 0 --agents 3   (terminal 1)
           \\        /               ./run.sh --algo dl --node 1 --agents 3   (terminal 2)
            node 2                   ./run.sh --algo dl --node 2 --agents 3   (terminal 3)

    link="tcp"       peers talk over TCP/IP — same machine (different terminals) or
                     different computers on a LAN. Node k listens on base_port + k.
    link="wireless"  each exchange is carried by the USRP radio (source_arq / sink_arq),
                     the same ARQ byte-pipe the two-host round-trip uses.
    link="lora"      each exchange is carried by the LoRa radio (drivers/lora),
                     addressed node-to-node — LoRa is a broadcast medium, so every peer
                     hears every exchange and the frame header says who it is for.
    """

    def __init__(self, node_id, n_nodes, topology="ring", peers=None, base_port=5800,
                 peer_ports=None,
                 link="tcp", connect_timeout=120.0, tx_args="", rx_args="", scheme="QPSK",
                 waveform="sc", tx_gain=70, rx_gain=30, rx_subdev="A:0", tx_subdev="A:A",
                 rx_ant="RX2", tx_ant="TX/RX", extra_cfg=None, ack_port=5599, chunk=125,
                 lora_backend="sim", lora_port=None, lora_sf=9, lora_cr=5,
                 lora_bw=125000, lora_power=14, lora_snr_db=0.0, lora_medium=None,
                 lora_timeout=120.0, ack_transport="tcp", noack_lead_s=6.0,
                 noack_guard_s=120.0):
        import socket, struct as _st
        self.no_ack = ack_transport == "none"
        self.noack_lead_s, self.noack_guard_s = float(noack_lead_s), float(noack_guard_s)
        self.socket, self._st = socket, _st
        self.id, self.n = int(node_id), int(n_nodes)
        if not (0 <= self.id < self.n):
            raise ValueError(f"--node {self.id} is outside 0..{self.n - 1} "
                             f"(use --agents to say how many nodes there are)")
        self.edges = gossip_edges(self.n, topology)
        self.neighbours = sorted({(b if a == self.id else a)
                                  for (a, b) in self.edges if self.id in (a, b)})
        self.hosts = list(peers) if peers else ["127.0.0.1"] * self.n
        if peers is None and link == "wireless":
            # the ARQ acknowledgement path is TCP even when the data goes over the air,
            # so every node still has to know where its neighbours actually live
            print("[peer] WARNING: --peer-link wireless without --peers — ARQ acks will be "
                  "sent to 127.0.0.1. Give --peers <host per node> for a real multi-host run.")
        if len(self.hosts) < self.n:
            raise ValueError(f"--peers lists {len(self.hosts)} hosts but there are {self.n} nodes")
        self.base_port, self.link = int(base_port), link
        # Node k LISTENS on base+k, and normally everyone dials that same arithmetic. A
        # published port (a NodePort is whatever the cluster handed out) breaks it, so
        # the ports to dial can be given per node instead.
        self.peer_ports = ([int(p) for p in peer_ports] if peer_ports
                           else [self.base_port + k for k in range(self.n)])
        if len(self.peer_ports) < self.n:
            raise ValueError(f"--peer-ports lists {len(self.peer_ports)} ports but there "
                             f"are {self.n} nodes")
        self.connect_timeout = float(connect_timeout)
        self.lora_timeout = float(lora_timeout)
        self._inbox = {}                       # frames that arrived out of schedule order
        self._srv = None
        if link == "tcp":
            self._srv = socket.socket()
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind(("0.0.0.0", self.base_port + self.id))
            self._srv.listen(max(8, self.n))
        elif link == "lora":
            # the LoRa PHY, addressed node-to-node over the shared medium
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                            "..", "drivers", "lora", "python"))
            import framing as _framing
            from lora_radio import make_radio as _make_radio
            self._framing = _framing
            kw = dict(sf=lora_sf, cr=lora_cr, bw_hz=lora_bw, power_dbm=lora_power)
            if lora_backend == "sim":
                kw.update(medium=lora_medium, snr_db=lora_snr_db)
            elif lora_port:
                kw["port"] = lora_port
            self.radio = _make_radio(lora_backend, **kw)
            self._msg_id = 0
            if lora_backend == "sim" and lora_medium is None:
                # The simulated medium lives inside ONE process, so peers started in
                # separate terminals each get their own private air and never hear each
                # other. Real radios share real air; the sim needs one process.
                print("[peer] WARNING: --peer-link lora with the sim backend — the "
                      "simulated medium is per-process, so separate peer processes "
                      "CANNOT hear each other. Use --lora-backend serial|spi for real "
                      "radios, or run the whole network in one process with "
                      "--role gossip --channel lora.")
        else:
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                            "..", "drivers", "usrp", "python"))
            import sdr, tempfile
            self.sdr, self.tmp = sdr, tempfile.gettempdir()
            self.tx_args, self.rx_args = tx_args, rx_args
            self.tx_gain, self.rx_gain, self.ack_port = tx_gain, rx_gain, ack_port
            self.cfg = dict(scheme=scheme, waveform=waveform, fec=True, rx_freq=915e6,
                            tx_freq=915e6, tx_rate=2e6, rx_rate=2e6, symbol_rate=1e6,
                            rx_ant=rx_ant, tx_ant=tx_ant, rx_subdev=rx_subdev,
                            tx_subdev=tx_subdev, det_mult=3, ack_transport="tcp",
                            ack_port=ack_port, bytes_length=chunk, viz=False)
            self.cfg.update(extra_cfg or {})     # --usrp-set wins over every default
        where = (f" | listening on :{self.base_port + self.id}" if link == "tcp"
                 else f" | radio tx[{tx_args or 'default'}] rx[{rx_args or 'default'}]")
        print(f"[peer] node {self.id}/{self.n} | neighbours {self.neighbours} | "
              f"{len(self.edges)} edges in the round | link={link}{where}")

    # ── TCP transport ────────────────────────────────────────────────────────
    def _recvn(self, sock, n):
        b = b""
        while len(b) < n:
            c = sock.recv(n - len(b))
            if not c:
                raise ConnectionError("peer closed")
            b += c
        return b

    def _send_tcp(self, pid, buf):
        host, port = self.hosts[pid], self.peer_ports[pid]
        import time
        deadline = time.time() + self.connect_timeout
        while True:                                  # the peer's terminal may start later
            try:
                s = self.socket.create_connection((host, port), timeout=5.0)
                break
            except OSError:
                if time.time() > deadline:
                    raise ConnectionError(f"node {pid} at {host}:{port} never came up")
                time.sleep(0.25)
        try:
            s.sendall(self._st.pack(">IH", len(buf), self.id) + buf)
        finally:
            s.close()

    def _recv_tcp(self, pid):
        """Read the next frame FROM pid. A neighbour that runs ahead of the schedule is
        buffered by sender id rather than being mistaken for the one we are waiting on."""
        if self._inbox.get(pid):
            return self._inbox[pid].pop(0)
        while True:
            conn, _ = self._srv.accept()
            try:
                n, src = self._st.unpack(">IH", self._recvn(conn, 6))
                buf = self._recvn(conn, n)
            finally:
                conn.close()
            if src == pid:
                return buf
            self._inbox.setdefault(src, []).append(buf)

    # ── wireless transport (the ARQ byte-pipe, one exchange at a time) ───────
    def _send_wl(self, pid, buf):
        path = os.path.join(self.tmp, f"peer{self.id}_tx.bin")
        if self.no_ack:
            return noack_send(self.sdr, buf, path, self.noack_lead_s, tx_args=self.tx_args,
                              rx_args=self.tx_args, tx_gain=self.tx_gain, **self.cfg)
        open(path, "wb").write(buf)
        self.sdr.source_arq(tx_args=self.tx_args, rx_args=self.tx_args, tx_gain=self.tx_gain,
                            ack_host=self.hosts[pid], max_attempts=50,
                            payload_file=path, **self.cfg).run()

    def _recv_wl(self, pid):
        path = os.path.join(self.tmp, f"peer{self.id}_rx.bin")
        if self.no_ack:
            return noack_recv(self.sdr, path, self.noack_guard_s, rx_args=self.rx_args,
                              tx_args=self.rx_args, rx_gain=self.rx_gain, **self.cfg)
        if os.path.exists(path):
            os.remove(path)
        self.sdr.sink_arq(rx_args=self.rx_args, tx_args=self.rx_args, rx_gain=self.rx_gain,
                          out_file=path, **self.cfg).run()
        return open(path, "rb").read()

    # ── LoRa transport: the driver's fragmentation + ARQ, addressed node-to-node ──
    def _send_lora(self, pid, buf):
        self._msg_id = (self._msg_id + 1) & 0xFF
        self._framing.send_message(self.radio, buf, msg_id=self._msg_id,
                                   src=self.id, dst=pid)

    def _recv_lora(self, pid):
        data, _ = self._framing.recv_message(self.radio, timeout=self.lora_timeout,
                                             me=self.id)
        if data is None:
            raise ConnectionError(f"no LoRa message from node {pid} within "
                                  f"{self.lora_timeout:.0f}s")
        return data

    def _send(self, pid, buf):
        {"tcp": self._send_tcp, "lora": self._send_lora}.get(
            self.link, self._send_wl)(pid, buf)

    def _recv(self, pid):
        return {"tcp": self._recv_tcp, "lora": self._recv_lora}.get(
            self.link, self._recv_wl)(pid)

    # ── one round: produce once, then walk the shared schedule ───────────────
    def step(self, app):
        payload = app.produce()                  # mix in last round's arrivals, train, emit
        if payload is None:
            return False
        buf = Codec.pack(app.spec.check(payload))
        for (a, b) in self.edges:
            if self.id not in (a, b):
                continue                          # not my edge — sit this exchange out
            peer = b if a == self.id else a
            if self.id == a:                      # the node named first speaks first
                self._send(peer, buf)
                got = self._recv(peer)
            else:
                got = self._recv(peer)
                self._send(peer, buf)
            msg = _safe_unpack(got, app.spec)
            if msg is not None:
                app.consume(msg)
            app.on_result(msg is not None)
        return True

    def close(self):
        if self._srv is not None:
            self._srv.close()


# ── two-host radio round-trip: request over the USRP link, reply over TCP ──────
#   (mirrors fl.py's proven --uplink wireless --downlink tcp; needs UHD + two hosts)
class RadioRoundTrip:
    """Initiator: send request over source_arq (wireless), receive reply over TCP.
    Responder: receive request over sink_arq (wireless), send reply over TCP.
    Relay:     BOTH — receive over the air from upstream, re-transmit over the air to
               downstream, then carry the reply back upstream over TCP.
    Wireless is the B210->N210 uplink; the reply goes over TCP so the RX-only N210
    never has to transmit — the exact split fl.py uses.

    A relay node therefore uses rx_args for the radio it listens on and tx_args for the
    radio it forwards with (two radios, or one that does both), serves net_host:net_port
    to the node upstream of it, and reads its own reply from down_host:down_port."""

    def __init__(self, role, tx_args="", rx_args="", ack_host="127.0.0.1", ack_port=5599,
                 net_host="127.0.0.1", net_port=5700, bind_host="0.0.0.0",
                 scheme="QPSK", waveform="sc",
                 tx_gain=70, rx_gain=30, rx_subdev="A:0", tx_subdev="A:A",
                 rx_ant="RX2", tx_ant="TX/RX", extra_cfg=None, chunk=125,
                 down_host=None, down_port=None, freq_hz=915e6,
                 rx_freq_hz=None, tx_freq_hz=None, samp_rate=2e6,
                 symbol_rate=1e6, fec="conv", ack_transport="tcp", ack_timeout_ms=3000,
                 max_attempts=50, arq="stop-and-wait", noack_lead_s=6.0,
                 noack_guard_s=120.0):
        # sdr.py lives in the USRP driver (union/ -> repo -> drivers/usrp/python)
        sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                        "..", "drivers", "usrp", "python"))
        import sdr, socket, struct as _st
        self.sdr, self.socket, self._st = sdr, socket, _st
        self.role = role
        # net_host is WHERE TO DIAL for the reply; bind_host is what the answering end
        # LISTENS on. They were one field, so a node told to serve at its own routable
        # address tried to bind an address a pod does not own (EADDRNOTAVAIL) — and the
        # cross-machine case is the only one where the two differ.
        self.net_host, self.net_port = net_host, net_port
        self.bind_host = bind_host
        # The USRP PHY is assembled from parts WE choose — carrier, sample/symbol rate,
        # modulation, FEC, gains — so every one of them is a parameter here rather than
        # a constant. (They used to be hardcoded, which silently ignored the CLI.)
        #
        # sdr.py splits FEC in two: `fec` turns coding on/off and `fec-type` picks the
        # family. So "" means off, and conv|ldpc|turbo means on with that code. ldpc and
        # turbo are soft-native, so they get soft decision as sdr.py recommends.
        fec_type = (fec or "").strip() or None
        # TWO CARRIERS, not one. An RF acknowledgement comes back on its own
        # frequency -- the radio is full duplex, RF A carries the data out and RF B
        # carries the ACK in -- so a single freq_hz driving both sides cannot express
        # the only ARQ setup that needs no network between the boxes. The source
        # transmits data at one carrier and listens for the ACK at the other; the sink
        # does the mirror image. freq_hz stays the default for both, which is the
        # single-carrier case (TCP ACK, or a plain one-way link) unchanged.
        rx_hz = float(freq_hz if rx_freq_hz is None else rx_freq_hz)
        tx_hz = float(freq_hz if tx_freq_hz is None else tx_freq_hz)
        self.cfg = dict(scheme=scheme, waveform=waveform, fec=bool(fec_type),
                        rx_freq=rx_hz, tx_freq=tx_hz,
                        tx_rate=float(samp_rate), rx_rate=float(samp_rate),
                        symbol_rate=float(symbol_rate), rx_ant=rx_ant, tx_ant=tx_ant,
                        rx_subdev=rx_subdev, tx_subdev=tx_subdev, det_mult=3,
                        ack_transport=ack_transport, ack_port=ack_port,
                        timeout=int(ack_timeout_ms), bytes_length=chunk, viz=False)
        self.cfg.update(extra_cfg or {})         # --usrp-set wins over every default
        # The C++ PHY implements stop-and-wait (ACQ_stop_and_wait.hpp) and nothing else
        # yet, so anything else is refused rather than quietly downgraded. What IS
        # pluggable today is where the acknowledgement travels: tcp (a socket, no reverse
        # RF) or rf (a second RF path, RF B, needs full duplex).
        self.arq = check_arq(arq, "usrp")
        self.max_attempts = int(max_attempts)
        # --ack none: plain tx/rx roles, no ARQ (see NOACK_DEFAULTS)
        self.no_ack = ack_transport == "none"
        self.noack_lead_s, self.noack_guard_s = float(noack_lead_s), float(noack_guard_s)
        if fec_type:
            self.cfg["fec_type"] = fec_type
            if fec_type in ("ldpc", "turbo"):
                self.cfg["fec_soft"] = True
        self.tx_args, self.rx_args = tx_args, rx_args
        self.ack_host, self.tx_gain, self.rx_gain = ack_host, tx_gain, rx_gain
        # the next hop downstream (relay only): where this node reads its reply from
        self.down_host = down_host or net_host
        self.down_port = int(down_port) if down_port else net_port + 1
        import tempfile
        self.tmp = tempfile.gettempdir()

    def _wl_send(self, buf):                    # wireless uplink (source_arq)
        # per process: two nodes on one host (two clients of one star) must not share it
        path = os.path.join(self.tmp, f"phylink_tx_{os.getpid()}.bin")
        if self.no_ack:
            return noack_send(self.sdr, buf, path, self.noack_lead_s, tx_args=self.tx_args,
                              rx_args=self.tx_args, tx_gain=self.tx_gain, **self.cfg)
        open(path, "wb").write(buf)
        self.sdr.source_arq(tx_args=self.tx_args, rx_args=self.tx_args, tx_gain=self.tx_gain,
                            ack_host=self.ack_host, max_attempts=self.max_attempts,
                            payload_file=path, **self.cfg).run()

    def _wl_recv(self):                         # wireless uplink (sink_arq)
        path = os.path.join(self.tmp, f"phylink_rx_{os.getpid()}.bin")
        if self.no_ack:
            return noack_recv(self.sdr, path, self.noack_guard_s, rx_args=self.rx_args,
                              tx_args=self.rx_args, rx_gain=self.rx_gain, **self.cfg)
        if os.path.exists(path): os.remove(path)
        self.sdr.sink_arq(rx_args=self.rx_args, tx_args=self.rx_args, rx_gain=self.rx_gain,
                          out_file=path, **self.cfg).run()
        return open(path, "rb").read()

    def _tcp_frame(self, sock, buf):
        sock.sendall(self._st.pack(">I", len(buf)) + buf)

    def _tcp_read(self, sock):
        n = self._st.unpack(">I", self._recvn(sock, 4))[0]; return self._recvn(sock, n)

    def _recvn(self, sock, n):
        b = b""
        while len(b) < n:
            c = sock.recv(n - len(b));  b += c
            if not c: raise ConnectionError("peer closed")
        return b

    def _tcp_connect(self, host, port):
        """The downstream node binds its port only AFTER it decodes our burst, so retry.
        Without an ACK that can be much later: an incomplete message is only given up
        on after the receiver's idle timeout, or its guard."""
        import time
        tries = 50 if not self.no_ack else int(self.noack_guard_s / 0.2) + 50
        for _ in range(tries):
            try:
                return self.socket.create_connection((host, port), timeout=2.0)
            except OSError:
                time.sleep(0.2)
        raise ConnectionError(f"reply server {host}:{port} never came up")

    def _tcp_serve_once(self, buf):
        """Hand one framed payload to whoever connects upstream, then close."""
        srv = self.socket.socket()
        srv.setsockopt(self.socket.SOL_SOCKET, self.socket.SO_REUSEADDR, 1)
        srv.bind((self.bind_host, self.net_port)); srv.listen(1)
        conn, _ = srv.accept()
        try:
            self._tcp_frame(conn, buf)
        finally:
            conn.close(); srv.close()

    def _pack(self, app, y):
        return Codec.pack(app.spec.check(y if y is not None else np.zeros(1, np.float32)))

    # request/response per step. `app` supplies produce/consume; role decides order.
    def step(self, app):
        if self.role == "tx":                    # client: send req, TCP-recv reply
            x = app.produce()
            if x is None: return False
            self._wl_send(Codec.pack(app.spec.check(x)))
            s = self._tcp_connect(self.net_host, self.net_port)
            try:
                reply = _safe_unpack(self._tcp_read(s), app.spec)
                if reply is not None:
                    app.consume(reply)
                app.on_result(reply is not None)
            finally:
                s.close()
            return True

        if self.role == "relay":
            # ── RECEIVE from upstream over the air, then TRANSMIT downstream over the
            #    air; carry the downstream reply back upstream over TCP. consume/produce
            #    are called once per direction, so a pass-through relay re-emits what it
            #    got and a processing relay can transform each leg. ──
            msg = _safe_unpack(self._wl_recv(), app.spec)          # <- upstream, wireless
            if msg is not None:
                app.consume(msg)
            self._wl_send(self._pack(app, app.produce()))          # -> downstream, wireless
            s = self._tcp_connect(self.down_host, self.down_port)  # <- downstream reply, TCP
            try:
                back = _safe_unpack(self._tcp_read(s), app.spec)
            finally:
                s.close()
            if back is not None:
                app.consume(back)
            self._tcp_serve_once(self._pack(app, app.produce()))   # -> upstream reply, TCP
            app.on_result(back is not None)
            return True

        # server: wl-recv req, TCP-send reply
        msg = _safe_unpack(self._wl_recv(), app.spec)
        if msg is not None: app.consume(msg)
        self._tcp_serve_once(self._pack(app, app.produce()))
        return True


class RadioStar:
    """N clients sending to ONE server receiver over the air, taking turns.

    WHY. RadioRoundTrip is a two-node link: the server runs one sink_arq, which accepts
    ONE ARQ acknowledgement socket, and answers one reply per step. With two clients both
    transmitting at once, the second client's source_arq finds the ACK port taken, gives
    up, and never gets on the air; and an FL server would average one model per step.

    HOW. A TCP control socket per client, to the hub, carries the turn-taking and the
    reply; the models themselves still go over the air:

        client k:  produce() -> dial hub, "READY"  ->  wait for "GO"
                   -> source_arq (model over the air)  ->  wait for the global model
        hub:       wait for READY (or goodbye) from every live client, then for each one
                   in turn: start sink_arq, send it GO, receive its model over the air
                   -> consume(model) x N  ->  produce() once  ->  same reply to all N

    Only one client is on the air at a time, so one receiver and one ACK port suffice.
    The order is fixed (client index), and the hub knows who sent each model because it
    granted the turn. A finished client says goodbye (empty frame) like TcpStar's."""

    READY, GO = b"READY", b"GO"

    def __init__(self, radio, role, hub_host="127.0.0.1", hub_port=5700, clients=1,
                 node_id=0, bind_host="0.0.0.0", connect_timeout=180.0,
                 round_timeout=3600.0, turn_lead_s=2.0):
        import socket
        self.socket = socket
        self.radio = radio                      # a RadioRoundTrip: _wl_send / _wl_recv
        self.role = "rx" if role in ("rx", "server", "hub") else "tx"
        self.hub_host, self.hub_port = hub_host, int(hub_port)
        self.clients, self.id = max(1, int(clients)), int(node_id)
        self.connect_timeout, self.round_timeout = float(connect_timeout), float(round_timeout)
        self.turn_lead_s = float(turn_lead_s)
        self._live = set(range(self.clients))
        self._said_done = False
        self._srv = None
        if self.role == "rx":
            self._srv = socket.socket()
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind((bind_host, self.hub_port))
            self._srv.listen(max(8, self.clients))
            self._srv.settimeout(self.round_timeout)
            print(f"[radio-star] hub on {bind_host}:{self.hub_port}: {self.clients} "
                  f"client(s) take turns on the air, reply over TCP")
        else:
            print(f"[radio-star] client {self.id} -> hub {self.hub_host}:{self.hub_port}")

    def __getattr__(self, name):
        # everything about the RADIO (cfg, gains, args, bind_host...) is the wrapped
        # RadioRoundTrip's; only the turn-taking lives here
        radio = self.__dict__.get("radio")
        if radio is None:
            raise AttributeError(name)
        return getattr(radio, name)

    def _connect(self):
        s = _dial(self.hub_host, self.hub_port, self.connect_timeout, "radio-star hub")
        s.settimeout(None)                      # a turn can take minutes: block, no timeout
        return s

    def step(self, app):
        if self.role == "tx":
            x = app.produce()
            s = self._connect()
            try:
                if x is None:
                    _frame_send(s, b"", self.id)
                    self._said_done = True
                    return False
                _frame_send(s, self.READY, self.id)
                _, go = _frame_read(s)
                if go != self.GO:
                    raise ConnectionError(f"radio-star hub answered {go!r}, expected GO")
                self.radio._wl_send(Codec.pack(app.spec.check(x)))
                _, buf = _frame_read(s)
                reply = _safe_unpack(buf, app.spec) if buf else None
                if reply is not None:
                    app.consume(reply)
                app.on_result(reply is not None)
            finally:
                s.close()
            return True

        # ── hub: collect READY from every live client, then give each one a turn ──
        import threading, time
        ready = {}
        while self._live and len(ready) < len(self._live):
            try:
                conn, _ = self._srv.accept()
            except self.socket.timeout:
                raise ConnectionError(f"no client contacted the radio-star hub within "
                                      f"{self.round_timeout:.0f}s ({len(self._live)} expected)")
            conn.settimeout(None)
            try:
                src, buf = _frame_read(conn)
            except (ConnectionError, OSError):
                conn.close()
                continue
            if not buf:
                self._live.discard(src)
                conn.close()
                continue
            ready[src] = conn
        if not ready:
            return False
        got = []
        self._round = getattr(self, "_round", 0) + 1
        for src in sorted(ready):
            conn, box = ready[src], {}

            def _rx():
                try:
                    box["buf"] = self.radio._wl_recv()
                except Exception as e:          # report, and let the round go on
                    box["err"] = e
            t = threading.Thread(target=_rx, daemon=True)
            t.start()
            time.sleep(self.turn_lead_s)        # the sink opens its radio and ACK port
            _csi_window(None)                   # average this client's turn on its own
            print(f"[radio-star] turn: client {src} on the air")
            try:
                _frame_send(conn, self.GO, 0)
            except OSError:
                print(f"[radio-star] client {src} left before its turn")
                continue
            t_go = time.time()
            t.join()
            # uplink time of this client's model: GO -> last chunk received (includes the
            # client opening its radio and every ARQ retry). Machine-readable for plots.
            air = time.time() - t_go
            print(f"[radio-star] AIRTIME round={self._round} client={src} "
                  f"seconds={air:.2f} bytes={len(box.get('buf', b''))}")
            # the user view's per-round channel state of this client's uplink
            _csi_window(f"round {self._round} client {src} uplink", f"; on-air {air:.1f} s")
            if "err" in box:
                print(f"[radio-star] client {src}: receive failed: {box['err']}")
                continue
            got.append((src, box.get("buf", b"")))
        for src, buf in got:
            msg = _safe_unpack(buf, app.spec)
            if msg is not None:
                app.consume(msg)
            else:
                print(f"[radio-star] client {src}: model arrived incomplete, not used")
        y = app.produce()
        out = Codec.pack(app.spec.check(y)) if y is not None else b""
        for conn in ready.values():
            try:
                _frame_send(conn, out, 0)
            except OSError:
                pass
            finally:
                conn.close()
        app.on_result(y is not None)
        return True

    def close(self):
        if self.role == "tx" and not self._said_done:
            try:
                s = self.socket.create_connection((self.hub_host, self.hub_port), timeout=5.0)
                try:
                    _frame_send(s, b"", self.id)
                    self._said_done = True
                finally:
                    s.close()
            except OSError:
                pass
        if self._srv is not None:
            self._srv.close()


# ══════════════════════════════════════════════════════════════════════════════
#  The wire format of every TCP leg — one definition, because a mismatch HANGS
# ══════════════════════════════════════════════════════════════════════════════
#  TcpStar and ChainRelay talk to each other (a relay is a hub's client and a client's
#  hub), and two classes that disagree about a header do not raise — they block forever
#  waiting for bytes the other end already sent differently. So neither writes it itself.
#
#      >IH  payload length, sender index    then that many bytes
#      length 0 == "I am done, do not wait for me again"
def _frame_send(sock, buf, src=0):
    sock.sendall(struct.pack(">IH", len(buf), int(src)) + buf)


def _frame_recvn(sock, n):
    b = b""
    while len(b) < n:
        c = sock.recv(n - len(b))
        if not c:
            raise ConnectionError("peer closed")
        b += c
    return b


def _frame_read(sock):
    """-> (sender index, payload). An empty payload is the sender saying goodbye."""
    n, src = struct.unpack(">IH", _frame_recvn(sock, 6))
    return src, (_frame_recvn(sock, n) if n else b"")


def _dial(host, port, timeout=120.0, what="peer"):
    """The other end may be started a moment later, or a pod may still be scheduling."""
    import socket, time
    deadline = time.time() + float(timeout)
    while True:
        try:
            return socket.create_connection((host, port), timeout=10.0)
        except OSError:
            if time.time() > deadline:
                raise ConnectionError(f"{what} {host}:{port} never came up "
                                      f"({timeout:.0f}s) — start it first")
            time.sleep(0.25)


# ══════════════════════════════════════════════════════════════════════════════
#  The same star, carried by plain TCP/IP — the transport a rig with no antennas has
# ══════════════════════════════════════════════════════════════════════════════
class TcpStar:
    """N clients and one server (the hub), every exchange over TCP/IP.

    WHY THIS EXISTS. RadioRoundTrip is the radio path: the request goes over the air and
    only the reply comes back over TCP, because our N210 is receive-only. A testbed with
    no antenna attached cannot run it at all — and that is the common case, so the same
    experiment has to be runnable with the radio taken out of the loop. This is fl.py's
    `--uplink tcp --downlink tcp` as a phy_link transport, so `--algo fl` reaches it
    through the ordinary role split instead of a second program.

    ONE ROUND = the server collects one payload from EVERY live client, mixes them once
    (the algorithm's produce()), and answers all of them with that same result. That is
    what FedAvg means, and it is why the hub cannot simply be a two-node link repeated:
    a server that produced after each single client would average one model at a time.

        client k:  produce() -> hub  ->  wait  ->  consume(the global model)
        server:    consume(model) x N  ->  produce() once  ->  same reply to all N

    A client that has finished (produce() returns None) sends a zero-length frame and
    leaves; the server counts down and stops when the last one has gone, so both ends
    terminate on their own without anyone being told how many rounds the other will do.
    """

    def __init__(self, role, hub_host="127.0.0.1", hub_port=5700, clients=1, node_id=0,
                 bind_host="0.0.0.0", connect_timeout=120.0, round_timeout=600.0):
        import socket, struct as _st
        self.socket, self._st = socket, _st
        self._said_done = False
        self.role = "rx" if role in ("rx", "server", "hub") else "tx"
        self.hub_host, self.hub_port = hub_host, int(hub_port)
        self.clients, self.id = max(1, int(clients)), int(node_id)
        self.connect_timeout, self.round_timeout = float(connect_timeout), float(round_timeout)
        self._live = set(range(self.clients))     # client indices that have not said done
        self._srv = None
        if self.role == "rx":
            self._srv = socket.socket()
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind((bind_host, self.hub_port))
            self._srv.listen(max(8, self.clients))
            self._srv.settimeout(self.round_timeout)
            print(f"[tcp] hub on {bind_host}:{self.hub_port}, waiting for "
                  f"{self.clients} client(s)")
        else:
            print(f"[tcp] client {self.id} -> hub {self.hub_host}:{self.hub_port}")

    # ── framing: the shared wire format above, so a relay and a hub cannot disagree ──
    def _send(self, sock, buf):
        _frame_send(sock, buf, self.id)

    def _read(self, sock):
        return _frame_read(sock)

    def _connect(self):
        return _dial(self.hub_host, self.hub_port, self.connect_timeout, "hub")

    # ── one round ────────────────────────────────────────────────────────────
    def step(self, app):
        if self.role == "tx":
            x = app.produce()
            s = self._connect()
            try:
                if x is None:                       # finished: tell the hub, then leave
                    self._send(s, b"")
                    self._said_done = True
                    return False
                self._send(s, Codec.pack(app.spec.check(x)))
                _, buf = self._read(s)
                reply = _safe_unpack(buf, app.spec) if buf else None
                if reply is not None:
                    app.consume(reply)
                app.on_result(reply is not None)
            finally:
                s.close()
            return True

        # ── the hub: one payload from every live client, then one answer to all ──
        waiting, payloads = [], []
        while self._live and len(waiting) < len(self._live):
            try:
                conn, _ = self._srv.accept()
            except self.socket.timeout:
                raise ConnectionError(
                    f"no client contacted the hub within {self.round_timeout:.0f}s "
                    f"({len(self._live)} still expected)")
            try:
                src, buf = self._read(conn)
            except (ConnectionError, OSError):
                conn.close()
                continue
            if not buf:                              # that client is done for good
                self._live.discard(src)
                conn.close()
                continue
            waiting.append(conn)
            payloads.append((src, buf))
        if not payloads:
            return False                             # every client has finished
        for src, buf in payloads:
            msg = _safe_unpack(buf, app.spec)
            if msg is not None:
                app.consume(msg)
        y = app.produce()
        out = Codec.pack(app.spec.check(y)) if y is not None else b""
        for conn in waiting:
            try:
                self._send(conn, out)
            except OSError:
                pass
            finally:
                conn.close()
        app.on_result(y is not None)
        return y is not None

    def close(self):
        """A client that stops because it ran out of --steps has not told the hub, which
        would then wait for a round that is never coming. Saying goodbye is part of
        shutting down, not something the round loop can be relied on to reach."""
        if self.role == "tx" and not self._said_done:
            try:
                s = self.socket.create_connection((self.hub_host, self.hub_port),
                                                  timeout=5.0)
                try:
                    self._send(s, b"")
                    self._said_done = True
                finally:
                    s.close()
            except OSError:
                pass                                 # the hub is already gone: fine
        if self._srv is not None:
            self._srv.close()


# ══════════════════════════════════════════════════════════════════════════════
#  A middle node whose two hops use DIFFERENT media
# ══════════════════════════════════════════════════════════════════════════════
class ChainRelay:
    """One relay, two hops, each carried however the experiment says:

        n1 ──wireless──> n2 ──tcp──> n3        upstream RF, downstream Ethernet
        n1 ──tcp───────> n2 ──wireless──> n3   and the other way round

    WHY THIS EXISTS. RadioRoundTrip's relay re-transmits downstream over the air, full
    stop — it was written for the all-RF chain. A file that says the second hop is TCP
    was therefore read, resolved, and then ignored: the run demanded a transmitter the
    node did not have. This class is what makes the medium a PROPERTY OF EACH HOP.

    It matters on our rig specifically. With one B210 and one RX-only N210 there is
    exactly one RF path, B210 -> N210 — so the N210 node can only ever be a receiver,
    and anything further down the chain has to be reached over TCP/IP. That is the
    shape this makes runnable.

    Each leg speaks whatever its NEIGHBOUR speaks, which is why the medium cannot be
    chosen per node:

        upstream wireless   the client transmits over the ARQ byte-pipe; its reply goes
                            back over TCP, the >I frame RadioRoundTrip's tx expects
        upstream tcp        we are that client's hub: >IH frames, this file's format
        downstream wireless we transmit over the ARQ byte-pipe and read the reply over
                            TCP, exactly as RadioRoundTrip's tx does
        downstream tcp      we are the next node's client: >IH frames

    One exchange at a time, in that order, so a half-duplex radio is never asked to do
    two things at once.
    """

    def __init__(self, up_medium="wireless", down_medium="tcp", radio=None,
                 serve_host="0.0.0.0", serve_port=5700, down_host="127.0.0.1",
                 down_port=5701, node_id=0, connect_timeout=120.0, round_timeout=600.0):
        import socket
        self.socket = socket
        self.up, self.down = str(up_medium).lower(), str(down_medium).lower()
        for which, med in (("upstream", self.up), ("downstream", self.down)):
            if med not in ("tcp", "wireless"):
                raise ValueError(f"ChainRelay {which} medium {med!r}: tcp or wireless")
        if "wireless" in (self.up, self.down) and radio is None:
            raise ValueError("ChainRelay: a wireless hop needs the USRP link "
                             "(RadioRoundTrip) to carry it")
        self.radio = radio
        self.down_host, self.down_port = down_host, int(down_port)
        self.id = int(node_id)
        self.connect_timeout, self.round_timeout = float(connect_timeout), float(round_timeout)
        self._said_done = False
        self._srv = None
        if self.up == "tcp":
            self._srv = socket.socket()
            self._srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            self._srv.bind((serve_host, int(serve_port)))
            self._srv.listen(8)
            self._srv.settimeout(self.round_timeout)
        print(f"[relay] upstream {self.up}"
              + (f" (listening on {serve_host}:{serve_port})" if self.up == "tcp" else "")
              + f" | downstream {self.down} -> {self.down_host}:{self.down_port}")

    def _pack(self, app, y):
        return Codec.pack(app.spec.check(y if y is not None else np.zeros(1, np.float32)))

    # ── one round: take from upstream, forward downstream, carry the reply back ──
    def step(self, app):
        conn = None
        if self.up == "wireless":
            buf = self.radio._wl_recv()
        else:
            try:
                conn, _ = self._srv.accept()
            except self.socket.timeout:
                raise ConnectionError(f"no upstream node contacted this relay within "
                                      f"{self.round_timeout:.0f}s")
            _, buf = _frame_read(conn)
            if not buf:                       # upstream is finished, and so are we
                conn.close()
                return False
        msg = _safe_unpack(buf, app.spec)
        if msg is not None:
            app.consume(msg)

        out = self._pack(app, app.produce())
        if self.down == "wireless":
            self.radio._wl_send(out)
            s = self.radio._tcp_connect(self.down_host, self.down_port)
            try:
                back = _safe_unpack(self.radio._tcp_read(s), app.spec)
            finally:
                s.close()
        else:
            s = _dial(self.down_host, self.down_port, self.connect_timeout, "next hop")
            try:
                _frame_send(s, out, self.id)
                _, rb = _frame_read(s)
                back = _safe_unpack(rb, app.spec) if rb else None
            finally:
                s.close()
        if back is not None:
            app.consume(back)

        reply = self._pack(app, app.produce())
        if self.up == "wireless":
            self.radio._tcp_serve_once(reply)          # >I: what a RadioRoundTrip tx reads
        else:
            try:
                _frame_send(conn, reply, self.id)
            finally:
                conn.close()
        app.on_result(back is not None)
        return True

    def close(self):
        """The node downstream is waiting for us the way a hub waits for a client, so
        leaving without a word would hang it until its round timeout."""
        if self.down == "tcp" and not self._said_done:
            try:
                s = self.socket.create_connection((self.down_host, self.down_port),
                                                  timeout=5.0)
                try:
                    _frame_send(s, b"", self.id)
                    self._said_done = True
                finally:
                    s.close()
            except OSError:
                pass
        if self._srv is not None:
            self._srv.close()
