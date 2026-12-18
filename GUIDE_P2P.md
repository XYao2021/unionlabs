# UnionLabs Platform — Point-to-Point Demo, Topology-Driven

**Radios:** any two USRPs: **X310**, **N210** or **B210**, the same model or mixed.
**Reference rig:** UB-OAI 5G, WINGS Lab, University at Buffalo (testbed id 87), two X310s.

## The flow, in one line

```
uhd_find_devices  ->  prepare.sh  ->  edit the topology  ->  run.sh --topology
```

This is the same ARQ link as the hand-typed `radio.sh` commands, but written into **one
file**. You stop retyping the carrier, gains, connectors and thresholds on each box; you name
the node instead.

| Step | Why it comes here |
|---|---|
| `uhd_find_devices` | Gives each radio's **serial**. The topology names radios by serial, because an address like `192.168.40.2` is a UHD default and means a different radio on every box. |
| `prepare.sh` | Measures the air at the **receiver** (receive-only, nothing transmits) and **writes a topology draft** with the sink side already filled in from the measurement. |
| edit | Fill in the one thing the survey cannot know, the far radio's serial, and choose how the ACK comes back. |
| `run.sh` | Each node reads the same file and runs its own end. |

> Run every command from the repo root, inside the session's noVNC desktop.
> **Always start the receiver first.**

---

## 0. Know your radio

Look up your model here before you start. Every command below has an X310, N210 and B210
version.

| | **X310** | **N210** | **B210** |
|---|---|---|---|
| Attached by | Ethernet (10 GbE) | Ethernet (1 GbE) | **USB 3**, no IP address |
| Name it with | `--args addr=192.168.40.2` | `--args addr=192.168.10.2` | `--args serial=30CD424` (or `--serial 30CD424`) |
| RF channels (`--subdev`) | `A:0` (slot A); `B:0` only if a second daughterboard is fitted | `A:0`, one daughterboard | **two**: RF A = `A:A`, RF B = `A:B` |
| Connectors per channel | TX/RX, RX2 | TX/RX, RX2 | TX/RX, RX2 on **each** of RF A and RF B |
| Default RX gain (`prepare.sh`) | 20 dB | 25 dB | 30 dB |
| Default TX gain (draft / `radio.sh`) | 25 | 25 | 75 (85 saturated a nearby receiver, 50 did not reach it) |
| Second RF path, for the ACK over the air | the **other connector** on the same board: TX/RX ↔ RX2, same `A:0` | the other connector, same `A:0` | the **other channel**: `A:A` ↔ `A:B` |

The connector rule is the same on every model: **transmit leaves TX/RX, receive listens on
RX2.**

> ⚠ **Never transmit into a bare connector.** The reflected power goes back into the
> amplifier. On the WINGS rig, for example, the N210's TX/RX is bare, so that N210 is
> **receive-only**. On B210 `30CD3F7` only RF B (`A:B`) RX2 is cabled. Check
> `docs/COMMANDS.md` §1, "Check the antennas", for your rig. Cabling instead of antennas?
> Put a **30–40 dB attenuator** between them.

**`--band` is the antenna on the radio**, and it cannot be probed:

| `--band` | Range | Typical use |
|---|---|---|
| `vert900` | 824–960 MHz | B210 / N210 with a 900 MHz whip |
| `ism915` | 902–928 MHz | 915 MHz ISM only |
| `vert2450` | 2.4–2.5 GHz | X310 / B210 at 2.4 GHz |
| `vert2450-5g` | 4.9–5.9 GHz | 5 GHz runs (the daughterboard must reach it) |

The N210's and X310's frequency range comes from the **daughterboard** (WBX, SBX, UBX, CBX…),
not the motherboard. Pick a band your board and antenna both cover.

---

## STEP 1 — Find the radios

```bash
uhd_find_devices
```

Write down what you see. Which field identifies each radio depends on the model:

```
SOURCE (transmits the data)   model: ____   addr/serial: ____________   serial: ________
SINK   (receives the data)    model: ____   addr/serial: ____________   serial: ________
```

