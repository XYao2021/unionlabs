#!/usr/bin/env python3
"""Does the user view show the algorithm and the channel, and nothing else -- and never
hide an error? (union/console.py)

What a run "works" cannot tell you: a platform line leaking onto the terminal, an
algorithm line swallowed into the log, a crash that prints nothing, a channel number
for a PHY that does not measure it. Each is checked here, end to end through run.sh
where it matters, so the path an experimenter actually types is the one tested.
"""
import os
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
sys.path.insert(0, HERE)
import console  # noqa: E402

N = 0
BAD = []


def check(name, cond, detail=""):
    global N
    N += 1
    print(f"  {'ok  ' if cond else 'FAIL'} {name}" + (f"  -- {detail}" if detail and not cond else ""))
    if not cond:
        BAD.append(name)


# ── who is speaking ──────────────────────────────────────────────────────────
check("union/ is the platform", console._classify(os.path.join(REPO, "union", "topology.py")) == "platform")
check("drivers/ is the PHY layer",
      console._classify(os.path.join(REPO, "drivers", "lora", "python", "framing.py")) == "phy")
check("the in-process modem wrapper is the PHY layer",
      console._classify(os.path.join(REPO, "union", "phy_link.py")) == "phy")
check("the rest of union/ is the platform",
      console._classify(os.path.join(REPO, "union", "run_algo.py")) == "platform")
check("an algorithm folder is the algorithm",
      console._classify(os.path.join(REPO, "deploy", "workspace", "algorithms", "fl", "app.py")) == "algo")
check("a /workspace algorithm is the algorithm",
      console._classify("/workspace/experiments/algorithms/x/app.py") == "algo")
check("the standard library is looked through", console._classify(os.__file__) == "lib")
check("<frozen> code is looked through", console._classify("<frozen importlib._bootstrap>") == "lib")
check("no project frame = unknown = shown", console.origin(None) is None)

# ── what a channel line says ────────────────────────────────────────────────
check("CQI table ends", console.cqi_from_snr(-10) == 0 and console.cqi_from_snr(30) == 15)
check("CQI at a threshold", console.cqi_from_snr(5.9) == 7 and console.cqi_from_snr(5.8) == 6)
u = console.channel_line("usrp", 1, dict(snr_measured_db=6.2, snr_db=6.0, evm_pct=49.1, ber=0.0, crc_ok=True))
check("usrp shows the MEASURED SNR, not the requested one", "SNR 6.2 dB" in u, u)
check("usrp derives a CQI", "CQI 7" in u, u)
lo = console.channel_line("lora", 1, dict(snr_db=-4.0, rssi_dbm=-118.0, airtime_ms=470, sf=9, retx=0))
check("lora shows SNR and RSSI", "SNR -4.0 dB" in lo and "RSSI -118 dBm" in lo, lo)
check("lora gets no CQI (it decodes below 0 dB)", "CQI" not in lo, lo)
check("retx 0 is not shown", "retx" not in lo, lo)
r = console.channel_line("radio", 1, dict(preamble_snr_db=18.0, chunk=1, total=2))
check("the real radio gets no CQI (correlation gain)", "CQI" not in r and "preamble SNR 18.0" in r, r)
check("a field a PHY lacks is left out", "RSSI" not in u and "RSSI" not in r)
check("a failed transfer says LOST",
      console.channel_line("usrp", 1, dict(crc_ok=False)).endswith("LOST"))


# ── end to end, through run.sh ──────────────────────────────────────────────
def run(args, algo_dir=None):
    env = dict(os.environ, FL_HIDDEN="8", DL_HIDDEN="8", UNION_LOG_DIR=LOGS)
    env.pop("UNION_VIEW", None)
    env.pop("UNION_PHY_LOG", None)
    if algo_dir:
        env["UNION_ALGO_DIR"] = algo_dir
    p = subprocess.run([os.path.join(REPO, "run.sh")] + args, cwd=REPO, env=env,
                       capture_output=True, text=True, timeout=300)
    return p.returncode, p.stdout, p.stderr


