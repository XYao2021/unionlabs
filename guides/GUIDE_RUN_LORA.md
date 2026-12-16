# How to run a LoRa experiment, step by step

**What you do:** one LoRa board transmits packets at 915 MHz, another receives them, and you read the delivery rate, signal strength (RSSI) and SNR of every packet.

**What the hardware is:** four LoRa radios (Teensy boards with an SX1276 chip), each attached to a Raspberry Pi in the lab. You never log in to the Pis. A web page, the **LoRa Gateway**, runs each test for you and streams the results back live.

```
your session's browser ──> LoRa Gateway (lab machine) ──> TX Pi  ─┐ over the air
                                                      └─> RX Pi  <─┘
```

| Pi | Usual role |
|---|---|
| `raspberrypi-02` | transmitter (TX) |
| `raspberrypi-03`, `raspberrypi-04`, `raspberrypi-05` | receivers (RX) |

Any Pi can take either role. A Pi used in its other role gets reloaded for the test, which adds about 25 s. It gets its own firmware back afterwards.

A test is called a **job**: one transmitter, one to four receivers, one channel, and a fixed duration or packet count.

**You pick your Pis first.** The gateway gives you your own gateway page for them: only you see those Pis and your jobs, and nobody else can use them until you release them.

---

## 0. Set up (once per session)

**0.1** Start the session with the **LoRa** image (tag `lora`, lowercase). The P2P image has no gateway.

**0.2** Wait about 20 s after the desktop appears. The session joins the lab network by itself.

**0.3** Open a terminal and make a folder for your results:
```bash
mkdir -p ~/Desktop/unionlabs/runs/lora
```

---

## 1. Open the LoRa Gateway and pick your Pis

**1.1** Double-click **LoRa Gateway** on the desktop, or open `http://thinkpad-laptop:8080/` in the session's browser.

**1.2** The first page lists the Pis:

| State | Meaning |
|---|---|
| `free` | you can tick it |
| `in your gateway` | it's already yours |
| `in use by another session` | someone else has it |
| `offline`, `needs repair` | not usable now |

**1.3** Tick `raspberrypi-02` and `raspberrypi-03`, then press **Open my gateway**. Your own gateway page opens at `http://thinkpad-laptop:8080/g/<id>/`, showing only your two Pis.

If you close the tab, open the LoRa Gateway again: your gateway is listed under **Your gateways**.

Your gateway page has five parts:

| Part | What it's for |
|---|---|
| **Pis** | the state of every Pi: `ready`, `busy, in a job`, `offline` or `needs repair` |
| **New job** | choose the transmitter, the receivers and the radio settings, then **Run** |
| **Jobs on screen** | one live panel per running job |
| **Arduino code** | your own firmware (advanced; not needed here) |
| **Recent jobs** | every finished job; click one to reopen it |

**Check:** `raspberrypi-02` and `raspberrypi-03` show `ready` in the **Pis** table. If the page doesn't load, see Troubleshooting.

---

## 2. Run your first link

In **New job**, set exactly these values:

| Field | Value |
|---|---|
| TX Pi | `raspberrypi-02` |
| Receivers | tick `raspberrypi-03` only |
| Spreading factor | `SF9` |
| Bandwidth | `125 kHz` |
| Coding rate | `4/5` |
| TX power | `10 dBm` |
| Frequency | `915 MHz` |
| Payload | `16` bytes |
| Interval | leave blank (automatic) |
| Stop after | `60` seconds |

The line next to **Run** shows the airtime per packet (about 165 ms here) and how many packets you'll get (about 200).

Press **Run**.

A panel opens under **Jobs on screen**. It shows `starting receivers`, then `transmitting`, and updates every second. The job ends by itself after 60 s.

---

## 3. Read the results

| On the panel | What it means | Expect here |
|---|---|---|
| **Sent** | packets the transmitter sent | about 200 |
| **Delivered** | packets received with a correct CRC, as a % of those sent | close to 100% |
| **CRC failures** | packets received but corrupted | 0 or a few |
| **RSSI** chart | received power of each packet, in dBm | a flat line |
| **SNR** chart | signal-to-noise ratio of each packet, in dB | a flat line |
| **Packet map** | one cell per packet: ✓ received, ! CRC failed, ✕ lost | almost all ✓ |

Hover over a point on a chart to see that packet's number and values.

Write down for this run: **Delivered %**, **mean RSSI** and **mean SNR**. They're your baseline for any later experiment.

---