If a radio doesn't answer, query it directly:

```bash
# X310
uhd_find_devices --args addr=192.168.30.2
uhd_find_devices --args addr=192.168.40.2
# N210
uhd_find_devices --args addr=192.168.10.2
# B210 (USB: by serial, or by type when there is only one)
uhd_find_devices --args serial=30CD424
uhd_find_devices --args type=b200
```

If nothing answers at all, the reservation, the host or the cabling is wrong. Stop here,
because nothing later will work.

- **B210:** check `lsusb` and that it sits on a USB 3 port. A USB 2 port limits the sample rate.
- **N210 / X310:** the host's NIC must be on the radio's subnet, for example
  `192.168.10.1/24` for an N210 at `.10.2`.

---

## STEP 2 — Survey with `prepare.sh` (receive-only, safe with the other radio idle)

Survey **every radio that receives**, on the **same `--subdev` / `--ant` it will receive
on**.

- **TCP ACK:** survey only the **sink**.
- **ACK over RF:** survey **both**. The sink hears the data, and the source hears the ACK on
  its second RF path.

Add `--dry-run` to any command to see the plan and how long it takes without touching the
radio. The times below come from real dry-runs.

### X310

```bash
# plan only (~186 s at vert2450)
./prepare.sh --device x310 --args addr=192.168.40.2 --subdev A:0 --ant RX2 \
             --band vert2450 --dry-run

# the SINK: writes the topology draft you will use
./prepare.sh --device x310 --args addr=192.168.40.2 --subdev A:0 --ant RX2 \
             --band vert2450

# the SOURCE: only for an RF ACK (measures the ACK path, RX2 on the same board)
./prepare.sh --device x310 --args addr=192.168.30.2 --subdev A:0 --ant RX2 \
             --band vert2450
```

### N210

```bash
# plan only (~78 s at ism915)
./prepare.sh --device n210 --args addr=192.168.10.2 --subdev A:0 --ant RX2 \
             --band ism915 --dry-run

# the SINK
./prepare.sh --device n210 --args addr=192.168.10.2 --subdev A:0 --ant RX2 \
             --band ism915

# the SOURCE (RF ACK only). It needs BOTH connectors cabled: TX/RX to send, RX2 to hear the ACK.
# 192.168.11.2 is a placeholder: use the second N210's address from STEP 1
./prepare.sh --device n210 --args addr=192.168.11.2 --subdev A:0 --ant RX2 \
             --band ism915
```

### B210

The B210 has two channels, so say which one is cabled. The examples match the WINGS cabling:
`30CD3F7` receives on RF B, and `30CD424` transmits on RF A.

```bash
# plan only (~298 s at vert900)
./prepare.sh --device b210 --serial 30CD3F7 --subdev A:B --ant RX2 \
             --band vert900 --dry-run

# the SINK: receives the data on RF B RX2
./prepare.sh --device b210 --serial 30CD3F7 --subdev A:B --ant RX2 \
             --band vert900

# the SOURCE (RF ACK only): sends on RF A, so it hears the ACK on RF B RX2
./prepare.sh --device b210 --serial 30CD424 --subdev A:B --ant RX2 \
             --band vert900
```

Surveying a B210 receiver on RF A? Use `--subdev A:A`, which is also the default. The draft
then puts the sink's ACK transmitter on the other channel, `A:B`, by itself.

### Survey every radio on the box at once

```bash
./prepare.sh --all --band-map '30CD424:vert900,192.168.40.2:vert2450-5g'
```

### What to look for

At the end of the sink's survey:

```
[prepare] available frequencies (2400, 2450, ... MHz) saved: ...
[prepare] topology draft: /workspace/experiments/topologies/draft-<SINK_SERIAL>-<time>.jsonc
[prepare]   replace REPLACE_ME_SOURCE_IP (N210/X310) or REPLACE_ME_SOURCE_ID (B210) ..., then:
[prepare]   ./run.sh --algo echo --topology <that file> --node snk
```