LOGS = tempfile.mkdtemp(prefix="console-test-")
rc, out, err = run(["--algo", "echo", "--steps", "2"])
term = out + err
check("user view: run succeeds", rc == 0, err[-300:])
check("user view: the algorithm's lines are shown", "[echo] reply == 2 x request ? True" in term, term[-300:])
check("user view: no [run_algo] line on the terminal", "[run_algo]" not in term, term)
check("user view: no run.sh command echo", ">> python3" not in term, term)
check("user view: summary and log path", "[channel] summary" in term and "[unionlabs] debug log:" in term, term)
log = [ln.split("debug log:", 1)[1].strip() for ln in term.splitlines() if "debug log:" in ln]
body = open(log[0]).read() if log and os.path.isfile(log[0]) else ""
check("the log holds the platform's lines", "[run_algo] loaded algorithms/echo" in body, log)
check("the log holds the algorithm's lines too", "[echo] reply" in body)

rc, out, err = run(["--algo", "echo", "--steps", "2", "--view", "full"])
check("full view: platform lines are back", "[run_algo] loopback done" in out + err)
check("full view: no user-view header", "[unionlabs] running" not in out + err)

usrp = ["--algo", "echo", "--channel", "usrp", "--snr-db", "8", "--steps", "1"]
rc, out, err = run(usrp)
check("phy-log off (default): no PHY lines", rc == 0 and "[PHY-FEAT]" not in out + err
      and "[TurboCode]" not in out + err, (out + err)[-300:])
rc, out, err = run(usrp + ["--phy-log", "on"])
term = out + err
check("phy-log on: Python PHY lines ([PHY-FEAT]) shown", "[PHY-FEAT]" in term, term[-400:])
check("phy-log on: C++ PHY lines ([TurboCode]) shown", "[TurboCode]" in term, term[-400:])
check("phy-log on: platform lines still hidden", "[run_algo]" not in term, term[-400:])
check("phy-log on: channel lines still shown", "[channel] usrp" in term, term[-400:])
os.environ["UNION_PHY_LOG"] = "on"
check("UNION_PHY_LOG=on is the default it says", console.default_phy_log() == "on")
os.environ.pop("UNION_PHY_LOG")

rc, out, err = run(["--algo", "echo", "--print-plan"])
check("--print-plan is never filtered", rc == 0 and "[unionlabs] running" not in out + err
      and len((out + err).strip()) > 0, (out + err)[-300:])

algos = tempfile.mkdtemp(prefix="console-algos-")
os.makedirs(os.path.join(algos, "boom"))
with open(os.path.join(algos, "boom", "app.py"), "w") as f:
    f.write("import numpy as np\n"
            "class App:\n"
            "    def __init__(self, role='tx', **kw): self.t = 0\n"
            "    def transmit(self):\n"
            "        self.t += 1\n"
            "        print('untagged algorithm line')\n"
            "        if self.t == 2: raise ValueError('boom on step 2')\n"
            "        return np.ones(4, np.float32)\n"
            "    def receive(self, msg): return msg\n"
            "def make(role): return App(role)\n")
rc, out, err = run(["--algo", "boom", "--steps", "3"], algo_dir=algos)
check("an untagged algorithm line is shown", "untagged algorithm line" in out)
check("an algorithm crash exits non-zero", rc != 0)
check("an algorithm crash shows its traceback", "ValueError: boom on step 2" in err
      and "boom/app.py" in err, err[-400:])

rc, out, err = run(["--algo", "no_such_algorithm"])
check("a platform refusal (sys.exit) is shown", rc != 0 and "no algorithm 'no_such_algorithm'" in err,
      err[-300:])

