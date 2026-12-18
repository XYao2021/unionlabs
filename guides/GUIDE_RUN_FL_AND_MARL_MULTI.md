# How to run FL and marl_multi, one terminal per role

This guide covers two algorithms:

- **fl**: a server and two clients. Each client sends its model to the server over the air, and the server sends the averaged model back over TCP.
- **marl_multi**: two agents share one channel to one access point (AP), and each one learns when to transmit.

Every role runs in its own terminal, so you can watch each one:

| Terminal | fl | marl_multi |
|---|---|---|
| 1 | **server**: test accuracy every round; the channel state of every chunk it receives, and its average per client per round | **slot clock**: the shared time slots |
| 2 | **client 0**: the status of its uplink, chunk by chunk | **AP**: the channel state of every burst, the verdict on every slot, and per-agent averages every 100 slots |
| 3 | **client 1**: the same, for client 1 | **agent 0**: each burst it sends, whether it was ACKed, and the uplink SNR the AP measured |
| 4 | (optional) **watch**: on-air time per client per round | **agent 1**: the same, for agent 1 |

**Channel state** means, for each burst the receiver demodulates:

| Field | What it is |
|---|---|
| `SNR` | symbol SNR estimated from the EVM, in dB (decision-directed: optimistic once symbols are decided wrongly) |
| `EVM` | error vector magnitude after equalisation, in % |
| `CFO` | carrier frequency offset between the two radios, in Hz |
| `peak` | preamble correlation peak (how strongly the burst was detected; the detection threshold is 15) |

Each part starts with a run that needs no radio, so you can check the software before touching hardware. The numbers are from the WINGS Lab N210 testbed, 2026-12-10.

---

## 0. Before you start

1. Open a terminal on the testbed host and go to the platform folder:
   ```bash
   cd ~/Desktop/unionlabs
   mkdir -p runs/marl               # your topology files, logs and models go here
   ```
   Keep everything for these experiments under `~/Desktop/unionlabs`, so you can open it from the desktop. `runs/` is in `.gitignore`, so files there that name your radios are never committed.
   To open more terminals: **File > New Window** in the terminal menu. Every new terminal must also `cd ~/Desktop/unionlabs` first.
2. Use the system Python for anything that imports torch. On this testbed the session venv's torch is a broken stub:
   ```bash
   /usr/bin/python3 -c 'import torch; print(torch.__version__)'
   ```
3. Find your radios and write down their IP addresses. N210 and X310 radios are opened by `addr=<IP>`. B210 radios are opened by `serial=<SERIAL>`.
   ```bash
   uhd_find_devices
   ```
   This guide uses these names:

   | Name in this guide | Role |
   |---|---|
   | `<SERVER_IP>` | FL server, or marl AP (receives) |
   | `<C0_IP>` | FL client 0, or marl agent 0 (transmits) |
   | `<C1_IP>` | FL client 1, or marl agent 1 (transmits) |

4. **Every node must run the same build.** The N210 fix (63-symbol preamble and `--tx-lead-us 64`) changed the waveform, so a node on an older build cannot talk to the others.
5. **Check that `/workspace` answers.** It is a network mount, and when it drops every command fails with `Transport endpoint is not connected`. See Troubleshooting.
   ```bash
   ls /workspace > /dev/null && echo ok
   ```

---

## Part A: Federated learning (fl)

### A1. Radio-free check: everything over TCP, one terminal per role

Start the server first, then the two clients a couple of seconds apart.

**Terminal 1: server**
```bash
./run.sh --algo fl --topology deploy/workspace/topologies/fl-star-tcp.jsonc --node srv --steps 3
```

**Terminal 2: client 0**
```bash
./run.sh --algo fl --topology deploy/workspace/topologies/fl-star-tcp.jsonc --node c0 --steps 3
```

**Terminal 3: client 1**
```bash
./run.sh --algo fl --topology deploy/workspace/topologies/fl-star-tcp.jsonc --node c1 --steps 3
```

