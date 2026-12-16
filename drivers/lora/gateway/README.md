# LoRa gateway — LoRa jobs on the Pis, through a web page

The Pis cannot join the UnionLabs platform, so they cannot be reserved or logged into
from it. This gateway runs on one lab machine inside the tailnet and holds the **only**
credential for the Pis (its SSH key). Users get **jobs, not shells**: pick a TX Pi, one or
more RX Pis and the radio settings, and the gateway runs the test and returns every log. No
password or key ever reaches a user.

```
 session browser ──http──▶ gateway.py (thinkpad-laptop, tailnet) ──ssh──▶ TX Pi / RX Pi
                            holds the SSH key                         pi_agent.py → Teensy
```

| File | Runs on | Does |
|---|---|---|
| `gateway.py` | the gateway machine | lists the Pis, validates and runs jobs, serves the page and `/api/*` |
| `page.html` | the user's browser | Pi table, job form, live logs, summary, JSON download |
| `pi_agent.py` | each Pi, shipped per job over SSH stdin | drives the Teensy, prints JSON lines, **restores the board's settings afterwards** |

Standard library only on the gateway (python3 ≥ 3.8 + the `tailscale` CLI). The Pis need
python3 + pyserial, which they already have. Nothing is installed on a Pi: the agent is
sent over SSH with each job, so there is no copy there to go stale.

## Run it

```bash
python3 gateway.py --pis raspberrypi-07,raspberrypi-08          # binds this machine's Tailscale IP :8080
python3 gateway.py --host 127.0.0.1 --pis raspberrypi-07,raspberrypi-08   # local only, for development
python3 gateway.py --pis raspberrypi-07,raspberrypi-08 --firmware <LoRa_Sensing>/firmware_backup_2026-11-03   # + role swaps
```

Open `http://<gateway tailscale IP>:8080/`. Results are saved as one JSON per job in
`~/lora-gateway/results/` (`--results` to move them).

`--pis` is the list of Pis the gateway may **touch**. Every other Pi is still listed, shown
as "unavailable for the test", but is never probed or used, because even a `STATUS` opens
its radio and its board may belong to another project. Omit it and every Pi in the tailnet
is eligible.

## The firmware it drives

The boards run the **LoRa_Sensing** firmware, not unionlabs `lora_phy`, and are driven as
they are rather than reflashed:

| Firmware | Role | Used for |
|---|---|---|
| `sx1276_sweep_tx` | transmit only | `SET CFG <sf> <bw> <cr> <pow>`, `SET SIZE`, `SET PERIOD`, `START`/`STOP` |
| `sx1276_sweep_rx` | receive only | `SET CFG <sf> <bw> <cr>`, `START`, one `P …` line per packet |

So a board's role comes from what is flashed on it. (pi07 = rx, pi08 = tx.) Power is
2–17 dBm because the firmware caps it.

**Role swaps.** With `--firmware`, a Pi in `FLASHABLE` (02, 03, 04, 05, 07, 08, 09, 16, 18) can take the other role for one job:
the gateway saves its `STATUS`, flashes the other firmware, runs the job, flashes its own
firmware back and restores its settings, on every way out of the job, Stop included. The
job only ends after that. It adds about 25 s (a swap of both boards: 36 s for 20 packets).

- Only the boards in `FLASHABLE` are flashed, only with the files in `FIRMWARE`, one TX and one
  RX per board type, checked by md5 at startup. Each board is checked by `STATUS` after loading.
- pi09 is a Teensy 4.1 and the rest are 4.0, so a Pi always goes home to the file for its own
  board and role, not to a build of its own.
- The hex files stay in the LoRa_Sensing backup folder, not in this public repo.
- The first loader try usually fails and the second lands; up to four are made.
- Restore covers every setting `STATUS` reports, including `LNA`, `ACC`, `ERRATA` and `TEMP`,
  and compares them afterwards. Only the packet and sequence counters restart from 0.
- If the gateway dies mid-job, the board keeps the swapped firmware. The page shows
  `(own: rx)`, and the next job using that Pi takes it home, without its old settings.

