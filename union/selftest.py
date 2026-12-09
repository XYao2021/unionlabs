#!/usr/bin/env python3
"""
selftest.py — does this installation actually work?

Runs every experiment over every PHY that needs no hardware, and prints one pass/fail
table. Nothing here touches a radio, so it is safe to run anywhere, any time — on a
fresh clone it is the first thing to run, and after a change it is the thing that says
whether you broke something.

    ./run.sh selftest             # the standard sweep (~1 min)
    ./run.sh selftest --quick     # one experiment per PHY (~15 s)
    ./run.sh selftest --full      # + every role, every topology (~4 min)

Exit code is 0 when everything passed, 1 otherwise, so CI can use it directly.

WHAT IT DOES NOT COVER: anything needing hardware — the LoRa serial/spi backends, the
USRP radio roles, and the two-host role split. Those are listed as SKIPPED with the
reason, so the output never implies more coverage than it has.
"""
import argparse
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)

GREEN, RED, YEL, DIM, OFF = "\033[32m", "\033[31m", "\033[33m", "\033[2m", "\033[0m"
if not sys.stdout.isatty():
    GREEN = RED = YEL = DIM = OFF = ""


def experiments():
    """Every algorithm folder that has an app.py (so not _shared or _template)."""
    root = os.path.join(REPO, "deploy", "workspace", "algorithms")
    return sorted(n for n in os.listdir(root)
                  if not n.startswith("_")
                  and os.path.isfile(os.path.join(root, n, "app.py")))


# How each experiment wants to be run, when its default (loopback) is not right.
ROLE_OVERRIDE = {
    "marl_multi":  ["--role", "multi", "--steps", "40"],
    "aircomp_ajou": ["--role", "aircomp", "--agents", "4", "--steps", "2"],
    "dl":          ["--role", "gossip", "--agents", "3", "--steps", "2"],
}

# Keep the models small so a full sweep stays under a minute. And point algorithm
# and topology resolution at the REPO, not /workspace: selftest asks "does THIS
# installation work", and the persistent /workspace can hold a stale seed that
# would make a shipped experiment skip or fail against code that is actually fine.
# (The /workspace re-seed itself is covered separately by test_workspace_seed.)
# UNION_VIEW=full: these checks read a failed run's output for the reason it failed
# (a missing package, the pyphy diagnosis), which the user view sends to a log file.
# The user view itself is checked separately, by _console_check.
SMALL = {"FL_HIDDEN": "8", "DL_HIDDEN": "8", "UNION_VIEW": "full",
         "UNION_ALGO_DIR": os.path.join(REPO, "deploy", "workspace", "algorithms"),
         "UNION_TOPOLOGY_DIR": os.path.join(REPO, "deploy", "workspace", "topologies")}


def run(args, timeout=600):
    env = dict(os.environ, **SMALL)
    t0 = time.time()
    try:
        p = subprocess.run([os.path.join(REPO, "run.sh")] + args, cwd=REPO, env=env,
                           capture_output=True, text=True, timeout=timeout)
        return p.returncode == 0, time.time() - t0, (p.stderr or p.stdout)
    except subprocess.TimeoutExpired:
        return False, time.time() - t0, f"timed out after {timeout}s"