## 4. Save the results

**4.1** Find the **job id**: it's the link in the first column of **Recent jobs**.

**4.2** In the terminal, save the job's full record into your results folder. Replace `<id>` with the job id:
```bash
cd ~/Desktop/unionlabs/runs/lora
lora save <id>
```

The file has the settings, every packet each receiver logged, and a summary per receiver: delivery rate (`pdr`), RSSI and SNR (min / mean / max), and frequency error (`fei_hz`).

(The panel's download link saves the same file, into `~/Downloads`.)

---

## 5. Stop a job early, and give the Pis back

**Stop a job:** press **Stop** on the job's panel. Any swapped Pi gets its own firmware back before the job shows `done`.

**When you're finished:** press **Release the Pis and leave** at the top of your gateway page. This is refused while a job is running. If you forget, the Pis are released by themselves after 30 minutes with the page closed and no job running.

---

## 6. The same steps from the terminal (optional)

The `lora` command does everything the page does, and prints the same short summary:
```bash
lora pis                                   # free / yours / someone else's
lora claim pi02 pi03                       # your own gateway for these Pis (= step 1)
lora run --tx pi02 --rx pi03 --sf 9 --secs 60
lora jobs                                  # your jobs, one line each
lora show <id>                             # one job's result table
lora save <id>                             # the full record (every packet), as JSON
lora release                               # give the Pis back (= step 5)
```

`lora run` shows one live line while the job runs, then the result:
```
job 20261216-140350-1c41  DONE   pi02 -> pi03   SF9  125 kHz  4/5  10 dBm  915.0 MHz  16 B
  sent 203 packets

RECEIVER  DELIVERED       CRC FAIL  RSSI MEAN   SNR MEAN
pi03      202/203  99.5%  1         -52.3 dBm   9.8 dB
```
Ctrl-C stops the job early. Every setting has a flag (`--bw 125`, `--cr 5`, `--pow 10`, `--freq 915`, `--size 16`, `--packets 200` instead of `--secs`); `lora run --help` lists them.

This is handy for sweeps: a loop can run one job per setting and save each result:
```bash
cd ~/Desktop/unionlabs/runs/lora
for sf in 7 9 12; do lora run --tx pi02 --rx pi03 --sf $sf --secs 60 | tee sf$sf.txt; done
```

---

## Settings, for reference

| Field | Range | Effect |
|---|---|---|
| Spreading factor | SF7–SF12 | higher: decodes weaker signals, but each packet takes much longer |
| Bandwidth | 62.5 / 125 / 250 / 500 kHz | wider: faster, but less sensitive |
| Coding rate | 4/5–4/8 | higher: more error protection, longer packets |
| TX power | 2–17 dBm | |
| Frequency | 902–928 MHz | must not overlap another running job |
| Payload | 6–255 bytes | |
| Stop after | 1–600 s, or 1–5000 packets | |

Airtime at 125 kHz, coding rate 4/5:

| SF | 16-byte packet | 64-byte packet |
|---|---|---|
| 7 | 52 ms | 118 ms |
| 9 | 165 ms | 390 ms |
| 12 | 1319 ms | 2794 ms |

---

## Troubleshooting

| What you see | What to do |
|---|---|
| The page doesn't load | Wait 20 s after the desktop opens, then reload. Still nothing: run `cat /tmp/lora-tailnet.log` in a terminal. The P2P image has no gateway at all. |
| A Pi you want shows `in use by another session` | Someone else has it in their gateway. Pick another Pi, or ask them to release it. |
| A Pi is missing from the TX or Receivers list | It's busy, offline or `needs repair`. A Pi chosen as TX also leaves the receivers list. |
| `overlaps ... Try X MHz` | Another job (yours or another group's) is on that channel. Use the suggested frequency, or one at least 1 MHz away. |
| `No such gateway, or it belongs to another session` | It was released (by you, or after 30 idle minutes). Open the LoRa Gateway and pick your Pis again. |
| `needs repair` | Restoring the Pi's firmware failed. Ask the lab to press the Teensy's button, then click **Retry restore**. |
| `... did not start listening` | That receiver's board didn't answer. The job stops and the boards are restored. Try again, or pick another Pi. |
| Delivered is low | Check the RSSI and SNR. Weak RSSI: raise the TX power or the SF. Another job close in frequency: move at least 1 MHz away. |

The full gateway reference, including several receivers, two jobs at once, a shared channel and your own firmware, is in `GUIDE_LORA.md`.
