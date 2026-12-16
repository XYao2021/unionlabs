#!/usr/bin/env python3
"""broker.py — the LoRa Gateway's front door: pick your Pis, get your own gateway.

    python3 broker.py --pis raspberrypi-02,raspberrypi-03,raspberrypi-04,raspberrypi-05 \\
        --ssh-key ~/.ssh/lora_gateway_ed25519 --firmware ~/lora-gateway/firmware

WHAT IT DOES
    1. A session opens the LoRa Gateway (this page, port 8080) and ticks the Pis it wants.
    2. The broker starts a SEPARATE gateway.py for that group, on its own local port
       (--base-port and up, bound to 127.0.0.1), limited to those Pis (--pis ... --hide-others).
    3. The session is sent to /g/<id>/, which the broker passes through to that gateway.
       Each group's gateway has its own jobs and sees only its own Pis.

WHO OWNS A GROUP. Every session joins the tailnet as its own device (lora-tailnet.sh), so
the request's source address names the session. A group belongs to the session that
created it; another session cannot open it, and a Pi is in at most one group.

WHY ONE PORT OUTSIDE. The tailnet policy lets sessions reach this page's port and
nothing else, so the group gateways are never exposed directly: their ports are local,
and /g/<id>/ is the only way in.

WHEN A GROUP ENDS. "Release" on its page (or `lora release`), refused while a job runs;
or after --idle-min with no request from its session and no job running. A job always
finishes first, so every board gets its own firmware back.

THE AIR IS SHARED. Groups hold different Pis but transmit into the same band, so each
group's gateway asks the broker (/internal/live) for the channels other groups are
using, and refuses to overlap them unless the job ticks Share the channel.

Standard library only, like gateway.py.
"""
import argparse
import http.client
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
from gateway import Fleet, full_name, PI_NAME            # noqa: E402

PAGE = os.path.join(HERE, "broker.html")
GROUP_PATH = re.compile(r"^/g/([0-9a-f]{6})(/.*)?$")