- **Expect in terminal 1:** `[fl] server: FedAvg over 2 client(s)`, then `[fl] round 1: global test-acc=0.81...` up to round 3 (about 0.87).
- **Expect in terminals 2 and 3:** `[fl] client K: 30000 samples, IID ...`, then `[fl] client K round R: test-acc=...` after every round.
- Over TCP the channel cannot lose anything, so no `[channel]` lines appear yet.
- **If this fails:** fix it before trying radios. The problem is not in the RF path.

### A2. Choose the data split (optional)

The split is set with environment variables. Put the same ones in front of the command in **every** terminal:

| Variable | Values | Meaning |
|---|---|---|
| `FL_PARTITION` | `iid` (default), `label` | `label` gives each client different digits (non-IID). |
| `FL_SHARDS` | integer, default 2 | Label blocks per client. `1` gives the strongest skew: client 0 gets digits 0-4 and client 1 gets 4-9. |

```bash
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology deploy/workspace/topologies/fl-star-tcp.jsonc --node srv --steps 3   # terminal 1
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology deploy/workspace/topologies/fl-star-tcp.jsonc --node c0  --steps 3   # terminal 2
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology deploy/workspace/topologies/fl-star-tcp.jsonc --node c1  --steps 3   # terminal 3
```

- **Expect:** each client prints `NON-IID (1 label block(s) per client), digits ...`. The server prints 0.589, 0.717 and 0.781 for rounds 1-3.
- **If it does not:** the runner is loading another copy of the FL app. See Troubleshooting.

### A3. Write the over-the-air topology

Save this as `~/Desktop/unionlabs/runs/fl-star-radio-n210.jsonc` and fill in the three IPs. It names your radios, which is why it lives in `runs/` and is never committed.

```jsonc
{
  "schema": 1,
  "name": "fl-star-radio-n210",
  "algo": "fl",
  "description": "FL star on N210s: two clients transmit to the server over the air; replies over TCP.",
  "defaults": {
    "channel": "usrp", "steps": 2, "scheme": "QPSK", "fec": "turbo",
    "bytes_length": 1000, "max_attempts": 0, "quiet_phy": true,
    "det_mult": 5.0, "sync_threshold": 15.0, "ack_wireless": false
  },
  "nodes": [
    { "id": "srv", "role": "server", "host": "127.0.0.1",
      "ports": { "net": 5700, "ack": 5599 },
      "radio": { "device": "n210", "args": "addr=<SERVER_IP>",
                 "rx": { "ant": "RX2", "subdev": "A:0", "gain": 25, "freq_mhz": 2430.0 } } },
    { "id": "c0", "role": "client", "host": "127.0.0.1",
      "radio": { "device": "n210", "args": "addr=<C0_IP>",
                 "tx": { "ant": "TX/RX", "subdev": "A:0", "freq_mhz": 2430.0 } } },
    { "id": "c1", "role": "client", "host": "127.0.0.1",
      "radio": { "device": "n210", "args": "addr=<C1_IP>",
                 "tx": { "ant": "TX/RX", "subdev": "A:0", "freq_mhz": 2430.0 } } }
  ],
  "links": [
    { "from": "c0", "to": "srv", "medium": { "up": "wireless", "down": "tcp" } },
    { "from": "c1", "to": "srv", "medium": { "up": "wireless", "down": "tcp" } }
  ]
}
```

Notes on the fields:

- **subdev:** N210 needs `"subdev": "A:0"`. The default `A:A` is the B210 name, and UHD rejects it on an N210.
- **B210 instead of N210:** use `"device": "b210"`, `"args": "serial=<SERIAL>"` and `"subdev": "A:A"`.
- **Your own topology from prepare:** `./prepare.sh` writes a draft that already uses `addr=` for N210/X310. You only replace `REPLACE_ME_SOURCE_IP`.
- **Taking turns:** two wireless clients into one server take turns on the air automatically. The server gives each client a GO in turn, so the single receiver and ACK port serve both.

