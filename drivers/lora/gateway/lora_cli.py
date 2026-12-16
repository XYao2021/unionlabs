#!/usr/bin/env python3
"""lora — the LoRa Gateway from a terminal, with the same short summary as the page.

    lora pis                                  the Pis: free, yours, or someone else's
    lora claim pi02 pi03                      get your own gateway for these Pis
    lora run --tx pi02 --rx pi03 --sf 9 --secs 60
    lora jobs                                 your recent jobs, one line each
    lora show <job>                           one job's result table
    lora save <job> [-o FILE]                 the full record (every packet), as JSON
    lora stop <job>
    lora release                              give the Pis back
    lora open                                 the page of your gateway, to open in the browser

Pi names: pi02, 02 or raspberrypi-02. Gateway: $LORA_GATEWAY, else
/etc/unionlabs/lora-gateway, else http://thinkpad-laptop:8080. Inside a session it goes
through the tailnet proxy 127.0.0.1:1055 by itself ($LORA_PROXY to override).
"""
import argparse
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request

DONE = ("done", "failed")


# ─────────────────────────────────────────────── talking to the gateway ──
def base_url():
    u = os.environ.get("LORA_GATEWAY")
    if not u:
        try:
            with open("/etc/unionlabs/lora-gateway") as f:
                u = f.read().strip()
        except OSError:
            u = "http://thinkpad-laptop:8080"
    return u.rstrip("/")


def opener():
    proxy = os.environ.get("LORA_PROXY")
    if proxy is None:
        try:                                  # the session's tailnet proxy, if it is there
            socket.create_connection(("127.0.0.1", 1055), timeout=0.5).close()
            proxy = "http://127.0.0.1:1055"
        except OSError:
            proxy = ""
    return urllib.request.build_opener(
        urllib.request.ProxyHandler({"http": proxy} if proxy else {}))


OPEN = None


def call(method, path, body=None, raw=False):
    global OPEN
    OPEN = OPEN or opener()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base_url() + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    try:
        with OPEN.open(req, timeout=60) as r:
            out = r.read()
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error")
        except ValueError:
            msg = None
        die(msg or f"the gateway said {e.code}")
    except (urllib.error.URLError, OSError) as e:
        die(f"cannot reach the gateway at {base_url()} ({getattr(e, 'reason', e)}).\n"
            f"  In a session: wait ~20 s after the desktop opens; see /tmp/lora-tailnet.log")
    return out if raw else json.loads(out)


def die(msg):
    print(f"lora: {msg}", file=sys.stderr)
    sys.exit(1)


def short(n):
    return re.sub(r"^raspberrypi-", "pi", n)


def full(n):
    m = re.match(r"^(?:raspberrypi-|pi)?0*(\d+)$", n.strip())
    if not m:
        die(f"{n!r} is not a Pi name (try pi02)")
    return f"raspberrypi-{int(m.group(1)):02d}"


def names(args):
    out = []
    for a in args:
        out += [full(x) for x in re.split(r"[,\s]+", a) if x]
    return out


def my_group(required=True):
    gs = call("GET", "/api/groups")["groups"]
    if not gs:
        if required:
            die("you have no Pis yet: `lora claim pi02 pi03` first (`lora pis` lists them)")
        return None
    if len(gs) > 1:
        want = os.environ.get("LORA_GROUP")
        g = next((g for g in gs if g["id"] == want), None)
        if not g:
            die("you have several gateways; pick one with LORA_GROUP=<id>: "
                + ", ".join(f"{g['id']} ({' '.join(map(short, g['pis']))})" for g in gs))
        return g
    return gs[0]


def g_call(g, method, path, body=None, raw=False):
    return call(method, f"/g/{g['id']}{path}", body, raw)


def table(rows, head):
    w = [max(len(str(x)) for x in col) for col in zip(head, *rows)]
    for r in [head] + rows:
        print("  ".join(str(x).ljust(n) for x, n in zip(r, w)).rstrip())


# ─────────────────────────────────────────────────────────── commands ──
def cmd_pis(a):
    d = call("GET", "/api/pis")
    g = next(iter(d["groups"]), None)
    detail = {}
    if g:                                     # what your own Pis' boards are doing
        for p in g_call(g, "GET", "/api/pis")["pis"]:
            detail[p["name"]] = p
    rows = []
    for p in d["pis"]:
        q = detail.get(p["name"], {})
        if p["group"] == "other":
            st = "in use by another session"
        elif p["group"]:
            st = ("busy, in a job" if q.get("busy") else
                  "yours, ready" if q.get("access") == "ok" and q.get("role") else
                  f"yours, {q.get('access') or q.get('error') or 'checking'}")
        elif p["repair"]:
            st = "needs repair"
        else:
            st = "free" if p["online"] else "offline"
        rows.append([short(p["name"]), st, q.get("role") or ""])
    table(rows, ["PI", "STATE", "ROLE NOW"])
    free = [short(p["name"]) for p in d["pis"] if p["online"] and not p["group"] and not p["repair"]]
    if not g and len(free) >= 2:
        print(f"\nclaim the ones you want, e.g.:  lora claim {' '.join(free[:2])}")
    elif not g:
        print("\nfewer than two Pis are free right now")