class Groups:
    def __init__(self, args):
        self.a = args
        self.lock = threading.Lock()
        self.dir = os.path.join(args.results, "groups")
        os.makedirs(self.dir, exist_ok=True)
        self.path = os.path.join(self.dir, "groups.json")
        self.g = {}                         # id -> {id, port, pis, client, pid, created, seen}
        self.procs = {}                     # id -> Popen (only those this broker started)
        if os.path.exists(self.path):       # re-adopt gateways that outlived a broker restart
            with open(self.path, encoding="utf-8") as f:
                for gid, g in json.load(f).items():
                    if alive(g["pid"]):
                        g["seen"] = time.time()
                        self.g[gid] = g
            self.save()

    def save(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump(self.g, f, indent=1)

    def owner_of(self, pi):
        return next((g for g in self.g.values() if pi in g["pis"]), None)

    def mine(self, client):
        return [g for g in self.g.values() if g["client"] == client]

    def free_port(self):
        used = {g["port"] for g in self.g.values()}
        return next(p for p in range(self.a.base_port, self.a.base_port + 200) if p not in used)

    def create(self, client, names, known):
        names = sorted(dict.fromkeys(full_name(n) for n in names if str(n).strip()),
                       key=lambda n: int(PI_NAME.match(n).group(1)) if PI_NAME.match(n) else 0)
        if len(names) < 2:
            raise ValueError("tick at least two Pis: one to transmit, one to receive")
        bad = [n for n in names if n not in known]
        if bad:
            raise ValueError(f"not a Pi this gateway can use: {', '.join(bad)}")
        with self.lock:
            taken = [n for n in names if self.owner_of(n)]
            if taken:
                raise ValueError(f"already in another gateway: {', '.join(taken)}")
            gid, port = uuid.uuid4().hex[:6], self.free_port()
            log = open(os.path.join(self.dir, f"{gid}.log"), "ab")
            cmd = [sys.executable, os.path.join(HERE, "gateway.py"),
                   "--host", "127.0.0.1", "--port", str(port), "--pis", ",".join(names),
                   "--hide-others", "--results", self.a.results,
                   "--peers", f"http://127.0.0.1:{self.a.internal_port}/internal/live?except={gid}"]
            if self.a.ssh_key:
                cmd += ["--ssh-key", self.a.ssh_key]
            if self.a.firmware:
                cmd += ["--firmware", self.a.firmware]
            # its own session: a broker restart does not take running jobs down with it
            p = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT,
                                 stdin=subprocess.DEVNULL, start_new_session=True, cwd=HERE)
            now = time.time()
            g = {"id": gid, "port": port, "pis": names, "client": client, "pid": p.pid,
                 "created": now, "seen": now}
            self.g[gid], self.procs[gid] = g, p
            self.save()
        for _ in range(40):                 # ready when its page answers
            if p.poll() is not None:
                break
            try:
                ask(port, "GET", "/api/jobs", timeout=2)
                return g
            except OSError:
                time.sleep(0.25)
        self.stop(gid, force=True)
        raise ValueError("the gateway for these Pis did not start; see "
                         f"{os.path.join(self.dir, gid + '.log')} on the gateway machine")

    def live_jobs(self, gid):
        """This group's running jobs (raises OSError if its gateway does not answer)."""
        _, body = ask(self.g[gid]["port"], "GET", "/api/jobs", timeout=5)
        return [j for j in json.loads(body)["jobs"] if j["state"] not in ("done", "failed")]

    def stop(self, gid, force=False):
        with self.lock:
            g = self.g.get(gid)
            if not g:
                return
            if not force:
                try:
                    if self.live_jobs(gid):
                        raise ValueError("a job is still running: stop it, wait until it "
                                         "shows done, then release")
                except OSError:
                    pass                    # not answering: nothing to protect
            try:
                os.killpg(g["pid"], signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
            p = self.procs.pop(gid, None)
            if p:
                try:
                    p.wait(10)
                except subprocess.TimeoutExpired:
                    p.kill()
            del self.g[gid]
            self.save()

    def reap(self):
        """Every minute: forget dead gateways; stop idle ones with no job running."""
        while True:
            time.sleep(60)
            for gid, g in list(self.g.items()):
                if not alive(g["pid"]):
                    self.stop(gid, force=True)
                elif time.time() - g["seen"] > self.a.idle_min * 60:
                    try:
                        self.stop(gid)
                        print(f"[broker] {gid} {g['pis']}: idle, released", flush=True)
                    except ValueError:
                        g["seen"] = time.time() - (self.a.idle_min - 5) * 60  # recheck in 5 min


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def ask(port, method, path, body=None, headers=None, timeout=60):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        c.request(method, path, body=body, headers=headers or {})
        r = c.getresponse()
        return r, r.read()
    finally:
        c.close()


def make_handler(groups, fleet):
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.0"

        def log_message(self, fmt, *a):
            pass

        def send(self, code, body, ctype="application/json", extra=None):
            data = body if isinstance(body, bytes) else (
                json.dumps(body).encode() if ctype == "application/json" else body.encode())
            self.send_response(code)
            self.send_header("Content-Type", ctype + "; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(data)

        @property
        def client(self):
            return self.client_address[0]

        def body(self):
            n = int(self.headers.get("Content-Length", 0))
            return json.loads(self.rfile.read(min(n, 10000)) or b"{}")

        def pis(self):
            mine = {g["id"] for g in groups.mine(self.client)}
            out = []
            for p in fleet.tailnet():
                if not fleet.allowed(p["name"]):
                    continue
                g = groups.owner_of(p["name"])
                out.append({"name": p["name"], "online": p["online"],
                            "repair": p["name"] in fleet_repairs(groups.a.results),
                            "group": None if not g else g["id"] if g["id"] in mine else "other"})
            return out

        # ── /g/<id>/... -> that group's gateway ──
        def proxy(self, method):
            m = GROUP_PATH.match(urlparse(self.path).path)
            g = groups.g.get(m.group(1))
            if not g or g["client"] != self.client:
                return self.send(404, "<p>No such gateway, or it belongs to another session. "
                                      "<a href='/'>Pick your Pis</a></p>", "text/html")
            if m.group(2) is None:
                return self.send(301, b"", "text/plain", {"Location": f"/g/{g['id']}/"})
            g["seen"] = time.time()
            rest = self.path[len(f"/g/{g['id']}"):]
            n = int(self.headers.get("Content-Length", 0) or 0)
            data = self.rfile.read(n) if n else None
            hdr = {k: self.headers[k] for k in ("Content-Type",) if self.headers.get(k)}
            try:
                r, out = ask(g["port"], method, rest, data, hdr)
            except OSError:
                return self.send(502, {"error": "this gateway is not answering; release it "
                                                "and open a new one"})
            extra = {k: r.getheader(k) for k in ("Content-Disposition", "Location")
                     if r.getheader(k)}
            ctype = (r.getheader("Content-Type") or "application/json").split(";")[0]
            return self.send(r.status, out, ctype, extra)

        def do_GET(self):
            u = urlparse(self.path)
            if u.path.startswith("/g/"):
                return self.proxy("GET")
            if u.path == "/":
                with open(PAGE, encoding="utf-8") as f:
                    return self.send(200, f.read(), "text/html")
            if u.path == "/api/pis":
                return self.send(200, {"pis": self.pis(), "idle_min": groups.a.idle_min,
                                       "groups": [pub(g) for g in groups.mine(self.client)]})
            m = re.match(r"^/api/groups/([0-9a-f]{6})$", u.path)
            if m:
                g = groups.g.get(m.group(1))
                if not g or g["client"] != self.client:
                    return self.send(404, {"error": "no such gateway"})
                g["seen"] = time.time()
                return self.send(200, pub(g))
            if u.path == "/api/groups":
                return self.send(200, {"groups": [pub(g) for g in groups.mine(self.client)]})
            if u.path == "/internal/live":
                return self.internal_live(u)
            return self.send(404, {"error": "not found"})

        def internal_live(self, u):
            # only the group gateways on this machine ask this
            if self.client not in ("127.0.0.1", "::1"):
                return self.send(404, {"error": "not found"})
            skip = (re.search(r"except=([0-9a-f]+)", u.query or "") or [None, None])[1]
            live = []
            for gid in list(groups.g):
                if gid == skip:
                    continue
                try:
                    live += [{"freq_mhz": j["spec"]["freq_mhz"], "bw": j["spec"]["bw"]}
                             for j in groups.live_jobs(gid)]
                except (OSError, KeyError, ValueError):
                    pass
            return self.send(200, {"live": live})

        def do_POST(self):
            path = urlparse(self.path).path
            if path.startswith("/g/"):
                return self.proxy("POST")
            try:
                if path == "/api/groups":
                    b = self.body()
                    names = b.get("pis") or []
                    if isinstance(names, str):
                        names = [x for x in re.split(r"[,\s]+", names) if x]
                    known = {p["name"] for p in self.pis()}
                    g = groups.create(self.client, names, known)
                    return self.send(200, dict(pub(g), url=f"/g/{g['id']}/"))
                m = re.match(r"^/api/groups/([0-9a-f]{6})/release$", path)
                if m:
                    g = groups.g.get(m.group(1))
                    if not g or g["client"] != self.client:
                        return self.send(404, {"error": "no such gateway"})
                    groups.stop(g["id"])
                    return self.send(200, {"released": g["pis"]})
            except ValueError as e:
                return self.send(400, {"error": str(e)})
            return self.send(404, {"error": "not found"})

    return H


def pub(g):
    return {"id": g["id"], "pis": g["pis"], "url": f"/g/{g['id']}/", "created": g["created"]}


def fleet_repairs(results):
    try:
        with open(os.path.join(results, "needs_repair.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", default=None,
                    help="address to bind (default: this machine's Tailscale IPv4)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--internal-port", type=int, default=8099,
                    help="127.0.0.1 port the group gateways ask for other groups' channels")
    ap.add_argument("--base-port", type=int, default=8100,
                    help="first local port for the group gateways")
    ap.add_argument("--pis", required=True, help="comma-separated Pis sessions may pick from")
    ap.add_argument("--ssh-key", default=None)
    ap.add_argument("--firmware", default=None)
    ap.add_argument("--results", default=os.path.expanduser("~/lora-gateway/results"))
    ap.add_argument("--idle-min", type=int, default=30,
                    help="release a group after this long with no request and no job")
    a = ap.parse_args()
    host = a.host or subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                                    text=True).stdout.split()[0]
    fleet = Fleet(enabled=[full_name(x) for x in a.pis.split(",") if x.strip()])
    groups = Groups(a)
    H = make_handler(groups, fleet)
    threading.Thread(target=groups.reap, daemon=True).start()
    inner = ThreadingHTTPServer(("127.0.0.1", a.internal_port), H)
    threading.Thread(target=inner.serve_forever, daemon=True).start()
    print(f"[broker] http://{host}:{a.port}/   groups on 127.0.0.1:{a.base_port}+   "
          f"{len(groups.g)} re-adopted", flush=True)
    ThreadingHTTPServer((host, a.port), H).serve_forever()


if __name__ == "__main__":
    main()