**How `run.sh` finds a topology.** `--topology` takes a path or a name.

- **A path** (anything with a `/`, as in the commands below) is read directly from that file.
- **A name** (for example `--topology fl-star-radio-n210`) is looked up in these folders, and the first match wins:
  1. `$UNION_TOPOLOGY_DIR`, if you set it;
  2. `/workspace/experiments/topologies`, the shared workspace. This is the platform's default home for topologies: it persists across sessions, and every testbed session sees it;
  3. the repo's own `deploy/workspace/topologies`.

To use your file by name from `runs/`, set the first folder in each terminal:
```bash
export UNION_TOPOLOGY_DIR=~/Desktop/unionlabs/runs
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology fl-star-radio-n210 --node srv --steps 6
```
`./run.sh topologies` lists every topology it can find, so you can check that yours shows up.

Putting the file in `/workspace/experiments/topologies` also works by name, with no variable to set. Two cautions: every session that mounts the workspace can read it, and your file names your radios. And if the workspace is disconnected, the name is not found there and the search moves on to the repo's folder.

### A4. Run 6 rounds over the air, non-IID, one terminal per role

Start them in this order: the server first, then client 0, then client 1 about 2 s later.

**Terminal 1: server** (receives both uplinks, averages, sends the model back)
```bash
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology ~/Desktop/unionlabs/runs/fl-star-radio-n210.jsonc --node srv --steps 6
```

**Terminal 2: client 0** (trains on its digits, sends its model over the air)
```bash
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology ~/Desktop/unionlabs/runs/fl-star-radio-n210.jsonc --node c0 --steps 6
```

**Terminal 3: client 1**
```bash
FL_PARTITION=label FL_SHARDS=1 ./run.sh --algo fl --topology ~/Desktop/unionlabs/runs/fl-star-radio-n210.jsonc --node c1 --steps 6
```

A model is 204 chunks of 1000 bytes at 1 Msym/s. The clients take turns, so in each round client 0's chunks arrive first and then client 1's. A round takes about 1-3 minutes.

**What terminal 1 (server) shows:**

```
[channel] radio #1    chunk 1/204  SNR 20.3 dB  EVM 9.7%  CFO -1277 Hz  peak 85  ok      <- every chunk received
[channel] radio #2    chunk 2/204  SNR 20.1 dB  EVM 9.8%  CFO -1123 Hz  peak 81  ok
...
[channel] round 1 client 0 uplink: 204 bursts, 204 ok, 0 lost; SNR mean .. dB (min .., max ..); EVM mean ..%; CFO mean .. Hz; on-air 29.1 s
...                                                                                         <- then client 1's chunks
[channel] round 1 client 1 uplink: 204 bursts, ...
    [fl] round 1: global test-acc=0.5887                                                    <- once per round
...
[channel] summary over radio: 2448 transfers, ... delivered (...%); SNR mean ... dB (min ..., max ...); EVM mean ...; CFO mean ...
```

- `ok` means the chunk passed CRC. `LOST` means it was demodulated but failed CRC; the client then sends it again.
- The `round R client K uplink` line is the average over that client's turn on the air in that round.
- **Only the per-round averages:** add `--channel-report summary` to the server's command. The per-chunk lines go, and the round lines and the final summary stay.

**What terminals 2 and 3 (clients) show:**

```
[fl] client 0: 30000 samples, NON-IID (1 label block(s) per client), digits 0,1,2,3,4, ...
[channel] radio #N  chunk k/204  after 1 attempt  ok        <- uplink status, one line per chunk
    [fl] client 0 round 1: test-acc=0.5887                  <- after the global model comes back
...
[channel] summary over radio: 1224 transfers, 1224 delivered (100.0%)
```