- **Use the draft named after the sink's serial.** The source's survey writes a draft too
  (`draft-<SOURCE_SERIAL>-…`), but you don't need it.
- The measurements go to `/workspace/experiments/searching/`. `run.sh` and `radio.sh` read
  them back automatically.
- Lost the draft, or want it again without re-sweeping? Run the command below. It never
  overwrites a draft you have edited unless you add `--force`.

```bash
./prepare.sh --device x310 --args addr=192.168.40.2 --topology-only
./prepare.sh --device n210 --args addr=192.168.10.2 --topology-only
./prepare.sh --device b210 --serial 30CD3F7 --subdev A:B --topology-only
```

---

## STEP 3 — Edit the topology

```bash
./run.sh topologies              # the draft is listed, marked DRAFT
nano /workspace/experiments/topologies/draft-<SINK_SERIAL>-<time>.jsonc
```

The header lists every carrier the survey measured as usable, best first. The body has two
nodes: `src` (tx) and `snk` (rx).

### Must change

| Field | Set it to |
|---|---|
| `src.radio.addr` (N210, X310) | `"REPLACE_ME_SOURCE_IP"` → the **source** radio's IP address from STEP 1 (the `addr:` line of `uhd_find_devices`). N210 and X310 are opened by address: a `serial=` lookup broadcasts on every interface and, with several radios on one host, sometimes finds nothing. The sink's own node is written with its address too, and its serial is noted beside it. A run refuses the file until the blank is real, and names the field. |
| `src.radio.serial` (B210) | `"REPLACE_ME_SOURCE_ID"` → the **source** serial from STEP 1. A B210 is on USB and has no address. |
| `src.radio.device` | **Only for a mixed pair.** The draft copies the sink's model to both nodes. If the source is a different model, change it (`"x310"`, `"n210"` or `"b210"`) and also fix `src.tx.subdev`, `src.tx.gain`, `src.rx.subdev` and `src.rx.gain` from the table in §0. |

### Choose how the link-layer ACK comes back

| `"ack_wireless"` | Meaning |
|---|---|
| `true` | ACK over the air, on each radio's **second RF path**. Needs both surveys, and both radios must be able to transmit **and** receive (both connectors cabled). |
| `false` | ACK over TCP. `snk.host` is what `src` dials (`127.0.0.1` when one machine holds both radios). Only one connector per radio is needed. |

The second RF path is different per model. The draft already writes it:

| | Source: data out / ACK in | Sink: data in / ACK out |
|---|---|---|
| **X310** | `A:0` TX/RX / `A:0` RX2 | `A:0` RX2 / `A:0` TX/RX |
| **N210** | `A:0` TX/RX / `A:0` RX2 | `A:0` RX2 / `A:0` TX/RX |
| **B210** | `A:A` TX/RX / `A:B` RX2 | `A:B` RX2 / `A:A` TX/RX (mirror, if the sink receives on `A:A`) |

**B210 with an RF ACK uses four connectors per box:** both channels' TX/RX and RX2, so both
must be cabled.

**A receive-only radio, such as an N210 with a bare TX/RX, cannot ACK over the air.** Use
`"ack_wireless": false`.

**No ACK at all.** Run both nodes with `--ack none` (or `export UNION_ACK=none`). The
modem then uses its plain `tx` / `rx` roles: no ARQ, nothing comes back, and each node
needs only its data connector. It also works for algorithm runs: each chunk is sent 3
times, 200 ms apart (`--usrp-set tx_reps=… interval=…`), and a chunk lost every time
stays lost. `--ack rf|tcp` likewise overrides the file for one run. Both ends must use
the same value.

### Check against your rig