def cmd_claim(a):
    r = call("POST", "/api/groups", {"pis": names(a.pis)})
    print(f"your gateway: {' '.join(map(short, r['pis']))}")
    print(f"  page: {base_url()}{r['url']}")
    print(f"  next: lora run --tx {short(r['pis'][0])} --rx {short(r['pis'][1])} --secs 60")


def cmd_release(a):
    g = my_group()
    r = call("POST", f"/api/groups/{g['id']}/release")
    print(f"released: {' '.join(map(short, r['released']))}")


def cmd_open(a):
    g = my_group()
    print(f"{base_url()}{g['url']}")


def cmd_run(a):
    g = my_group()
    body = {"tx": full(a.tx), "rx": names([a.rx]), "sf": a.sf, "bw": int(a.bw * 1000),
            "cr": a.cr, "pow": a.pow, "freq_mhz": a.freq, "size": a.size,
            "period_ms": a.interval or "", "share_channel": a.share}
    if a.packets:
        body.update(stop_by="packets", count=a.packets)
    else:
        body.update(stop_by="seconds", duration_s=a.secs)
    job = g_call(g, "POST", "/api/jobs", body)
    jid = job["id"]
    s = job["spec"]
    print(f"job {jid}: {short(s['tx'])} -> {', '.join(map(short, s['rx']))}   {settings(s)}")
    print(f"  {s['airtime_ms']} ms on air, one packet every {s['period_ms']} ms, "
          f"about {expected(s)} packets.  Ctrl-C stops it early.")
    watch(g, jid)


def expected(s):
    return s.get("count") or s.get("count_expected") or "?"


def settings(s):
    return (f"SF{s['sf']}  {s['bw'] / 1000:g} kHz  4/{s['cr']}  {s['pow']} dBm  "
            f"{s['freq_mhz']} MHz  {s['size']} B")


def watch(g, jid):
    tty, t0, last, stopping = sys.stdout.isatty(), time.time(), None, False
    while True:
        try:
            v = g_call(g, "GET", f"/api/jobs/{jid}?brief=1")
            line = progress(v, time.time() - t0)
            if tty:
                print("\r" + line.ljust(100)[:max(len(line), 100)], end="", flush=True)
            elif v["state"] != last:
                print(line, flush=True)
            last = v["state"]
            if v["state"] in DONE:
                break
            time.sleep(1)
        except KeyboardInterrupt:
            if stopping:
                print("\nlora: left the job running; `lora show " + jid + "` later")
                return
            stopping = True
            g_call(g, "POST", f"/api/jobs/{jid}/stop")
            print("\n  stopping: the receivers finish, the boards get their firmware back "
                  "(Ctrl-C again to leave it)")
    if tty:
        print()
    result(v)
    print(f"\n  full record: lora save {jid}")


def progress(v, el):
    st, live = v["state"], v.get("live") or {}
    sent = live.get("sent") or 0
    out = f"  [{el:4.0f}s] {st[:28]:<28}"
    if sent:
        out += f" sent {sent}/{expected(v['spec'])}"
        for n, r in live.get("receivers", {}).items():
            out += f"   {short(n)} {r['crc_ok']} ({min(100, 100 * r['crc_ok'] / sent):.0f}%)"
    return out


def result(v):
    s, sm = v["spec"], v.get("summary") or {}
    print(f"job {v['id']}  {v['state'].upper()}   {short(v['tx'])} -> "
          f"{', '.join(map(short, v['rx']))}   {settings(s)}")
    if v.get("error"):
        print(f"  error: {v['error']}")
    if sm.get("sent") is not None:
        print(f"  sent {sm['sent']} packets" + ("  (stopped early)" if v.get("stop_requested") else ""))
    rows = []
    for n, r in (sm.get("receivers") or {}).items():
        def mean(k, unit):
            return f"{r[k]['mean']} {unit}" if r.get(k) else "-"
        deliv = (f"{r['received_crc_ok']}/{r['owed']}  {100 * r['pdr']:.1f}%"
                 if r.get("pdr") is not None else "-")
        rows.append([short(n) + (" (joined)" if r.get("joined") else ""), deliv, r["crc_fail"],
                     mean("rssi_dbm", "dBm"), mean("snr_db", "dB")])
    if rows:
        print()
        table(rows, ["RECEIVER", "DELIVERED", "CRC FAIL", "RSSI MEAN", "SNR MEAN"])
    bad = [short(n) for n, ok in (sm.get("boards_restored") or {}).items() if ok is False]
    if bad:
        print(f"\n  NOT restored: {', '.join(bad)} -- ask the lab to press the Teensy's button")