**Leave it as you found it.** Each agent reads the board's `STATUS` first and, whatever
happens, puts back its frequency, PHY config, size/period/rate, gain settings and run
state — then reads
`STATUS` again and reports any field that differs (`boards_restored` in the summary). It
also refuses a serial port another process already has open.

## Several jobs, several receivers

- **Jobs run side by side** when they use different Pis and **different channels**. A Pi
  belongs to one job at a time. Two jobs whose channels overlap (centre ± BW/2) are
  refused, and the error suggests the nearest free frequency: their transmitters would
  collide, and since every TX board numbers its packets from its own counter, a receiver
  could not tell one job's packets from the other's.
- **Sharing a channel on purpose**: `"share_channel": true` (the page's *Share the channel*
  box) lets a job start on a channel a running job already uses, for interference tests.
  Both jobs record it (`spec.shared_with`). A packet carries no transmitter id, so while a
  channel is shared a receiver counts only packets with its job's SF/BW **and TX power**.
  Two sharing jobs with the same SF, BW and power can only be told apart by sequence
  number, which can overlap; `same_signature: true` and the panel say so.
- **A job is one broadcast**: one TX, up to 4 receivers, all on the same channel. Each
  receiver gets its own delivery rate, RSSI/SNR line and packet map.
- **Joining a running job**: `POST /api/jobs/<id>/receivers {"rx": "raspberrypi-05"}`, or
  **Add a receiver** on the job's panel. The Pi is loaded with RX firmware if needed, then
  listens. It is scored only on packets sent **after it started listening**: the TX's
  sequence number at that moment, on the gateway's clock (every event carries `gt`, the
  gateway time it arrived, so the Pis' clocks never have to agree). If it decodes an
  earlier packet, it is scored from that one instead. The map shows the packets before
  that as dashed cells.
- A joining receiver that fails does not fail the job. Its row shows the error.
- Custom RX firmware goes on every receiver the job **starts** with; a receiver that joins
  later runs the standard RX build.
- **The page** opens a panel for every running job by itself, other people's too, and a
  finished job's panel stays until closed. Click a job in **Recent jobs**, or "in a job" in
  the Pi table, to open its panel.

## A job

1. Validate: SF 7–12, BW 62.5/125/250/500 kHz, CR 4/5–4/8, 2–17 dBm, 902–928 MHz,
   6–255 bytes; the interval must exceed one packet's airtime + 20 ms (blank = auto,
   1.5 × airtime + 50 ms); every Pi enabled, online, right firmware, not busy; the
   channel free of other running jobs.
   **Stop after** either a **duration** (1–600 s) or a **packet count** (1–5000, at most
   600 s of sending).
2. Each RX agent starts and reports `ready`; only when all have does the TX agent start.
3. TX sends until the duration or count is reached — or until **Stop** is pressed —
   then reports the exact number sent from the firmware's sequence counter. The receivers keep
   listening 2 s longer so the last packet in flight is counted, then are stopped.
4. Summary, per receiver (`summary.receivers.<pi>`): delivered = unique CRC-ok sequence
   numbers it owed ÷ packets it owed (`owed`, from `seq_from`); CRC failures; RSSI / SNR /
   frequency error (min, mean, max). Plus packets sent, measured airtime, boards restored.

**The stop channel.** The agent is sent as a command argument (base64), not on stdin, so
stdin stays open as a control line: `stop` ends the job early, and EOF — the gateway or
the SSH connection dying — ends it too. Either way the agent's `finally` restores the
board, so a lost gateway cannot leave a radio transmitting.

## Custom firmware

A user can edit the TX or RX Arduino code on the page, compile it, and run it for one job.

1. **Edit:** `GET /api/source?role=tx|rx` loads the sketch from `<firmware>/source`.
2. **Compile:** `POST /api/compile` builds for the chosen Pi's board. Teensy 4.0 and 4.1 need
   different builds, so a build is refused on the wrong board.
3. **Run:** the job sends `custom_tx` and/or `custom_rx`. The gateway saves the board's
   `STATUS`, loads the build, runs the job, then flashes the board's own firmware back and
   restores its settings, Stop included.