# ── the raw radio link: ./run.sh radio --topology ───────────────────────────
# No radio here, so a stand-in replays the modem's own lines (formats copied from
# drivers/usrp/src/main.cpp and ACQ_stop_and_wait.hpp) through the real path.
FAKE_SINK = r'''#!/bin/bash
echo "[INFO] [UHD] linux; UHD_4.6.0"
for i in 1 2; do
  echo "[ACQ]   Correlation SNR = 1$i.5 dB"
  echo "[PHY-FEAT] scheme=QPSK crc=OK"
  printf '[RX] chunk %d/2  [CRC OK, new]  (%d/2 verified): "part %d "\n' $i $i $i
done
echo "[RX] all 2 chunks CRC-verified — message complete, stopping."
echo "[RX] bursts=2  CRC-pass=2  CRC-fail(dropped)=0"
printf '\n================ DECODED MESSAGE ================\n'
echo "part 1 part 2 "
echo "================================================="
echo "[TurboCode] K=256 n=512"
'''
FAKE_SOURCE = r'''#!/bin/bash
echo "[SOURCE] TX chunk 1/1  attempt=1"
echo "[SOURCE] TIMEOUT on chunk 1 — retransmitting"
echo "[SOURCE] TX chunk 1/1  attempt=2"
echo "[SOURCE] ACK received for chunk 1  (attempt 2)"
echo "[SOURCE] Done. Sent=2  Retransmissions=1  Unacked chunks=0"
echo "[SOURCE]   chunk #1/1 : tried 2 times  ->  ACKed"
'''
FAKE_FAIL = '#!/bin/bash\necho "Error: LookupError: KeyError: No devices found" >&2\nexit 255\n'
DRIVE = ("import sys; sys.path.insert(0, %r)\n"
         "import console, topology_radio as tr\n"
         "con = console.install(view='user', algo='radio', role='node x', phy='x310', "
         "raw_link=True, phy_log=sys.argv[2])\n"
         "sys.exit(tr._run_filtered(con, sys.argv[1], []))\n") % HERE


def raw(script_text, phy_log="off"):
    path = os.path.join(LOGS, "fake-modem.sh")
    with open(path, "w") as f:
        f.write(script_text)
    os.chmod(path, 0o755)
    p = subprocess.run([sys.executable, "-c", DRIVE, path, phy_log], capture_output=True,
                       text=True, timeout=60, env=dict(os.environ, UNION_LOG_DIR=LOGS))
    return p.returncode, p.stdout + p.stderr


rc, term = raw(FAKE_SINK)
check("raw sink: runs", rc == 0, term)
check("raw sink: one channel line per chunk, with the preamble SNR",
      "chunk 1/2  preamble SNR 11.5 dB  ok" in term and "chunk 2/2" in term, term)
check("raw sink: the decoded message is shown", "part 1 part 2" in term
      and "DECODED MESSAGE" in term, term)
check("raw sink: completion is shown", "message complete" in term, term)
check("raw sink: UHD, ACQ and PHY chatter is not",
      not any(x in term for x in ("[UHD]", "[ACQ]", "[PHY-FEAT]", "[TurboCode]",
                                  "[RX] chunk")), term)
log = [ln.split("debug log:", 1)[1].strip() for ln in term.splitlines() if "debug log:" in ln]
body = open(log[0]).read() if log and os.path.isfile(log[0]) else ""
check("raw sink: the log holds every modem line", "[ACQ]   Correlation SNR" in body
      and "[TurboCode]" in body, log)
rc, term = raw(FAKE_SINK, phy_log="on")
check("raw sink, phy-log on: every C++ line, whatever its tag",
      all(x in term for x in ("[UHD]", "[ACQ]   Correlation SNR", "[PHY-FEAT]",
                              "[TurboCode]", "[RX] chunk 1/2")), term)
check("raw sink, phy-log on: the result is not printed twice",
      term.count("message complete") == 1 and term.count("DECODED MESSAGE") == 1, term)
check("raw sink, phy-log on: channel lines still shown", "[channel] radio #1" in term, term)
rc, term = raw(FAKE_SOURCE)
check("raw source: ACK attempts shown, TIMEOUT chatter not",
      "after 2 attempts" in term and "TIMEOUT" not in term, term)
check("raw source: its totals are shown", "[SOURCE] Done. Sent=2" in term, term)
rc, term = raw(FAKE_FAIL)
check("raw link: a modem failure is shown and keeps its exit status",
      rc == 255 and "No devices found" in term and "exited with status 255" in term, term)

rc, out, err = run(["radio", "--topology", "echo-pair-x310", "--node", "rx", "--dry-run"])
check("raw link --dry-run is never filtered", rc == 0 and "sdr_system" in out + err
      and "[unionlabs] running" not in out + err, (out + err)[-300:])

print(f"{N} console paths checked, {len(BAD)} failed")
sys.exit(1 if BAD else 0)