# An experiment that needs torch, cv2 or the compiled pyphy extension cannot run if
# they are not installed. That is a missing OPTIONAL dependency, not a broken install
# — reporting it as FAILED sends a newcomer hunting a bug that does not exist.
MISSING_DEP = [
    # numpy first: the whole PHY layer imports it, so when it is absent every single
    # check fails with the same ImportError and the summary's parting hint used to
    # blame the pyphy extension -- the wrong remedy, loudly, 20 times over. Naming it
    # turns that cascade into one clear reason. (This is the same mistake the pyphy
    # entry below made for years; see its comment.)
    ("No module named 'numpy'",  "numpy not installed for THIS Python "
                                 "(python3 -m pip install numpy) — the PHY layer "
                                 "cannot import without it"),
    ("No module named 'torch'",  "torch not installed (pip install torch)"),
    ("No module named 'cv2'",    "opencv not installed (pip install opencv-python-headless)"),
    ("No module named 'networkx'", "networkx not installed"),
    # Say only what is known. This fires on any output mentioning pyphy, and for a
    # long time it asserted the extension was "not built for this Python" when it
    # was built correctly and simply was not on the path -- sending people to
    # rebuild something that already worked. phy_link now looks in
    # drivers/usrp/bindings/ itself, so reaching here means a real absence or a
    # real mismatch, and phy_link's own message distinguishes them.
    # NOT the bare word "pyphy". Matching that turned any output which merely NAMED
    # the backend into a dependency skip -- a run_algo note saying "this run uses pyphy
    # backend, where they would be refused" made a whole failing suite report as
    # skipped, so the failure it was reporting went unseen and the suite silently
    # stopped being covered. A skip must be evidence the extension is absent, not
    # evidence something mentioned it, so these are the phrases an actual absence
    # produces.
    ("No module named 'pyphy'",  "pyphy extension unavailable — run --channel usrp "
                                 "directly for the reason (drivers/usrp/bindings/build.sh)"),
    ("pyphy extension",          "pyphy extension unavailable — run --channel usrp "
                                 "directly for the reason (drivers/usrp/bindings/build.sh)"),
    ("cannot import pyphy",      "pyphy extension unavailable — run --channel usrp "
                                 "directly for the reason (drivers/usrp/bindings/build.sh)"),
]


def missing_dependency(output):
    """-> a human reason if this failed only because something is not installed."""
    for needle, reason in MISSING_DEP:
        if needle in output:
            if needle == "pyphy":
                # phy_link has ALREADY worked out which of the two problems this is
                # -- nothing built, or built for a different Python -- and printed the
                # versions that prove it. Printing a canned "run build.sh" over the top
                # of that is worse than saying nothing: it names a remedy that is wrong
                # whenever the extension is present but mismatched, and someone then
                # rebuilds a file that was never missing while the real cause goes
                # unread. Carry phy_link's own diagnosis up instead.
                d = re.search(r"Diagnosis:\s*(.+)", output)
                if d:
                    py = re.search(r"Your Python:\s*(\S+)", output)
                    built = re.search(r"Built here:\s*(.+)", output)
                    msg = f"pyphy: {d.group(1).strip()}"
                    if py:
                        msg += f" | this Python {py.group(1)}"
                    if built:
                        msg += f", built {built.group(1).strip()}"
                    return msg
            return reason
    return None


def why(output):
    """The one line from a failure that actually explains it."""
    for line in reversed(output.strip().splitlines()):
        s = line.strip()
        if s and not s.startswith(("File ", "  ", "Traceback")):
            return s[:90]
    return "(no output)"


def _topology_check(name, args, timeout=300):
    """Run a whole topology the way an experiment really runs: one PROCESS per node,
    started by run.sh, wired only by the file. Nothing else in this sweep exercises the
    multi-process path — a topology that resolves correctly can still fail to connect,
    and that is exactly the failure a testbed session hits."""
    print(f"    {name:<26} ", end="", flush=True)
    t0 = time.time()
    env = dict(os.environ, **SMALL)
    try:
        p = subprocess.run([os.path.join(REPO, "run.sh"), "topology", name] + args,
                           cwd=REPO, env=env, capture_output=True, text=True,
                           timeout=timeout)
        out, dt = (p.stdout or "") + (p.stderr or ""), time.time() - t0
        ok = p.returncode == 0 and "all nodes finished" in out
    except subprocess.TimeoutExpired:
        out, dt, ok = f"timed out after {timeout}s", time.time() - t0, False
    if ok:
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s{OFF}")
        return None
    dep = missing_dependency(out)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}  {why(out)}")
    return (name, why(out))