| Field | Rule | X310 | N210 | B210 |
|---|---|---|---|---|
| data carrier | `src.tx.freq_mhz == snk.rx.freq_mhz` | e.g. 2400 | e.g. 915 | e.g. 915 |
| ACK carrier (RF ACK) | `src.rx.freq_mhz == snk.tx.freq_mhz`, **must differ** from the data carrier | e.g. 2450 | e.g. 925 | e.g. 925 |
| `tx.gain` | a device default, not measured, so **check it** | 25 | 25 | 75 (50–85 window on the bench) |
| `rx.gain` | from the survey; keep it (det_mult is calibrated at this gain) | 20 | 25 | 30 |
| `bytes_length` | must match on both ends (it is in `defaults`, so it does) | 1000 | 1000 | 1000 |
| `host` | `127.0.0.1` on both while one machine holds both radios; on two machines, each node's **own** host address | | | |

> **`host` is the computer, not the radio.** An X310/N210's `addr=` is the radio's own IP on
> its private subnet. It is never what goes in `host`.

### Tune only if the run fails, in this order (both live in `defaults`)

| Field | Effect | Proven on the X310 rig |
|---|---|---|
| `det_mult` | energy gate. Too high → nothing is detected at all. | 30–50 |
| `sync_threshold` | preamble gate. Too low → decodes garbage. | 10 |

**Tune `det_mult` first.** Until the detector fires, `sync_threshold` can't be judged.

### Check what each node resolves to before opening any radio

```bash
./run.sh radio --topology draft-<SINK_SERIAL>-<time> --node snk --dry-run
./run.sh radio --topology draft-<SINK_SERIAL>-<time> --node src --dry-run
```

Each prints the exact `radio.sh` / `sdr_system` line it would run. Compare it with the
hand-typed equivalents below.

---

## STEP 4 — Run it

The run commands are **the same for every model**, because the model lives in the file:

```bash
# Terminal 1: the SINK. START THIS FIRST and leave it running.
./run.sh radio --topology draft-<SINK_SERIAL>-<time> --node snk

# Terminal 2: the SOURCE.
./run.sh radio --topology draft-<SINK_SERIAL>-<time> --node src
```

`run.sh radio --topology` is the raw modem link with its built-in message: no algorithm and
no extra socket. It's the topology form of the `radio.sh` pair, and the one to use for the
demo.

`./run.sh --algo echo --topology … --node snk`, as `prepare.sh` suggests, runs the echo
**algorithm** over the same file instead. Its reply always comes back over TCP, even with
`ack_wireless: true`. Do that after the raw link works.

One-off changes need no edit, because anything typed beats the file:

```bash
./run.sh radio --topology <draft> --node src --tx-gain 30      # X310 / N210
./run.sh radio --topology <draft> --node src --tx-gain 60      # B210 (too strong up close?)
./run.sh radio --topology <draft> --node snk --det-mult 50
```

Don't type `--freq` here with an RF ACK. A typed `--freq` applies to both directions and
collapses the data/ACK split.

**What the terminal shows.** By default you see only the link's channel state and its
result. UHD start-up, `[ACQ]`, `[PHY-FEAT]` and the rest of the modem's debug lines go to a
debug log, and the last line names it. Errors are always shown.

**Expect (sink)** (the numbers are an example):

```
[unionlabs] running radio (node snk, sink) over x310 (draft-….jsonc); platform and modem output go to a debug log, …
[channel] radio #1     chunk 1/5  preamble SNR 18.2 dB  ok
...
[channel] radio #5     chunk 5/5  preamble SNR 17.9 dB  ok
[RX] all 5 chunks CRC-verified — message complete, stopping.
================ DECODED MESSAGE ================
It is a period of civil war. …
=================================================
[channel] summary over radio: 5 transfers, 5 delivered (100.0%); SNR mean 18.0 dB (min …, max …)
[unionlabs] debug log: ~/.unionlabs/logs/radio-node_snk_sink-<time>-<pid>.log
```

**Expect (source):** one `[channel] radio #n  chunk i/N  after k attempt(s)  ok` line per
chunk (each chunk ACKed, not retransmitted forever; `LOST` if it gave up), then
`[SOURCE] Done. Sent=…  Retransmissions=…  Unacked chunks=0`.