- `after A attempts` is how many times the chunk was sent before the server ACKed it. More than 1 means a retransmission.
- `LOST` means the client gave up on that chunk.
- A client waits silently while the other client has its turn on the air.
- The SNR, EVM and CFO of a client's uplink are measured at the receiver, so they appear in the server's terminal.

**Show more, or less, in any terminal** (add to the command):

| Option | Effect |
|---|---|
| `--phy-log on` | every modem line too: `[ACQ]`, `[SYNC]`, CFO, and so on |
| `--view full` | everything, including the server's `[radio-star] turn: client K on the air` and `AIRTIME` lines |
| `--channel-report summary` | only the end-of-run channel summary, no per-chunk lines |

**One-command alternative.** `./run.sh topology ~/Desktop/unionlabs/runs/fl-star-radio-n210.jsonc --steps 6` starts all three nodes from one terminal and prefixes each line with `srv |`, `c0 |` or `c1 |`.

### A5. Watch the on-air time (optional terminal 4)

The server writes the on-air time of each client in each round to its own debug log. Read the server's log, not just the newest log: until the first round ends, the newest log containing `AIRTIME` is an older run's.

```bash
grep -a AIRTIME $(ls -t ~/.unionlabs/logs/fl-node_srv-*.log | head -1)
```

- **`AIRTIME round=R client=K seconds=S`:** the time from the server's GO to the last chunk received. It includes radio start-up and ARQ retries.

### A6. Expected result (N210 testbed, 2026-12-10, non-IID, 6 rounds)

| round | 1 | 2 | 3 | 4 | 5 | 6 |
|---|---|---|---|---|---|---|
| global accuracy | 0.589 | 0.717 | 0.781 | 0.799 | 0.822 | 0.833 |
| c0 on-air (s) | 29.1 | 30.6 | 30.6 | 29.1 | 30.6 | 29.1 |
| c1 on-air (s) | 30.6 | 30.6 | 30.6 | 30.6 | 30.6 | 30.6 |

- Both clients delivered 1224/1224 chunks, every chunk after 1 attempt. The whole run took about 7 minutes.
- An earlier run that day, with a different pair of client radios, had the same accuracy but 37-94 s on air per client per round, from retransmissions.
- Accuracy matches the TCP run of the same split, so the radio path delivers the model intact.

### A7. Stop a run

Press Ctrl-C in each terminal. If something is left over:

```bash
pkill -f 'run.sh'; pkill -f run_algo.py; pkill -f sdr_system
```

---

## Part B: marl_multi, 2 agents and 1 AP

### B0. What to expect

The reward is +1 for a delivered packet and -0.5 for a transmission with no ACK. When both agents always have packets queued, they settle into **one agent transmitting all the time and the other almost never**. Three things are required:

- the throughput reward, `--objective 1`;
- full queues, `--pkt-int 1`;
- on radios, agents that decide in the same slot, `--frame-align`.

### B1. Radio-free, one process

```bash
./run.sh --algo marl_multi --role multi --agents 2 --steps 3000
```

- **What it shows:** the shared-slot model at light load. Neither agent takes over.
- **Last line:** `[channel] MAC ... P(transmit) per agent [...]`. On 2026-12-10: throughput 0.38/slot, collisions 0.20, P(transmit) per agent [0.95, 0.66].

### B2. Radio-free, decentralized: one role per terminal

In every terminal:
```bash
cd ~/Desktop/unionlabs/deploy/workspace/algorithms/marl_multi
```

**Terminal 1: the shared medium (mock)**
```bash
/usr/bin/python3 mock_medium.py --agents 2 --slots 2000
```

**Terminal 2: agent 0**
```bash
/usr/bin/python3 agent_node.py --mock --id 0 --slots 2000 --objective 1 --pkt-int 1
```

**Terminal 3: agent 1**
```bash
/usr/bin/python3 agent_node.py --mock --id 1 --slots 2000 --objective 1 --pkt-int 1
```

