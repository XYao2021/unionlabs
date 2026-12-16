# GUIDE_LORA: LoRa experiments through the LoRa Gateway

The LoRa boards are Teensy + SX1276 radios attached to Raspberry Pis. The Pis cannot
join the UnionLabs platform, so you never log into them. Instead, a web page, the
**LoRa Gateway**, runs **jobs** on them for you: you choose who transmits, who
receives and the radio settings, and the gateway runs the test, streams every log back
live and saves the results.

**You pick your Pis first.** The LoRa Gateway's first page lists the Pis; you tick the
ones you want and get **your own gateway** for them. Only you see those Pis and your
jobs, and no other session can use them until you release them.

```
 your session's browser ──▶ LoRa Gateway :8080  ── pick Pis ──▶ your gateway /g/<id>/ ──ssh──▶ TX Pi ─┐ over the air
                            (the Pi list)                       (only your Pis)            └──▶ RX Pi(s) ◀┘
```

- **One job** = one transmitter + one to four receivers, all on one channel.
- **Several jobs at once**, on different Pis and different channels.
- A receiver can **join a job that is already running**.

---

## 0. Before you start

| | |
|---|---|
| **Image** | the **LoRa** session image (uploaded with a lowercase tag, e.g. `lora`). The P2P image has no gateway icon. |
| **Open it** | double-click **LoRa Gateway** on the VNC desktop, or browse to `http://thinkpad-laptop:8080/`. The session joins the lab network by itself when the desktop starts; give it ~20 s. |
| **Terminal** | the `lora` command does the same from a terminal (§5). |
| **Pis** | `raspberrypi-02` … `raspberrypi-05` (Teensy 4.0 each). Own roles: **pi02 = TX**, **pi03, pi04, pi05 = RX**. |
| **Band** | 902–928 MHz (US ISM), 2–17 dBm. |

Any Pi can take either role: a Pi used in the other role is flashed for the job and gets
its own firmware and settings back afterwards. That adds **about 25 s** per swapped Pi.
Swaps run in parallel, so swapping two Pis still costs about 25 s.