| To see | Add |
|---|---|
| every PHY line too (`[ACQ]`, `[SYNC]`, `[MODULATION]`, `[DEMODULATION]`, `[AGC]`, UHD…), with the channel lines | `--phy-log on` (or `export UNION_PHY_LOG=on`) |
| everything, platform lines included, as before | `--view full` (or `export UNION_VIEW=full`) |
| only the closing summary, not one line per chunk | `--channel-report summary` |
| only the result (message / totals) | `--channel-report off` |

The preamble SNR is the correlator's figure, which includes correlation gain. That's why
no CQI is shown for real radios.

### The same link, hand-typed (no topology), per model

Useful for comparing against the `--dry-run` output. These are one-way raw links; the receiver
reads its carrier from the survey.

```bash
# X310 pair
./radio.sh rx --device x310 --args addr=192.168.40.2
./radio.sh tx --device x310 --args addr=192.168.30.2

# N210 receiver, B210 transmitter (the WINGS cabling: the N210 is receive-only)
./radio.sh rx --device n210 --args addr=192.168.10.2
./radio.sh tx --device b210 --args serial=30CD424

# B210 pair (30CD3F7 receives on RF B)
./radio.sh rx --device b210 --args serial=30CD3F7 --subdev A:B
./radio.sh tx --device b210 --args serial=30CD424
```

---

## STEP 5 — If it fails

| Symptom | Cause / fix |
|---|---|
| Run refused, names `REPLACE_ME_…` | STEP 3: the source serial isn't set. |
| No `[ACQ]` lines at all | Nothing was detected. Same data carrier on both nodes? Source running? Lower `det_mult`. Right `--subdev`? A B210 listening on a bare channel hears nothing and looks like a dead link. |
| `[ACQ]` peak well above threshold but CRC keeps failing | Front end and sync are fine; the problem is in the **data**. More gain won't help. |
| Source says "complete" but nothing is ever ACKed (**B210 at close range**) | Front-end compression from too much TX gain. It looks exactly like a weak link. **Lower** `tx.gain` (try 50–60). |
| Output looks like random bytes | `sync_threshold` is too low: noise is passing as a preamble. Raise it. |
| Sink decodes, source never sees the ACK (`ack_wireless: true`) | ACK carriers mismatched or equal to the data carrier; the source wasn't surveyed on its ACK path (X310/N210: RX2; B210: the other channel); or that connector/channel isn't cabled. Recheck STEP 3. |
| Same, with `ack_wireless: false` | `src` can't reach `snk.host:5599`. Check the host IP, not the radio's `addr=`. |
| B210 rate errors / overflows (`O` / `U` printed) | It's on a USB 2 port, or the host is too slow. Use a USB 3 port. |
| N210 / X310 not found | The host NIC isn't on the radio's subnet, or the MTU is too small on the X310's 10 GbE link. |

---

## Reference

| Command / file | What it is |
|---|---|
| `./run.sh topologies` | every topology file (drafts marked) |
| `./run.sh topologies <name>` | one topology's wiring |
| `./prepare.sh --help` | survey options |
| `deploy/workspace/topologies/TEMPLATE.jsonc` | the hand-written equivalent |
| `deploy/workspace/topologies/echo-pair-x310.jsonc` | a finished X310 pair, TCP ACK |
| `deploy/workspace/topologies/echo-pair-wireless.jsonc` | a finished B210 pair, RF ACK (RF A data, RF B ACK) |
| `deploy/workspace/topologies/fl-star-radio.jsonc` | TX-only B210s → RX-only N210, reply over TCP |
| `deploy/workspace/topologies/README.md` | the topology schema |
| `docs/COMMANDS.md` §1 | antenna safety, connectors, naming radios (`serial=` vs `addr=`) |
| `COMMANDS_RUN.txt` §1 | the same link as hand-typed `radio.sh` |
| `GUIDE_P2P_TOPOLOGY_UB-OAI-5G.txt` | the original X310-only version of this guide |
