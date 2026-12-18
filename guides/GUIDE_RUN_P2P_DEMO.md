# How to run the P2P demo on two X310s, step by step

**Testbed:** UB-OAI 5G, WINGS Lab, University at Buffalo, with two X310 radios.
**What you do:** one X310 (the **source**) sends a short text message over the air. The other X310 (the **sink**) receives it, checks every chunk, and sends an acknowledgement (ACK) back over the air. The message appears on the sink's screen.

| Role | Radio | Usual address | Transmits on | Receives on |
|---|---|---|---|---|
| Source | X310 #1 | `192.168.30.2` | `TX/RX`, data at 2400 MHz | `RX2`, ACKs at 2450 MHz |
| Sink | X310 #2 | `192.168.40.2` | `TX/RX`, ACKs at 2450 MHz | `RX2`, data at 2400 MHz |

The carriers come from the survey in step 3, so yours may differ. The data and ACK carriers must always differ from each other.

The whole demo takes about 15 minutes. The survey takes about 3 minutes per radio, and the link itself under a minute.

**The order of the steps:**
```
0. Set up  ->  1. Find the radios  ->  2. Plan the survey  ->  3. Survey  ->  4. Edit the topology  ->  5. Check  ->  6. Run
```

> **Two rules for the whole demo**
> - Run every command inside the session's noVNC desktop, from `~/Desktop/unionlabs`.
> - **Always start the sink first.**

---

## 0. Set up (once per session)

**0.1** Open a terminal on the desktop.

**0.2** Go to the platform folder. Do this **in every terminal you open** for this demo:
```bash
cd ~/Desktop/unionlabs
```
To open another terminal: **File > New Window** in the terminal's menu.

**0.3** Check that the shared workspace is reachable:
```bash
ls /workspace/experiments/
```
You should see `searching` and `topologies` among the folders. The demo's files are kept there, on the lab's shared AWS storage, so they survive when the container is deleted:

| Folder | What goes there |
|---|---|
| `/workspace/experiments/searching/` | the survey results (step 3); `run.sh` reads them back by itself |
| `/workspace/experiments/topologies/` | the topology draft and your edited topology (steps 3–4) |

If `ls` fails with `Transport endpoint is not connected`, the workspace is disconnected: end the session and start a new one before going on.

---

## 1. Find the radios

```bash
uhd_find_devices
```

You should see **two X310s**. Write down each one's address and serial:

```
SOURCE   addr: 192.168.30.2   serial: ________
SINK     addr: 192.168.40.2   serial: ________
```

If only one answers, ask each one directly:
```bash
uhd_find_devices --args addr=192.168.30.2
uhd_find_devices --args addr=192.168.40.2
```

If neither answers, stop: the reservation, the host or the cabling is wrong, and nothing later will work.

---

## 2. Plan the survey (optional, touches no radio)

```bash
./prepare.sh --device x310 --args addr=192.168.40.2 --subdev A:0 --ant RX2 --band vert2450 --dry-run
```

This prints what the survey will scan and how long it takes (about 186 s). Nothing is transmitted or received.

---

## 3. Survey both radios (receive-only)

The survey listens on the 2.4 GHz band, finds quiet carriers, and measures the noise floor and detector thresholds. **Nothing transmits**, so it's safe while the other radio is idle. Run the two surveys one after the other.