- **Sandbox.** The compiler runs in the `lora-compile` container (`compile/Dockerfile`) with no
  network, a read-only root and only the sketch mounted. Otherwise an `#include` of a gateway
  file, such as its SSH key, would print that file into the compile log. Build the image once:
  `docker build -t lora-compile compile/`.
- **Keep the protocol.** The gateway drives the board with `STATUS`, `SET`, `START` and `STOP`, and
  `STATUS` must still answer with the right role, or the job fails and the board is restored.
- **No radio limits.** Custom code can ignore the page's limits on power, frequency and on-air
  time. Users are trusted, and each build keeps its source, hex, log and client address under
  `<results>/builds/<id>/`. The job's JSON names the build.
- **Needs repair.** If a restore fails, for example because the code broke USB, the Pi shows
  "needs repair" and is not offered for jobs, even after a gateway restart. Press the Teensy's
  button, then **Retry restore** (`POST /api/pis/<name>/repair`).

## The page, live

While a job runs the page polls once a second and fetches only the new log lines
(`?since=<pi>:<n>,…`), so a 10-minute run stays light.

- **Tiles:** packets sent, time elapsed, receivers; then one row per receiver with
  delivered %, CRC failures, mean RSSI and SNR (with range).
- **RSSI** and **SNR** per packet over time — two charts on one shared time axis, never one
  chart with two scales; one line per receiver, each in a fixed colour by its place in the
  job, with a legend and a name at the line's end. Hover snaps a crosshair to the nearest packet. CRC-failed
  packets are hollow rings. While running the axis spans the planned time; once finished
  it fits what was actually sent.
- **Packet map**, one per receiver: one cell per sequence number — received ✓, CRC failed !, lost ✕, sent but
  not yet seen — with an icon in each cell so state is never color alone.
- Raw logs per Pi, and a JSON download of the whole job.

API: `GET /api/pis[?refresh=1]`, `POST /api/jobs` (`rx` is a list), `GET /api/jobs`,
`POST /api/jobs/<id>/receivers`,
`GET /api/jobs/<id>[?since=<pi>:<n>,…]`, `POST /api/jobs/<id>/stop`,
`GET /api/jobs/<id>/download`, `GET /api/airtime?sf=&bw=&cr=&size=`, `GET /api/source?role=`,
`POST /api/compile`, `POST /api/pis/<name>/repair`.

## Reservations

`visible_pis()` in `gateway.py` decides which Pis a user sees and may use. Today it
returns all of them. When the AWS reservation record names the Pis a user booked, that one
function filters to them — nothing else in the gateway changes.

## One gateway per group of Pis (broker.py)

Since 2026-12-16 the lab machine runs `broker.py` on port 8080 instead of `gateway.py`.

1. A session opens `http://thinkpad-laptop:8080/` and ticks the Pis it wants (at least two).
2. The broker starts a separate `gateway.py` for that group on `127.0.0.1:8100+`, with
   `--pis <group> --hide-others`, and sends the session to `/g/<id>/`, which it proxies.
3. A group belongs to the session that made it (its tailnet address). A Pi is in at most
   one group. Other sessions see it as `in use by another session` and get a 404 on `/g/<id>/`.
4. It ends on **Release** (refused while a job runs) or after `--idle-min` (30) minutes with
   no request and no job. Group gateways outlive a broker restart and are re-adopted.
5. The air is shared: each group's gateway asks the broker (`127.0.0.1:8099/internal/live`)
   for other groups' running channels and refuses to overlap them unless the job shares the
   channel on purpose.

```bash
cd ~/lora-gateway/app && setsid nohup python3 broker.py --port 8080 \
  --pis raspberrypi-02,raspberrypi-03,raspberrypi-04,raspberrypi-05 \
  --ssh-key ~/.ssh/lora_gateway_ed25519 --firmware ~/lora-gateway/firmware \
  >> ../broker.log 2>&1 < /dev/null &
```
Group logs: `~/lora-gateway/results/groups/<id>.log`; the groups: `.../groups/groups.json`.

The terminal client is `lora_cli.py`, installed as `lora` in the LoRa image
(`lora pis | claim | run | jobs | show | save | stop | release | open`).
`GET /api/jobs/<id>?brief=1` returns a job's summary and live counts without its logs.