If the page does not load, see [Troubleshooting](#7-troubleshooting).

---

## 1. Pick your Pis, then use your gateway

### 1a. Pick your Pis

The first page lists every Pi:

| State | Meaning |
|---|---|
| `free` | tick it to use it |
| `in your gateway` | already yours; your gateway is listed under **Your gateways** |
| `in use by another session` | someone else has it |
| `offline`, `needs repair: ask the lab` | not usable now |

Tick at least two (one transmits, the others receive) and press **Open my gateway**. Your
gateway starts and opens at `http://thinkpad-laptop:8080/g/<id>/`. Its title shows your
Pis, e.g. *LoRa Gateway · pi02 · pi03*.

**Giving them back.** Press **Release the Pis and leave** at the top of your gateway. This is
refused while a job is running: stop it and wait for `done`. If you forget, your Pis are
released by themselves after **30 minutes** with the page closed and no job running.

You can have more than one gateway, each with its own Pis. Pick the Pis you need for the
whole experiment up front: a gateway's Pis cannot be changed, only released and picked again.

### 1b. Your gateway page

| Section | What it is |
|---|---|
| **Pis** | your Pis only: `ready`, `busy, in a job` (click it to watch that job), `offline`, `needs repair`; firmware role and current settings |
| **New job** | TX Pi, the **Receivers** checkboxes, radio settings, how long to run, **Run** |
| **Jobs on screen** | one live panel per job. Your running jobs open here by themselves. |
| **Arduino code** | edit, compile and use your own TX/RX firmware for one job (§6) |
| **Recent jobs** | your jobs on this gateway; click one to open its panel |

### Settings

| Field | Range | Notes |
|---|---|---|
| Spreading factor | SF7–SF12 | higher = longer range, much longer airtime |
| Bandwidth | 62.5 / 125 / 250 / 500 kHz | wider = faster, shorter range |
| Coding rate | 4/5–4/8 | more = more robust, longer airtime |
| TX power | 2–17 dBm | |
| Frequency | 902–928 MHz | **must not overlap another running job** (§2) |
| Payload | 6–255 bytes | |
| Interval | blank = auto | auto = 1.5 × airtime + 50 ms; a typed one must exceed airtime + 20 ms |
| Stop after | duration 1–600 s, or 1–5000 packets | a packet count may not need more than 600 s |

The line next to **Run** shows the airtime per packet and how many packets (or seconds)
you will get. Some reference points at 125 kHz, CR 4/5:

| SF | 16 B: airtime / auto interval | 64 B: airtime / auto interval |
|---|---|---|
| 7 | 51.5 ms / 127 ms | 118 ms / 227 ms |
| 9 | 165 ms / 297 ms | 390 ms / 635 ms |
| 12 | 1319 ms / 2028 ms | 2794 ms / 4240 ms |

---

## 2. Run two experiments at the same time

Two jobs can run side by side when they share **no Pi**. By default they also share
**no channel**.

**The channel rule.** A job occupies `frequency ± bandwidth/2`. A new job whose channel
overlaps a running one is refused, and the error suggests the nearest free frequency,
**unless you tick _Share the channel_** (§2a). This also counts **other sessions' jobs**:
the Pis are separate, but the air is shared. For two independent experiments on real
radios, keep them **at least 1 MHz apart**, so one strong neighbour does not leak into
the other receiver.

### Example: pi02 → pi03 at 915 MHz, and pi04 → pi05 at 920 MHz

Pick all four Pis for one gateway (§1a).

**Experiment A**
1. **TX Pi:** `raspberrypi-02`. **Receivers:** tick only `raspberrypi-03`.
2. SF9, 125 kHz, 4/5, 10 dBm, **915** MHz, 16 bytes, Duration 60 s.
3. **Run.** Panel A opens under *Jobs on screen*. pi02 and pi03 now show `busy` and
   leave the form's lists.

**Experiment B**, straight away, while A is running:

4. **TX Pi:** `raspberrypi-04 (swaps firmware)`. pi04 is an RX board, so it is loaded
   with TX firmware for this job. **Receivers:** tick `raspberrypi-05`.
5. Same settings, but **920** MHz.
6. **Run.** Panel B opens above panel A. It shows `loading firmware on raspberrypi-04`
   for about 25 s, then `transmitting`.

Both panels update every second, side by side on one page. Other sessions don't see them.

If you typed 915.05 for B by mistake, the form answers:

> 915.05 MHz at 125 kHz overlaps job … (raspberrypi-02 → raspberrypi-03, 915.0 MHz at
> 125 kHz), which is running now. … Try 915.2 MHz.

If the running job is another session's, the message says *another group's job* and
names only its channel.

When each job ends, pi04 gets its RX firmware and its own settings back before the job
reports `done`, and its Pis become free again.

### 2a. Two jobs on the same channel, on purpose (interference / coexistence)

Tick **Share the channel with jobs already on it** before **Run**. The second job then
starts on the occupied channel, and both panels show a ⚠ line naming the other job.

A packet carries no transmitter ID, only its sequence number, its SF/BW and the TX power.
While a channel is shared, each receiver therefore counts only packets with **its own
job's SF, bandwidth and power**:

| The two jobs differ in | Result |
|---|---|
| **SF** or **bandwidth** | Separated: each receiver also mostly cannot demodulate the other's packets. |
| **TX power** only, e.g. 10 vs 14 dBm | Separated by the power field: the other job's packets are set aside (`other_packets` in the JSON). |
| **nothing** (same SF, BW and power) | **Not separable.** A receiver tells the two apart only by sequence number, and those can overlap, so delivery can include the other job's packets. The ⚠ line says so. |

**For a clean interference measurement,** give the interferer a different TX power from the
job you are measuring, e.g. victim at 10 dBm and interferer at 14 dBm. A different SF
also works, but different SFs are nearly orthogonal in LoRa, which is a different
experiment.

API: add `"share_channel": true` to the job.

---

## 3. One transmitter, several receivers

A LoRa transmission is a broadcast: every receiver tuned to the channel hears it. So a job
can have up to **4 receivers**. Tick more than one under **Receivers**.

### Example: pi02 transmits, pi03 and pi04 both receive

1. **TX Pi:** `raspberrypi-02`. **Receivers:** tick `raspberrypi-03` and `raspberrypi-04`.
2. **Run.** The transmitter starts only once **every** receiver is listening.

Each receiver gets its own:
- row in the **receivers table**: delivered %, CRC failures, mean RSSI and SNR with range;
- line on the **RSSI** and **SNR** charts, in its own colour, named at the line's end and
  in the legend;
- **packet map**: one cell per packet, ✓ received, ! CRC failed, ✕ lost.

This is how you compare positions, antennas or distances under the *same* transmission.

### Add a receiver to a job that is already running

On a running job's panel, **Add a receiver** lists every free RX-capable Pi in your gateway:

1. Pick `raspberrypi-05` and press **Join**.
2. Its row appears as `joining`, then `listening, joined at packet N`. If pi05 has to
   swap firmware first, it shows `loading RX firmware` for about 25 s.

A late receiver is scored **only on the packets sent after it started listening**. On its
packet map, the packets sent before that are dashed cells (*sent before this receiver
joined*), not losses. If it does decode an earlier packet, it is scored from that one.

- A receiver that fails to join does not stop the job; its row shows why.
- **Join** disappears once the job has 4 receivers or is ending.
- **Stop** ends the whole job, every receiver included.

### Combining both

With four Pis you can, for example, run **pi02 → pi03** at 915 MHz, then add **pi04** as a
second receiver of the same broadcast. That leaves **pi05**, which you cannot use for a
second experiment: a job needs at least one transmitter and one receiver. With more Pis
enabled, the same steps give two broadcasts with two or three receivers each, running at
once.

---

## 4. Reading the results

| On the panel | Meaning |
|---|---|
| **Sent** | packets the TX sent (its firmware counter), or the furthest any receiver has heard while it runs |
| **Delivered** | unique CRC-OK packets ÷ packets this receiver was owed |
| **CRC failures** | decoded but corrupt |
| **RSSI / SNR** | per packet, over time; hover a point for its sequence number and values |
| **Raw logs, by Pi** | every event each Pi reported: `listening`, every packet, `SENT`, firmware loads, the settings restore |
| **JSON** | the whole job: settings, every log, the summary |

Each saved job holds one summary per receiver (`summary.receivers.<pi>`): `owed`,
`received_crc_ok`, `crc_fail`, `pdr`, `rssi_dbm`, `snr_db`, `fei_hz` (min / mean / max), and
`joined` / `seq_from` for late receivers. It also records `sent`, `airtime_ms` and
`boards_restored`.

The gateway also keeps every job as `job-<id>.json` on the lab machine. To keep a copy
in your session, press **JSON** on the panel, or in a terminal:
```bash
cd ~/Desktop/unionlabs/runs/lora && lora save <id>
```

---

## 5. The same thing from a terminal

### 5a. The `lora` command

`lora` does what the page does and prints the same short summary, not the raw logs.
Pi names can be short: `pi02`.

```bash
lora pis                                   # free / yours / someone else's
lora claim pi02 pi03 pi04 pi05             # your own gateway for these Pis (= §1a)
lora run --tx pi02 --rx pi03 --sf 9 --secs 60
lora run --tx pi04 --rx pi05 --freq 920 --secs 60    # in a second terminal: experiment B
lora jobs                                  # your jobs, one line each
lora show <id>                             # one job's result table
lora save <id>                             # the full record (every packet), as JSON
lora stop <id>                             # stop early
lora release                               # give the Pis back
lora open                                  # your gateway page's address
```

`lora run` shows one live line, then the result:
```
job 20261216-141128-5a68  DONE   pi02 -> pi05   SF9  125 kHz  4/5  10 dBm  915.0 MHz  16 B
  sent 34 packets

RECEIVER  DELIVERED      CRC FAIL  RSSI MEAN   SNR MEAN
pi05      34/34  100.0%  0         -60.53 dBm  5.91 dB
```

| `lora run` flag | Default | |
|---|---|---|
| `--tx`, `--rx` | required | `--rx pi03,pi04` for several receivers |
| `--sf`, `--bw`, `--cr` | 9, 125, 5 | bandwidth in kHz; coding rate 5–8 means 4/5–4/8 |
| `--pow`, `--freq`, `--size` | 10, 915, 16 | dBm, MHz, bytes |
| `--secs` or `--packets` | 60 s | stop after a time or a packet count |
| `--interval` | auto | ms between packets |
| `--share` | off | share the channel on purpose (§2a) |

Ctrl-C stops the job; a second Ctrl-C leaves it running. With several gateways, choose
one with `LORA_GROUP=<id>`. For a sweep, loop over `lora run` and keep each output:
```bash
for sf in 7 9 12; do lora run --tx pi02 --rx pi03 --sf $sf --secs 60 | tee sf$sf.txt; done
```

### 5b. The HTTP API

The page and `lora` are thin clients over HTTP. Inside the session, the browser reaches
the gateway through the lab-network proxy, so `curl` needs the same proxy. Your
gateway's API is under `/g/<id>/`:

```bash
GW=http://thinkpad-laptop:8080
C="curl -s -x http://127.0.0.1:1055"
J='Content-Type: application/json'

$C $GW/api/pis                                      # the Pi list and your gateways
$C -H "$J" $GW/api/groups -d '{"pis":["pi02","pi03"]}'    # -> {"id": "...", "url": "/g/<id>/"}
G=$GW/g/<id>

$C -H "$J" $G/api/jobs -d '{"tx":"raspberrypi-02","rx":["raspberrypi-03"],
  "sf":9,"bw":125000,"cr":5,"pow":10,"size":16,"freq_mhz":915,"stop_by":"seconds","duration_s":60}'
$C $G/api/jobs                                      # your jobs, with their ids
$C "$G/api/jobs/<job>?brief=1"                      # summary + live counts, no logs
$C -H "$J" $G/api/jobs/<job>/receivers -d '{"rx":"raspberrypi-04"}'   # join
$C -X POST $G/api/jobs/<job>/stop                   # stop early
$C $G/api/jobs/<job>/download -o job.json           # the full record
$C -X POST $GW/api/groups/<id>/release              # give the Pis back
```

`"rx"` is a list. `"stop_by":"packets"` with `"count": N` stops after N packets instead.

---

## 6. Your own firmware

Under **Arduino code**: load the TX or RX sketch, edit it, **Compile**, then tick *Use
custom TX/RX firmware in this job*.

- The build is for the board of the Pi you selected (Teensy 4.0 and 4.1 need different
  builds). Custom RX code goes on **every receiver the job starts with**, so they must all
  be the same board. A receiver that joins later runs the standard RX firmware.
- Keep the serial commands `STATUS`, `SET`, `START` and `STOP` working; the gateway drives
  the board with them.
- After the job, every board gets its own firmware and settings back.

---

## 7. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| The page does not load | The session is not on the lab network yet: wait ~20 s after the desktop opens, then reload. Still nothing: `cat /tmp/lora-tailnet.log` in a terminal. The P2P image has no gateway at all. |
| A Pi shows `in use by another session` | Another session has it in its gateway. Pick other Pis, or ask them to release it. |
| `No such gateway, or it belongs to another session` | Your gateway was released (by you, or after 30 idle minutes). Open the LoRa Gateway and pick your Pis again. |
| `a job is still running` when releasing | Stop the job, wait until it shows `done`, then release. |
| `overlaps job … Try X MHz` / `overlaps another group's job` | A running job (yours or another session's) uses that channel. Use the suggested frequency, one ≥ 1 MHz away, or tick **Share the channel** if the overlap is the experiment (§2a). |
| ⚠ *Same SF, bandwidth and power …* | The two sharing jobs look identical to a receiver. Change the TX power (or SF) of one of them. |
| `… is busy with job …` | That Pi is in another of your jobs. Click `busy, in a job` in the Pi table to watch it. |
| A Pi is missing from the TX / Receivers lists | It is busy, offline, or `needs repair`. The TX Pi also leaves the receivers list, and ticked receivers leave the TX list. |
| `needs repair` | Restoring its firmware failed (often custom code that broke USB). Someone presses the Teensy's button, then **Retry restore**. |
| `… did not start listening` | That receiver's board did not answer. The job fails and every board is restored; try again or pick another Pi. |
| Delivered is low on one receiver only | Distance, antenna or orientation. Compare its RSSI / SNR with the others in the same job. |
| Low delivery on both of two simultaneous jobs | They may be too close in frequency: move them ≥ 1 MHz apart. |
| `(own: rx)` next to a TX role | A job was cut off mid-swap. The next job that uses this Pi takes it home. |

---

## 8. For maintainers

The gateway lives in `drivers/lora/gateway/`; `drivers/lora/gateway/README.md` documents
how it works.

- **`broker.py`** serves port 8080 on the lab machine: the Pi list, and one `gateway.py`
  per group on `127.0.0.1:8100+`, reached through `/g/<id>/`. Its `--pis` is the list of
  Pis sessions may pick from. Changing it means restarting the broker. Running group
  gateways survive a broker restart and are picked up again.
- **`gateway.py`** (with `page.html`, `pi_agent.py`) runs the jobs of one group.
- **`lora_cli.py`** is the `lora` command, installed in the LoRa image.

Logs on the lab machine: `~/lora-gateway/broker.log`, one per group in
`~/lora-gateway/results/groups/<id>.log`.