- **During the run:** every 50 slots each agent prints `deliv= wasted= tx= P(tx|idle)=`.
- **Expect:** by about slot 900 one agent reaches P≈1.00 and the other P≈0.01.
- **Default settings:** with `--objective 0 --pkt-int 3` neither agent takes over.

### B3. Over the air: one role per terminal, started in this order

In every terminal:
```bash
cd ~/Desktop/unionlabs/deploy/workspace/algorithms/marl_multi
```

The settings are the same for every terminal. Each value must match where it appears in more than one command:

- **Rates:** `--rx-rate`/`--sample-rate 2e6` with `--symbol-rate 1e6`. These are exact on the N210's 100 MHz clock.
- **Frequency:** `--rx-freq`/`--tx-freq 2430e6` on every node.
- **Slots:** `--slot-ms 150` on the clock, the AP and both agents.
- **Decode grace:** `--decode-grace-ms 1000` on the AP and both agents.

**Terminal 1: the slot clock**
```bash
/usr/bin/python3 slot_sync.py --agents 2 --slot-ms 150
```

**Terminal 2: the AP (receiver).** Wait until it is up, about 10 s.
```bash
/usr/bin/python3 ap_multi.py --agents 2 --scheme QPSK \
  --rx-args addr=<SERVER_IP> --rx-subdev A:0 --rx-ant RX2 \
  --rx-freq 2430e6 --rx-rate 2e6 --symbol-rate 1e6 --rx-gain 25 \
  --slot-host 127.0.0.1 --slot-ms 150 --decode-grace-ms 1000
```

**Terminal 3: agent 0**
```bash
/usr/bin/python3 agent_node.py --id 0 --slots 1000 --scheme QPSK \
  --tx-args addr=<C0_IP> --tx-subdev A:0 --tx-freq 2430e6 \
  --sample-rate 2e6 --symbol-rate 1e6 --tx-gain 70 \
  --objective 1 --pkt-int 1 --frame-align \
  --ap-host 127.0.0.1 --slot-host 127.0.0.1 --slot-ms 150 --decode-grace-ms 1000 \
  --out ~/Desktop/unionlabs/runs/marl/agent0.pt
```

**Terminal 4: agent 1.** Start it about 8 s after agent 0, so the radios don't open at the same moment.
```bash
/usr/bin/python3 agent_node.py --id 1 --slots 1000 --scheme QPSK \
  --tx-args addr=<C1_IP> --tx-subdev A:0 --tx-freq 2430e6 \
  --sample-rate 2e6 --symbol-rate 1e6 --tx-gain 70 \
  --objective 1 --pkt-int 1 --frame-align \
  --ap-host 127.0.0.1 --slot-host 127.0.0.1 --slot-ms 150 --decode-grace-ms 1000 \
  --out ~/Desktop/unionlabs/runs/marl/agent1.pt
```

What the two new options do:

- **`--decode-grace-ms 1000`:** a burst is decoded a few hundred ms after it is sent. With the grace, the AP judges each slot that much later, so a late decode still counts. Without it, about 79% of good bursts were counted as lost.
- **`--frame-align`:** an agent waits about 1.2 s for each verdict. Without alignment the agents drift onto different slots and never compete, and both learn to transmit all the time. With it, both decide on the same tick every 10 slots (1.5 s), so 1000 decisions take about 25 minutes.

### B4. What each terminal shows

**Terminal 1 (slot clock):** `agent connected (1/2)`, `(2/2)`, then `all 2 agents connected — ticking every 150 ms`. It stays quiet after that.

**Terminal 2 (AP):** the channel state of every burst it demodulates, then the verdict on each slot:

| Line | Meaning |
|---|---|
| `burst decoded from agent K   SNR 20.3 dB  EVM 9.7%  CFO -1277 Hz  peak 85` | a burst from agent K passed CRC, with its channel state |
| `burst NOT decoded (CRC fail)  SNR 6.9 dB  EVM 45.0%  ...` | a burst was detected but failed CRC: often two agents overlapping |
| `ACK sent -> agent K  (agent K total ACKs: n)  SNR ...` | agent K's burst was alone in its slot and decoded: delivered |
| `slot N COLLISION — agents [0, 1] transmitted` | both agents transmitted in the same slot: no ACK to either |
| `slot N: agent K transmitted alone but burst did NOT decode` | a real channel loss |

Every 100 slots (15 s), and once more at the end of the run, the AP prints the average channel state per agent (the numbers here only show the format):

```
[ap_multi] channel state over slots 300-399:
  agent 0            12 bursts  SNR mean 19.6 dB  EVM mean 10.5%  CFO mean -1100 Hz
  agent 1            48 bursts  SNR mean 20.3 dB  EVM mean 9.7%  CFO mean -1277 Hz
  CRC-fail bursts     7 bursts  SNR mean 6.9 dB  EVM mean 45.0%  CFO mean -900 Hz
```

**Terminals 3 and 4 (agents):** the uplink status of every burst, plus progress every 50 decisions. A delivered burst also shows the SNR and EVM the AP measured on it, carried back in the ACK:

```
[agent 0] burst sent -> ACK received (delivered, uplink SNR 20.3 dB EVM 9.7%)
[agent 0] burst sent -> NO ACK (waited 1.20s: collision or loss)
[agent 0  350/1000] deliv=.. wasted=.. tx=..  P(tx|idle)=0.87 P(tx|busy)=0.86
...
[agent 0] done. delivered=.. wasted=.. tx=..  learned P(tx|idle)=..
```

### B5. The same thing as one script

Use this when you do not need to watch each role live. Everything goes to log files.

```bash
cat > ~/Desktop/unionlabs/runs/marl_run.sh <<'EOF'
#!/bin/bash
# usage: AP=<SERVER_IP> A0=<C0_IP> A1=<C1_IP> bash ~/Desktop/unionlabs/runs/marl_run.sh 1000
N=${1:-1000}; D=~/Desktop/unionlabs/runs/marl; mkdir -p $D; rm -f $D/*.log
cd ~/Desktop/unionlabs/deploy/workspace/algorithms/marl_multi
/usr/bin/python3 slot_sync.py --agents 2 --slot-ms 150 > $D/slot.log 2>&1 &
sleep 1
/usr/bin/python3 ap_multi.py --agents 2 --scheme QPSK --rx-args addr=$AP --rx-subdev A:0 --rx-ant RX2 \
  --rx-freq 2430e6 --rx-rate 2e6 --symbol-rate 1e6 --rx-gain 25 \
  --slot-host 127.0.0.1 --slot-ms 150 --decode-grace-ms 1000 > $D/ap.log 2>&1 &
sleep 10
for i in 0 1; do
  A=$([ $i = 0 ] && echo $A0 || echo $A1)
  timeout $((N*3+300)) /usr/bin/python3 agent_node.py --id $i --slots $N --scheme QPSK \
    --tx-args addr=$A --tx-subdev A:0 --tx-freq 2430e6 --sample-rate 2e6 --symbol-rate 1e6 \
    --tx-gain 70 --objective 1 --pkt-int 1 --frame-align \
    --ap-host 127.0.0.1 --slot-host 127.0.0.1 --slot-ms 150 --decode-grace-ms 1000 \
    --out $D/agent$i.pt > $D/agent$i.log 2>&1 &
  sleep 8
done
wait %3 %4 2>/dev/null; sleep 2
pkill -f ap_multi.py; pkill -f slot_sync.py; pkill -f sdr_system
echo "=== done"; grep -ah 'done\.' $D/agent0.log $D/agent1.log
echo "AP: ACKs $(grep -ac 'ACK sent' $D/ap.log), collisions $(grep -ac COLLISION $D/ap.log), losses $(grep -ac 'did NOT' $D/ap.log)"
EOF
AP=<SERVER_IP> A0=<C0_IP> A1=<C1_IP> bash ~/Desktop/unionlabs/runs/marl_run.sh 1000 > ~/Desktop/unionlabs/runs/marl_run.out 2>&1 &
```

