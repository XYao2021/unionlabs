# How to add your algorithm

You write **one file** — `app.py`. It points `transmit`/`receive` at your code. The framework
carries the bytes over an ideal channel, the USRP modem, or LoRa, and your algorithm never
changes between them.

Your own code needs **no import from this framework and no radio code**. Only `app.py` knows
the framework exists.

---

## The contract

`app.py` must define `make(role)` returning an object with two methods:

```python
def make(role):            # role is "tx" or "rx" — the framework sets it
    return YourObject(role)
```

| Member | Required | What it is |
|---|---|---|
| `transmit()` | **yes** | the numpy array to send. Return `None` when finished — that ends the run. |
| `receive(msg)` | **yes** | called with the received numpy array. Feed it into your algorithm. |
| `spec = (dtype, shape)` | no | declares your output, e.g. `("float32", (16,))`. The wire format is self-describing, so omitting it works. |
| `on_result(ack)` | no | called with `True`/`False` = delivered/lost. This is the reward signal for reinforcement learning. |

That is the whole contract.

---

## Step 1 — Create the folder

The **folder name is the algorithm name**, and it must contain `app.py`:

```
deploy/workspace/algorithms/
└── my_algo/
    └── app.py          ← REQUIRED, exactly this name
```

```bash
./run.sh --algo my_algo      # --algo must match the folder name exactly
./run.sh list                # every algorithm found, and the roles each accepts
```

Run `run.sh` from the repo root.

### Where the framework looks — in this order

1. `$UNION_ALGO_DIR`, if set — develop outside the repo without copying anything in
2. `/workspace/experiments/algorithms` — **the shared folder on a testbed**
3. `<repo>/deploy/workspace/algorithms`

**The first match wins.** On a testbed this matters: your session's
`/workspace/experiments/algorithms/my_algo/` **shadows** the repo copy of the same name. If you
edit the repo copy and the behaviour does not change, you are editing the one that is not being
read. `./run.sh list` shows what actually resolved.

### One file or many? Many.

`app.py` is the only file the framework looks for. Everything else sits beside it and is
imported normally:

```
my_algo/
├── app.py              ← the only required file
├── model.py            ← your code, unchanged
├── mypkg/              ← a sub-package works too
│   ├── __init__.py
│   └── helper.py
└── weights.npz         ← data, checkpoints
```

```python
# app.py
from model import Model              # sibling file
from mypkg.helper import scale       # sub-package
```

**These plain imports work. You do not need `sys.path` juggling.** The loader puts your folder on
`sys.path` before importing `app.py` (`union/run_algo.py:591`). The one exception: if you want to
run `app.py` directly with `python3`, outside `run.sh`, add
`sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))` at the top.

---

## Step 2 — Write `app.py`

### 2A. Inline — start from `deploy/workspace/algorithms/_template/app.py`

```python
import numpy as np

class MyAlgo:
    spec = ("float32", (8,))
    def __init__(self, role):
        self.role = role
    def transmit(self):
        return np.ones(8, np.float32)        # None = finished
    def receive(self, msg):
        print("got", msg)

def make(role):
    return MyAlgo(role)
```

### 2B. Bind code you already have — see `deploy/workspace/algorithms/plain_echo/`

Leave your algorithm untouched in its own file. `app.py` maps its methods onto the contract.

```python
# my_model.py — YOUR algorithm. Knows nothing about radios.
import numpy as np

class MyModel:
    def __init__(self):
        self.buf = [np.array([i, i+1, i+2], np.float32) for i in range(5)]
        self.k = 0
    def next_output(self):                   # produces data
        if self.k >= len(self.buf): return None
        out = self.buf[self.k]; self.k += 1; return out
    def take_input(self, x):                 # consumes data
        print("received:", x)
```

```python
# app.py — the binding
from my_model import MyModel

def make(role):
    model = MyModel()
    class Bind:
        spec = ("float32", (3,))
        def __init__(self): self.role = role
        def transmit(self):
            return model.next_output()       # your output goes on the air
        def receive(self, msg):
            model.take_input(msg)            # the received array goes into your algorithm
    return Bind()
```

Point `transmit`/`receive` at whatever your real method names are. That is the entire binding.

**Build state inside `make()`, never as module-level globals** — in loopback both ends are
constructed from the same module, and globals would make them share state.

If your code needs extra packages, `pip install` them. The binding imports your code as-is.

---

## Step 3 — tx vs rx

Skip this if both ends do the same thing.

Each node is built with a `role`. Branch on it when the ends differ:

```python
def transmit(self):
    if self.role == "rx":
        return np.array([self.last_answer], np.float32)   # rx's reply
    return self.next_request()                            # tx's request

def receive(self, msg):
    if self.role == "rx":
        self.last_answer = model.process(msg)             # rx handles the request
    else:
        model.apply(msg)                                  # tx handles the reply
```

Worked example: `deploy/workspace/algorithms/semcom_umiami/app.py` — `tx` sends an image
embedding, `rx` classifies it and replies the predicted class.

### The four node types

| Role | What it does | Typical use |
|---|---|---|
| `tx` | transmits first, then listens | client / initiator |
| `rx` | listens first, then answers | server / responder |
| `relay` | receives upstream, re-transmits downstream | a middle hop when the ends are out of range |
| `peer` | both, at different steps | gossip / consensus, with `--node K` |

### Your own role names (optional)

Declare the map at module level and experimenters type **your** names:

```python
ROLES = {"client": "tx", "server": "rx", "relay": "relay"}
```

```bash
./run.sh --algo my_algo --role server        # identical to --role rx
```