def cmd_jobs(a):
    g = my_group()
    js = g_call(g, "GET", "/api/jobs")["jobs"]
    rows = []
    for j in js:
        rec = (j.get("summary") or {}).get("receivers") or {}
        deliv = " ".join(f"{short(n)} {round(100 * r['pdr'])}%" if r.get("pdr") is not None
                         else f"{short(n)} -" for n, r in rec.items())
        s = j["spec"]
        rows.append([j["id"], f"{short(j['tx'])}->{','.join(map(short, j['rx']))}",
                     s["freq_mhz"], f"SF{s['sf']}/{s['bw'] // 1000}k/{s['pow']}dBm",
                     j["state"][:24], deliv or "-"])
    if rows:
        table(rows, ["JOB", "TX->RX", "MHZ", "SETTINGS", "STATE", "DELIVERED"])
    else:
        print("no jobs yet:  lora run --tx pi02 --rx pi03 --secs 60")


def cmd_show(a):
    g = my_group()
    v = g_call(g, "GET", f"/api/jobs/{a.job}?brief=1")
    if v["state"] not in DONE:
        print(progress(v, time.time() - v["created"]))
    else:
        result(v)


def cmd_save(a):
    g = my_group()
    data = g_call(g, "GET", f"/api/jobs/{a.job}/download", raw=True)
    out = a.o or f"job-{a.job}.json"
    with open(out, "wb") as f:
        f.write(data)
    print(f"saved {out} ({len(data) // 1024} KB)")


def cmd_stop(a):
    g = my_group()
    g_call(g, "POST", f"/api/jobs/{a.job}/stop")
    print("stop requested; `lora show " + a.job + "` shows when it is done")


def main():
    ap = argparse.ArgumentParser(prog="lora", description=__doc__.split("\n")[0],
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="\n".join(__doc__.split("\n")[2:12]))
    sub = ap.add_subparsers(dest="cmd", metavar="COMMAND")
    sub.add_parser("pis", help="list the Pis")
    p = sub.add_parser("claim", help="get your own gateway for these Pis")
    p.add_argument("pis", nargs="+", help="e.g. pi02 pi03")
    sub.add_parser("release", help="give your Pis back")
    sub.add_parser("open", help="print your gateway page's address")
    p = sub.add_parser("run", help="run a job and show its result")
    p.add_argument("--tx", required=True, help="the transmitting Pi, e.g. pi02")
    p.add_argument("--rx", required=True, help="receiving Pi(s), e.g. pi03 or pi03,pi04")
    p.add_argument("--sf", type=int, default=9, help="spreading factor 7-12 (9)")
    p.add_argument("--bw", type=float, default=125, help="bandwidth, kHz: 62.5/125/250/500 (125)")
    p.add_argument("--cr", type=int, default=5, help="coding rate 4/5..4/8, give 5-8 (5)")
    p.add_argument("--pow", type=int, default=10, help="TX power, dBm 2-17 (10)")
    p.add_argument("--freq", type=float, default=915, help="MHz 902-928 (915)")
    p.add_argument("--size", type=int, default=16, help="payload bytes 6-255 (16)")
    p.add_argument("--interval", type=int, default=None, help="ms between packets (auto)")
    p.add_argument("--secs", type=float, default=60, help="run this long (60)")
    p.add_argument("--packets", type=int, default=None, help="or: send this many packets")
    p.add_argument("--share", action="store_true", help="share the channel on purpose")
    sub.add_parser("jobs", help="your recent jobs")
    for n, h in (("show", "one job's result"), ("save", "the full JSON record"),
                 ("stop", "stop a running job")):
        p = sub.add_parser(n, help=h)
        p.add_argument("job")
        if n == "save":
            p.add_argument("-o", default=None, help="file name (job-<id>.json)")
    a = ap.parse_args()
    if not a.cmd:
        ap.print_help()
        return
    globals()["cmd_" + a.cmd](a)


if __name__ == "__main__":
    main()