Results go to `~/Desktop/unionlabs/runs/marl/*.log`, and the summary to `~/Desktop/unionlabs/runs/marl_run.out`. To follow an agent's progress:

```bash
grep -a '^\[agent 0 ' ~/Desktop/unionlabs/runs/marl/agent0.log | grep -v 'burst sent' | tail -1
```

### B6. Expected result (N210 testbed, 2026-12-10, 1000 frames)

| | final P(transmit) | delivered / sent |
|---|---|---|
| agent 0 | 0.03 | 55 / 211 |
| agent 1 | 1.00 | 634 / 846 |

- AP totals: 689 ACKs, 143 collisions, 82 lone bursts that did not decode.
- The split starts around decision 300 and is complete by about 600.
- Which agent wins is random.

### B7. Stop a run

Press Ctrl-C in each terminal, agents first. If something is left over:

```bash
pkill -f agent_node.py; pkill -f ap_multi.py; pkill -f slot_sync.py; pkill -f sdr_system
```

---

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `/usr/bin/env: 'bash': Transport endpoint is not connected`, or a new terminal window says `Failed to execute child process "bash"` | The `/workspace` network mount (sshfs) has dropped, and a folder on it is in your `PATH`. Reconnect the session, or for this terminal only run `export PATH=$(echo "$PATH" \| tr : '\n' \| grep -v '^/workspace' \| paste -sd:)`. Topology paths work as usual. A topology name skips the dead workspace and is looked up in `$UNION_TOPOLOGY_DIR` and the repo's `topologies/` (see A3). |
| The remote desktop stays black, or noVNC hangs on "Connecting…" | Reload the session page and enter the VNC password again. If it still hangs, the desktop service in the container has stopped: start a new session. |
| `A:A is not a valid tx subdevice specification` | N210/X310 needs `"subdev": "A:0"` (topology) or `--tx-subdev A:0` / `--rx-subdev A:0` (scripts). |
| A radio fails to open when several start at once | Use `addr=<IP>`, not `serial=`, for N210/X310, and stagger the starts by a few seconds. |
| A client waits forever at the start (fl) | The server is not up. Start terminal 1 first, and check it has no error. |
| Clients do not print `NON-IID` | Set `FL_PARTITION`/`FL_SHARDS` in **every** terminal. If they are set, the runner is loading the FL app from the workspace copy, `/workspace/experiments/algorithms/fl/app.py`. Update that copy too. |
| Sync is found but nothing decodes | Make sure every node runs the same build. An old build sends the old preamble. |
| `ImportError` / torch errors | Run with `/usr/bin/python3`, not the session venv. |
| Bursts sync but almost every one is "lost" (marl) | Add `--decode-grace-ms 1000` to the AP **and** both agents. |
| Both marl agents end near P=1 | The agents are not competing. Add `--frame-align` to both agents, with `--objective 1 --pkt-int 1`. |
| `could not connect ACK socket` (fl) | Usually a previous run still holds the port. Run the A7 cleanup and start again. |
| The AIRTIME lines show an old run (A5) | Read the server's own log, `fl-node_srv-*.log`, as in A5, not the newest log in the folder. |
| The server shows `[fl]` lines but no `[channel]` lines | The platform on that host predates the per-burst channel state (2026-12-10). Update `union/console.py` and `union/phy_link.py`. |
| The marl AP shows no `burst decoded` lines, or agents show no uplink SNR | Update `ap_multi.py` on the AP host. An older AP still works with newer agents, and the reverse, just without the channel state. |
| `Correlation SNR = 0 dB` in a debug log | The N210's brute-force acquisition does not compute that figure. Use the `SNR` (from the EVM) in the `[channel]` lines. |