`make(role)` receives `"server"`, so what is typed and what your code sees always match. Every
value must be one of `tx`, `rx`, `relay`, `peer`. `tx`/`rx` stay valid whether or not you declare
`ROLES`. Examples: `fl/` (`client`/`server`/`relay`), `dl/` (`peer`/`initiator`/`responder`).

### Knowing which node you are (optional)

For runners that build many nodes — useful when each needs its own data shard:

```python
def make(role, index=None, total=None):       # index = which node, total = how many
    return MyAlgo(role, index or 0, total or 1)
```

Plain `make(role)` keeps working. Example: `dl/app.py`, where peer `index` takes shard `index`
of `total`.

---

## Step 4 — Run it

Your algorithm does not change between any of these. Only the flags do.

```bash
# 1. radio-free and lossless — check your logic first
./run.sh --algo my_algo

# 2. through the real C++ modem, with noise
./run.sh --algo my_algo --channel usrp --sim-snr-db 6

# 3. over the LoRa PHY (no hardware — the sim backend is the default)
./run.sh --algo my_algo --channel lora --lora-sf 9

# 4. over real radios, two hosts — START THE RX FIRST
./run.sh --algo my_algo --role rx --radio addr=192.168.20.2
./run.sh --algo my_algo --role tx --radio serial=30CD424 --ack-host <RX_IP>

# 5. a multi-node network: one process while developing, one node per terminal to deploy
./run.sh --algo my_algo --role gossip --agents 6 --topology ring
./run.sh --algo my_algo --node 0 --agents 6
```

`--steps N` sets how many rounds run. `--topology` takes a built-in graph (`ring`, `full`), an
edge list (`0-1,1-2,2-0`), or the name of a topology file — which also says what radio each node
owns and how each link is carried.

`./run.sh --help` lists every option; `BEGINNER_GUIDE.md §3.4` explains each one.

### What you see while it runs

By default the terminal shows **only two things**: whatever **your code** prints, and the
**channel state**, one line per transfer:

```
[unionlabs] running fl (loopback) over usrp; platform and modem output go to a debug log, ...
[channel] usrp  #1     SNR 6.2 dB  EVM 49.1%  CQI 7  BER 0.0e+00  ok
    [fl] round 1: global test-acc=0.3997
[channel] lora  #2     SF9  SNR -4.1 dB  RSSI -124 dBm  airtime 0.47 s  ok
[channel] summary over usrp: 4 transfers, 4 delivered (100.0%); SNR mean 6.1 dB ...; CQI median 7
[unionlabs] debug log: ~/.unionlabs/logs/fl-loopback-20261208-163316-23594.log
```

- **Print however you like.** A line counts as yours because *your file* printed it, not
  because of its tag, so `print("loss", x)` with no tag is shown, and so is a warning a
  library raises from your call. Everything the platform and the modem print goes to the
  debug log named on the last line, which holds the whole run.
- **Errors always show.** A crash in your code prints its full traceback; a platform
  error prints its message and points at the log.
- **Each PHY shows what it measures, and nothing it does not:** the in-process USRP modem
  shows measured SNR, EVM and BER; LoRa shows SNR, RSSI, airtime and retransmissions; real
  USRPs show the preamble SNR per chunk and the ARQ attempts. **CQI** is derived from SNR
  with the LTE table (10% BLER) and only for the USRP modem, whose SNR is per symbol.
- `--phy-log on` adds every line the **PHY layer** prints: the C++ modem's (`[ACQ]`,
  `[SYNC]`, `[MODULATION]`, `[DEMODULATION]`, `[AGC]`, UHD… whatever the tag) and the
  Python PHY drivers' (`[PHY-FEAT]`). Platform lines stay in the log. `UNION_PHY_LOG=on`
  makes it the default.
- `--ack none` (USRP) turns the ARQ off: each chunk is sent 3 times and never
  acknowledged, so a message missing a chunk reaches your algorithm as nothing at all:
  the receiving side's `consume()` is not called for that exchange. `--ack rf|tcp` chooses where the ACK
  travels. `UNION_ACK=none` makes it the default; both ends must agree.
- `--view full` prints everything here, as before (`UNION_VIEW=full` makes that the
  default). `--channel-report summary` keeps only the end-of-run summary; `off` drops
  both. Logs go to `~/.unionlabs/logs/` (`UNION_LOG_DIR` moves them).

---

## Checklist

- [ ] Folder is `<algorithms dir>/<name>/` and `--algo <name>` matches exactly.
- [ ] `app.py` exists and defines `make(role)`.
- [ ] `transmit()` returns a numpy array, or `None` to stop.
- [ ] State is built inside `make()`, not in module-level globals.
- [ ] Declared `ROLES`? Every value is one of `tx`, `rx`, `relay`, `peer`.
- [ ] On a testbed, confirm which copy is being read — `/workspace/experiments/algorithms`
      shadows the repo.
- [ ] Your algorithm contains **no PHY knobs**. A spreading factor or modulation scheme inside
      your algorithm means it has stopped being portable; those belong on the command line.

### Mistakes that cost the most time

**Editing the shadowed copy.** See the search order in Step 1. The symptom is an edit that
changes nothing.

**Module-level globals.** Both loopback ends share them, so the two "nodes" silently become one.

**Adding `sys.path.insert` because an import failed.** It is almost never the cause — the loader
already handles your folder. A failing import is usually a typo in the module name or a missing
`__init__.py` in a sub-package.

---

More detail: the full contract and framework functions are in
`deploy/workspace/algorithms/README.md`; every `run.sh` option is in `BEGINNER_GUIDE.md §3.4`;
the USRP PHY's interface is in `docs/COMMANDS.md` and LoRa's in `drivers/lora/README.md`.