**3.1 The sink** (it writes the topology draft you'll use):
```bash
./prepare.sh --device x310 --args addr=192.168.40.2 --subdev A:0 --ant RX2 --band vert2450
```

**3.2 The source** (it measures the path the ACK comes back on):
```bash
./prepare.sh --device x310 --args addr=192.168.30.2 --subdev A:0 --ant RX2 --band vert2450
```

**What to look for** at the end of the sink's survey:
```
[prepare] available frequencies (2400, 2450, ... MHz) saved: ...
[prepare] topology draft: /workspace/experiments/topologies/draft-<SINK_SERIAL>-<time>.jsonc
```

**3.3** Give the sink's draft a short name. The source's survey writes a draft too, named after the source's serial; you don't need that one.
```bash
cd /workspace/experiments/topologies
ls draft-*
cp draft-<SINK_SERIAL>-<time>.jsonc p2p-x310.jsonc
cd ~/Desktop/unionlabs
```
The workspace is shared by every session on the lab's testbeds. If `p2p-x310.jsonc` already exists there from an earlier demo, overwrite it only if it's yours; otherwise pick another name, such as `p2p-x310-<yourname>.jsonc`, and use that name in the commands below.

---

## 4. Edit the topology

Open the file in the desktop's editor, or with:
```bash
nano /workspace/experiments/topologies/p2p-x310.jsonc
```

The comment block at the top lists every carrier the survey found usable, best first. The file has two nodes: `src` (the source) and `snk` (the sink).

**4.1 Must change: the source's address.** Replace the placeholder with the source's address from step 1:
```
"addr": "REPLACE_ME_SOURCE_IP"   ->   "addr": "192.168.30.2"
```
A run refuses the file until this is filled in.

**4.2 Check these values.** The draft normally has them already:

| Field | Value | Why |
|---|---|---|
| `"ack_wireless"` | `true` | The ACK comes back over the air. `false` sends it over TCP instead. |
| data carrier: `src.tx.freq_mhz` and `snk.rx.freq_mhz` | the same, e.g. `2400` | The sink must listen where the source sends. |
| ACK carrier: `snk.tx.freq_mhz` and `src.rx.freq_mhz` | the same, e.g. `2450`, and **different from the data carrier** | Data and ACK must not share a carrier. |
| `tx.gain` on both | `25` | Not measured by the survey, so check it. |
| `rx.gain` on both | `20` | From the survey. Keep it, because the detector is calibrated at this gain. |
| `host` on both | `127.0.0.1` | One machine holds both radios. This is the computer, never the radio's address. |
| `det_mult`, `sync_threshold` (in `defaults`) | leave as written | Tune only if step 6 fails (see Troubleshooting). |

Save the file.

---

## 5. Check what each node will run (opens no radio)

```bash
./run.sh radio --topology p2p-x310 --node snk --dry-run
./run.sh radio --topology p2p-x310 --node src --dry-run
```

Each prints the exact radio command it would run: device, address, carrier, gains and antenna. Check that:
- the sink receives on `192.168.40.2`, `RX2`, at the data carrier;
- the source transmits from `192.168.30.2`, `TX/RX`, at the same data carrier.

`p2p-x310` is found by name: `run.sh` looks up topology names in `/workspace/experiments/topologies/`.

---

## 6. Run the demo

**Terminal 1: the sink. Start it first** and wait until it says it's listening.
```bash
./run.sh radio --topology p2p-x310 --node snk
```

**Terminal 2: the source.** Open a new window, `cd ~/Desktop/unionlabs` (step 0.2), then:
```bash
./run.sh radio --topology p2p-x310 --node src
```

### What success looks like

**Sink (terminal 1).** One line per chunk, then the decoded message. The numbers are an example:
```
[channel] radio #1     chunk 1/5  ...  ok
...
[channel] radio #5     chunk 5/5  ...  ok
[RX] all 5 chunks CRC-verified — message complete, stopping.
================ DECODED MESSAGE ================
It is a period of civil war. ...
=================================================
[channel] summary over radio: 5 transfers, 5 delivered (100.0%); ...
```

**Source (terminal 2).** One line per chunk, each ACKed after one or more attempts, then:
```
[SOURCE] Done. Sent=...  Retransmissions=...  Unacked chunks=0
```

`Unacked chunks=0` on the source plus the full message on the sink means the demo worked. Both programs stop on their own.

### See more detail (optional)

| To see | Add to the command |
|---|---|
| every modem line (`[ACQ]`, `[SYNC]`, CFO, ...) | `--phy-log on` |
| everything, including platform lines | `--view full` |
| only the end-of-run summary | `--channel-report summary` |

Each run also writes a full debug log; the last line on screen names it.

---

## 7. Variations (optional)

| Try | Command change |
|---|---|
| ACK over TCP instead of over the air | set `"ack_wireless": false` in the file, then run both nodes again |
| A weaker or stronger signal | add `--tx-gain 15` (or `30`) to the **source** command only |
| A more sensitive detector | add `--det-mult 30` to the **sink** command only |

Anything you type on the command line beats the file, for that run only. Don't add `--freq` while the ACK is over the air: it sets both directions to one carrier and breaks the data/ACK split.

---

## 8. Stop a run

Press **Ctrl-C** in each terminal. If a radio stays busy afterwards:
```bash
pkill -f sdr_system; pkill -f radio.sh
```

---

## Troubleshooting

| What you see | What to do |
|---|---|
| Run refused, names `REPLACE_ME_...` | Step 4.1: the source address is not filled in. |
| `no topology 'p2p-x310' — looked in ...` | The file isn't in the workspace's topologies folder. Check `ls /workspace/experiments/topologies/` and step 3.3, or give the full path `/workspace/experiments/topologies/p2p-x310.jsonc`. |
| `Transport endpoint is not connected`, or a new terminal fails to start bash | The shared `/workspace` has disconnected. The survey and topology live there, so end the session and start a new one. (To keep a terminal usable meanwhile: `export PATH=$(echo "$PATH" \| tr : '\n' \| grep -v '^/workspace' \| paste -sd:)`.) |
| An X310 is not found | The host's network port is not on that radio's subnet, or the 10 GbE link's MTU is too small. Check step 1. |
| No `[ACQ]` lines on the sink (with `--phy-log on`) | Nothing was detected. Is the source running? Are the data carriers equal (step 4.2)? Lower `det_mult` (the rig works at 30–50). |
| `[ACQ]` lines appear but chunks keep failing CRC | Detection and sync work; the data is corrupted. More gain won't help. Check the carriers and try a different one from the survey list. |
| The decoded text is random bytes | `sync_threshold` is too low, so noise passes as a preamble. Raise it (the rig works at 10). |
| The sink decodes, but the source never gets an ACK | The ACK carriers don't match, or equal the data carrier; or the source was not surveyed on `RX2` (step 3.2). With `ack_wireless: false`, the source can't reach `127.0.0.1:5599`. |

**Tune in this order:** `det_mult` first, then `sync_threshold`. Until the detector fires, the sync threshold can't be judged.

---

## Reference

| What | Where |
|---|---|
| This demo's files | survey: `/workspace/experiments/searching/`; topology: `/workspace/experiments/topologies/p2p-x310.jsonc` |
| Every topology the platform can find | `./run.sh topologies` |
| Survey options | `./prepare.sh --help` |
| A finished X310 pair (TCP ACK) | `deploy/workspace/topologies/echo-pair-x310.jsonc` |
| The topology format | `deploy/workspace/topologies/README.md` |
| The full reference for X310, N210 and B210 | `GUIDE_P2P.md` |