def _topology_flag_check():
    """Does a topology FILE reach the objects it configures? Same standard as the CLI."""
    print(f"    {'topology files reach targets':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_topology.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+)/(\d+) topology paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(2) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in r.stdout.splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("topology paths", "a setting in a topology file no longer reaches its target")


def _radio_flag_check():
    """radio.sh emits tuned defaults; a caller's flag must REPLACE one, not duplicate it
    (the modem refuses a repeated option). Same standard test_flags.py holds run.sh to."""
    print(f"    {'radio.sh flags override':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_radio_flags.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) radio\.sh override paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[:4]:
        print(f"      {line}")
    return ("radio.sh flags", "a radio.sh flag no longer overrides the wrapper default")


def _calibration_check():
    """The sync-threshold calibration's parser and formula, against a synthetic
    receiver log. The modem's output format and the clamp math both live in
    calibrate_sync.py; if either drifts, a calibration would quietly compute
    nonsense from a healthy link — this catches that without radios."""
    print(f"    {'sync calibration math':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(REPO, "drivers", "usrp",
                                                     "python", "calibrate_sync.py"),
                        "--self-test"], cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) scenarios checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} scenarios){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[-3:]:
        print(f"      {line}")
    return ("sync calibration", "calibrate_sync.py no longer parses the modem's "
                                "output or computes the documented threshold")


def _console_check():
    """The user view: the terminal shows the algorithm and the channel and nothing
    else, the log keeps everything, and no error is ever hidden (union/console.py)."""
    print(f"    {'user view (console)':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_console.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) console paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("user view", "the terminal shows platform output, hides the algorithm's, "
                         "or hides an error")


def _workspace_seed_check():
    """init-workspace.sh seeds and refreshes the persistent /workspace: stale seeds
    updated, edits protected, and — the bug that would hit every session start — it
    must not abort under set -e on the FORCE-unset path. Runs only in a session, so
    exercise it here against a temp ROOT."""
    print(f"    {'workspace seed/refresh':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_workspace_seed.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) workspace-seed paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[-4:]:
        print(f"      {line}")
    return ("workspace seed", "init-workspace.sh no longer seeds/refreshes correctly "
                              "or aborts under set -e")


def _prepare_publish_check():
    """prepare.sh's profile WRITE path runs only on hardware, so a bug in it (a
    missing import glob, which shipped) first appears in a session after a long
    survey, with the measurement lost. Exercise it here with no radio."""
    print(f"    {'prepare write path':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_prepare_publish.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) prepare-publish paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[-4:]:
        print(f"      {line}")
    return ("prepare write path", "prepare_phy's profile write path no longer runs "
                                  "cleanly (import, filename, or supersede)")


def _profile_resolve_check():
    """The PHY-profile resolver: timestamped surveys mean a radio can have several
    files for one signal path, and the newest must win without turning a genuine
    two-band ambiguity into a wrong pick. radio.sh, run.sh and calibration all
    resolve through this, and a wrong pick is silent."""
    print(f"    {'profile resolution':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_profile_resolve.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) profile-resolution paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[:4]:
        print(f"      {line}")
    return ("profile resolution", "the resolver no longer picks the newest survey "
                                  "or no longer refuses a real ambiguity")


def _calibration_plan_check():
    """calibration_plan.py decides which end of a shared plan this session is,
    from the radios it sees, and handshakes RX->TX through a file. Role
    detection and the plan builder both live there; if either drifts, one
    session calibrates the wrong radio or both stall. Radio-free self-test."""
    print(f"    {'calibration plan roles':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(REPO, "union",
                                                     "calibration_plan.py"),
                        "--self-test"], cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) scenarios checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} scenarios){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[-3:]:
        print(f"      {line}")
    return ("calibration plan", "calibration_plan.py no longer detects roles or "
                                "builds a plan correctly")


def _link_setup_check():
    """link_setup.py turns one hand-written link.json into the radio.sh command
    each box should run — role by serial, and (for RF-ACK) the source's ACK-RX
    path carrying the det-mult/sync-threshold radio.sh alone never resolves. If
    the mapping drifts, the two ends land on mismatched frequencies or an RX path
    with no detector settings. Radio-free self-test."""
    print(f"    {'link_setup role->command':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(REPO, "union", "link_setup.py"),
                        "--self-test"], cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) scenarios checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} scenarios){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[-3:]:
        print(f"      {line}")
    return ("link setup", "link_setup.py no longer maps a link.json to the right "
                          "per-box radio.sh command")


def _profile_backend_check():
    """A surveyed radio must not break the radio-free runs. prepare.sh publishes
    det_mult/sync_threshold, which reach the modem through --usrp-set; injecting those
    into a `--channel usrp` run with the in-process pyphy backend makes it REFUSE the
    run. The machine that had been surveyed was the one where three checks stopped
    working, and the refusal names pyphy, so it read as a broken extension."""
    print(f"    {'survey vs radio-free runs':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_profile_backend.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) profile/backend paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("survey vs radio-free", "a surveyed profile now breaks --channel usrp "
                                    "with the in-process backend")


def _carrier_precedence_check():
    """Does a topology still outrank a survey on the carrier? run_algo applies the phy
    profile FIRST so the topology can overwrite it, but _typed()'s fallback test asks
    whether a value differs from the parser default -- true of anything the profile
    just wrote. The profile's carrier read as a typed flag, the topology declined to
    overwrite it, and the documented order inverted to typed > profile > topology.
    A topology pins one frequency for BOTH ends and a profile is per-radio, so the
    surveyed end tuned to its own recommendation and the other to the file's: no
    error, no timeout, just a receiver printing nothing."""
    print(f"    {'carrier precedence':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable,
                        os.path.join(HERE, "test_carrier_precedence.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) carrier-precedence paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("carrier precedence", "a survey now overrides the carrier a topology pins "
                                  "for both ends — the two radios tune apart silently")


def _radio_command_check():
    """Does a topology reproduce the hand-typed radio.sh command, flag for flag?

    Two different things run a radio: `--algo ... --topology ...` runs an ALGORITHM,
    and phy_link.RadioRoundTrip is request-over-air/reply-over-TCP by construction, so
    it needs a socket that ack_wireless does not move. `run.sh radio --topology` runs
    the modem ALONE, which is what the commands in COMMANDS_RUN actually are.
    Conflating the two presents as "reply server 127.0.0.1:5700 never came up", which
    says nothing about radios."""
    print(f"    {'topology -> radio.sh cmd':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable,
                        os.path.join(HERE, "test_topology_radio.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) radio-command paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("topology -> radio.sh", "a topology no longer emits the modem command it "
                                    "is supposed to stand in for")


def _freq_candidate_check():
    """A topology may offer CANDIDATE carriers and let the survey choose: "freq_mhz":
    [915, 925]. The trap is which survey decides -- a transmit carrier belongs to the
    RECEIVER, since only the receiver measured the air it has to hear in. Resolved
    against each box's own survey, the two ends rank the same list by different
    measurements and tune apart while both obeying the file."""
    print(f"    {'carrier candidates':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable,
                        os.path.join(HERE, "test_freq_candidates.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) candidate paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("carrier candidates", "a candidate list no longer resolves from the survey "
                                  "of the end that has to hear it")


def _topology_ownership_check():
    """With /workspace shared across machines, every container reads the SAME topology
    file, so each must start only the nodes whose RADIOS it actually holds. Host
    matching cannot do that -- a pod hostname is a fresh string per session, and nodes
    written as host 127.0.0.1 make every container start every node. Walks it with a
    fake uhd_find_devices, by serial (B210, no IP) and by address (X310)."""
    print(f"    {'topology node ownership':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable,
                        os.path.join(HERE, "test_topology_ownership.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) ownership paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("topology ownership", "a container no longer starts exactly the nodes "
                                  "whose radios it holds")


def _phy_features_check():
    """phy_features.py derives power, SNR, occupied bandwidth, IQ quality, CFO and
    EVM from one IQ capture. Those numbers are what an evaluation reports, so the
    estimators are checked against synthetic captures whose answer is known -- and
    the two SNR definitions (in-band vs total-band, which differ by the bandwidth
    ratio) are asserted separately, because conflating them is a silent 6 dB."""
    print(f"    {'phy feature extraction':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable,
                        os.path.join(REPO, "drivers", "usrp", "python",
                                     "phy_features.py"), "--self-test"],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"self-test: (\d+) checks passed", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} checks){OFF}")
        return None
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines():
        if "FAIL" in line:
            print(f"      {line.strip()}")
    return ("phy features", "a PHY feature estimator no longer recovers a known value")


def _node_gc_check():
    """discover-node reaps stale node records out of the SHARED settings/ folder —
    which also holds authored files that carry no heartbeat (link.json,
    link-state.json, reservation.json, the templates). Reaping those deletes the
    link both machines read, and it fails silently: the seeding reports the files
    written on every run because every run they are gone again."""
    print(f"    {'node-record GC spares files':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_node_record_gc.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) node-record GC paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[:4]:
        print(f"      {line}")
    return ("node-record GC", "discover-node's reaper deletes authored files in "
                              "settings/, not just its own stale records")


def _calibration_flag_check():
    """calibration_rx.sh claims to adopt the survey's values (carrier, gain,
    det-mult, noise p95) below anything typed. A value that quietly fails to
    arrive just makes the calibration a little wrong, so walk each one."""
    print(f"    {'calibration adopts profile':<26} ", end="", flush=True)
    t0 = time.time()
    r = subprocess.run([sys.executable, os.path.join(HERE, "test_calibration_flags.py")],
                       cwd=REPO, capture_output=True, text=True)
    dt = time.time() - t0
    if r.returncode == 0:
        m = re.search(r"(\d+) calibration adoption paths checked", r.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
        return None
    # A package this check needs being absent is not a broken installation: say so
    # and skip, the way the experiment checks do. Reporting FAIL makes one missing
    # import look like N independent regressions and sends the reader hunting.
    dep = missing_dependency(r.stdout + r.stderr)
    if dep:
        print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
        return None
    print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
    for line in (r.stdout + r.stderr).strip().splitlines()[:4]:
        print(f"      {line}")
    return ("calibration adoption", "a surveyed value no longer reaches "
                                    "calibration_rx.sh, or a typed flag no longer wins")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--quick", action="store_true", help="one experiment per PHY")
    ap.add_argument("--full", action="store_true", help="also every role and topology")
    a = ap.parse_args()

    exps = experiments()
    checks = []   # (group, label, args)

    if a.quick:
        for ch in ("ideal", "usrp", "lora"):
            checks.append(("PHYs", f"echo over {ch}",
                           ["--algo", "echo", "--channel", ch, "--steps", "2", "--snr-db", "10"]))
    else:
        for e in exps:
            checks.append(("algorithms (ideal PHY)", e,
                           ["--algo", e] + ROLE_OVERRIDE.get(e, ["--steps", "2"])))
        for ch in ("usrp", "lora"):
            for e in ("echo", "fl", "dl"):
                checks.append((f"{ch} PHY", e,
                               ["--algo", e, "--channel", ch, "--snr-db", "10", "--lora-sf", "7"]
                               + ROLE_OVERRIDE.get(e, ["--steps", "2"])))

    if a.full:
        for r in ("loopback", "chain", "gossip"):
            for ch in ("ideal", "usrp", "lora"):
                checks.append(("roles x PHYs", f"{r} over {ch}",
                               ["--algo", "dl", "--role", r, "--agents", "3", "--relays", "1",
                                "--steps", "2", "--channel", ch, "--snr-db", "10", "--lora-sf", "7"]))
        for t in ("ring", "full", "0-1,1-2,2-3"):
            checks.append(("topologies", t,
                           ["--algo", "dl", "--role", "gossip", "--agents", "4",
                            "--steps", "2", "--topology", t]))

    print(f"\n  UnionLabs selftest — {len(checks)} checks, no hardware required\n")
    failures, skipped_deps, group = [], [], None
    for g, label, args in checks:
        if g != group:
            group = g
            print(f"  {DIM}{g}{OFF}")
        print(f"    {label:<26} ", end="", flush=True)
        ok, dt, out = run(args)
        if ok:
            print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s{OFF}")
        else:
            dep = missing_dependency(out)
            if dep:
                print(f"{YEL}skip{OFF} {DIM}{dt:5.1f}s  {dep}{OFF}")
                skipped_deps.append((label, dep))
            else:
                print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}  {why(out)}")
                failures.append((label, why(out)))

    # Do the CLI flags still reach what they configure? Two have already shipped broken
    # in exactly that way (--fec never reached the radio; --snr-db did nothing on
    # hardware), and neither is visible from a run that otherwise "works".
    print(f"  {DIM}flag paths{OFF}")
    print(f"    {'CLI flags reach their target':<26} ", end="", flush=True)
    t0 = time.time()
    fp = subprocess.run([sys.executable, os.path.join(HERE, "test_flags.py")],
                        cwd=REPO, capture_output=True, text=True,
                        env=dict(os.environ, **SMALL,
                                 PYTHONPATH=os.path.join(REPO, "drivers", "usrp", "bindings")))
    dt = time.time() - t0
    if fp.returncode == 0:
        m = re.search(r"(\d+) flag paths checked", fp.stdout)
        print(f"{GREEN}pass{OFF} {DIM}{dt:5.1f}s  ({m.group(1) if m else '?'} paths){OFF}")
    else:
        print(f"{RED}FAIL{OFF} {DIM}{dt:5.1f}s{OFF}")
        for line in fp.stdout.splitlines():
            if "FAIL" in line:
                print(f"      {line.strip()}")
        failures.append(("flag paths", "a CLI flag no longer reaches what it configures"))

    bad = _radio_flag_check()
    if bad:
        failures.append(bad)

    bad = _topology_flag_check()
    if bad:
        failures.append(bad)

    bad = _calibration_check()
    if bad:
        failures.append(bad)

    bad = _calibration_flag_check()
    if bad:
        failures.append(bad)

    bad = _calibration_plan_check()
    if bad:
        failures.append(bad)

    bad = _link_setup_check()
    if bad:
        failures.append(bad)

    bad = _node_gc_check()
    if bad:
        failures.append(bad)

    bad = _profile_backend_check()
    if bad:
        failures.append(bad)

    bad = _phy_features_check()
    if bad:
        failures.append(bad)

    bad = _carrier_precedence_check()
    if bad:
        failures.append(bad)

    bad = _freq_candidate_check()
    if bad:
        failures.append(bad)

    bad = _radio_command_check()
    if bad:
        failures.append(bad)

    bad = _topology_ownership_check()
    if bad:
        failures.append(bad)

    bad = _profile_resolve_check()
    if bad:
        failures.append(bad)

    bad = _prepare_publish_check()
    if bad:
        failures.append(bad)

    bad = _console_check()
    if bad:
        failures.append(bad)

    bad = _workspace_seed_check()
    if bad:
        failures.append(bad)

    # and the multi-process path itself: every node of a topology, as its own process
    print(f"  {DIM}topologies (one process per node){OFF}")
    for name, extra in (("fl-star-tcp", ["--steps", "2", "--stagger", "1"]),
                        ("fl-chain-tcp", ["--steps", "2", "--stagger", "1"]),
                        ("dl-ring3-tcp", ["--steps", "2", "--stagger", "1"])):
        bad = _topology_check(name, extra)
        if bad:
            failures.append(bad)

    print(f"\n  {DIM}skipped (needs hardware):{OFF} LoRa serial/spi backends · USRP radio "
          f"backend · every topology whose links are wireless")

    n = len(checks) + 6        # + flag paths, radio.sh flags, topology paths, 3 topology runs
    if skipped_deps:
        print(f"\n  {YEL}{len(skipped_deps)} skipped{OFF} — an optional dependency is not installed:")
        for label, dep in skipped_deps:
            print(f"    {label}: {dep}")
        # pyphy is COMPILED, so pip cannot supply it — saying "pip installs all of
        # them" while the line above says "build.sh" contradicts itself. Name the fix
        # that actually applies to what is missing.
        pip_missing = any("pip install" in d for _, d in skipped_deps)
        phy_missing = any("pyphy" in d for _, d in skipped_deps)
        if pip_missing:
            print(f"    {DIM}-> pip install -r requirements.txt{OFF}")
        if phy_missing:
            print(f"    {DIM}-> pyphy is a COMPILED extension, so pip cannot supply it:{OFF}")
            print(f"    {DIM}   build it with drivers/usrp/bindings/build.sh, or skip it —{OFF}")
            print(f"    {DIM}   --channel ideal and --channel lora need nothing.{OFF}")
    if failures:
        print(f"\n  {RED}{len(failures)} of {n} checks FAILED{OFF}")
        for label, msg in failures:
            print(f"    {label}: {msg}")
        print(f"\n  If the usrp checks are the only failures, the pyphy extension is probably")
        print(f"  missing for your Python — see drivers/usrp/bindings/build.sh, or just use")
        print(f"  --channel ideal / --channel lora, which need nothing.\n")
        return 1
    passed = n - len(skipped_deps)
    print(f"\n  {GREEN}all {passed} runnable checks passed{OFF} — your installation works"
          + (f" ({len(skipped_deps)} skipped for missing optional deps).\n" if skipped_deps else ".\n"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
