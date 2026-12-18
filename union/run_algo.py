#!/usr/bin/env python3
"""
run_algo.py — load an uploaded algorithm from algorithms/<name>/app.py and run it
over the PHY through the uniform phy_link contract.

  # radio-free round-trip (lossless):
  python3 union/run_algo.py --algo echo --role loopback

  # radio-free through the REAL modem + AWGN:
  PYTHONPATH=drivers/usrp/bindings arch -x86_64 python3 union/run_algo.py \
      --algo echo --role loopback --channel pyphy --snr-db 6

  # over the radio (two hosts): rx first, then tx
  python3 union/run_algo.py --algo echo --role rx --rx-args addr=192.168.20.2
  python3 union/run_algo.py --algo echo --role tx --tx-args serial=30CD424 \
      --ack-host <RX_IP> --net-host <RX_IP>

ROLE NAMES
    An algorithm may name its own roles instead of using the PHY's tx/rx, by declaring
    a module-level map from its name to the end of the link that role drives:

        ROLES = {"client": "tx", "server": "rx"}      # in algorithms/<name>/app.py

    The experimenter then types the algorithm's own name and the algorithm's make(role)
    receives that same name, so the two always match:

        python3 union/run_algo.py --algo fl --role server ...     # == --role rx
        python3 union/run_algo.py --algo fl --role client ...     # == --role tx

    tx/rx stay valid for every algorithm; an algorithm that declares no ROLES behaves
    exactly as before.
"""
import argparse, importlib.util, inspect, os, re, sys

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)                            # union/ -> repo
sys.path.insert(0, HERE)
import phy_link as pl
import topology as tp
import console


def _has_io(c):
    return any(hasattr(c, m) for m in ("transmit", "produce"))


# ── where algorithms live. The same rule as topologies: the shared workspace
#    wins over the repo checkout, so a testbed session runs the algorithms the
#    account shares, and a laptop with no /workspace runs the repo's own. ──
def algo_search_path():
    out = []
    env = os.environ.get("UNION_ALGO_DIR", "")
    if env:
        out.append(env)
    out.append("/workspace/experiments/algorithms")
    out.append(os.path.join(REPO, "deploy", "workspace", "algorithms"))
    return out


def algo_path(name):
    """-> the app.py for this algorithm, or None."""
    for d in algo_search_path():
        p = os.path.join(d, name, "app.py")
        if os.path.isfile(p):
            return p
    return None


# ── role names: the algorithm's own vocabulary <-> the node types of the PHY ──
#   tx    = initiator, transmits only          rx    = responder, receives only
#   relay = BOTH: receives from upstream and transmits downstream (a middle node)
#   peer  = BOTH, at different steps: one node of a decentralised network, running as
#           its own process and exchanging with its graph neighbours (needs --node)
TRANSPORT_ROLES = ("tx", "rx", "relay", "peer")
GROUP_ROLES = ("loopback", "chain", "gossip", "multi", "aircomp")  # runners building every node


def role_map(mod):
    """Return (alias -> transport, transport -> alias) for one algorithm.

    An algorithm names its own roles with  ROLES = {"client": "tx", "server": "rx"}.
    Without it the algorithm just speaks the PHY's own tx/rx/relay."""
    declared = getattr(mod, "ROLES", None) or {}
    alias2t = {t: t for t in TRANSPORT_ROLES}
    for alias, transport in declared.items():
        t = str(transport).lower()
        if t not in TRANSPORT_ROLES:
            sys.exit(f"ROLES[{alias!r}] = {transport!r} — must be one of "
                     f"{', '.join(TRANSPORT_ROLES)}")
        alias2t[str(alias).lower()] = t
    # the algorithm-facing name for each node type: its declared alias, else tx/rx/relay
    t2alias = {t: t for t in TRANSPORT_ROLES}
    for alias, t in declared.items():
        t2alias[str(t).lower()] = str(alias).lower()
    return alias2t, t2alias


#   --channel says WHICH PHY (which driver) carries the payloads;
#   --<phy>-backend says HOW that PHY is attached. The two are separate questions and
#   every PHY answers them the same way:
#
#       --channel ideal                                     radio-free, lossless
#       --channel usrp   --usrp-backend pyphy | radio       drivers/usrp
#       --channel lora   --lora-backend sim | serial | spi  drivers/lora
#
#   'sim' is accepted for ideal and 'pyphy' for usrp, so older commands keep working.
CHANNEL_ALIASES = {"sim": "ideal", "pyphy": "usrp"}


def build_channel(a):
    """Turn the CLI into a PHY. One place, so every runner offers the same choices.
    In the user view every transfer also reports its channel state (union/console.py);
    the channel itself is unchanged."""
    kind = CHANNEL_ALIASES.get(a.channel, a.channel)
    return console.watch_channel(_make_channel(a), kind)


def _make_channel(a):
    kind = CHANNEL_ALIASES.get(a.channel, a.channel)
    if kind == "usrp":
        if a.usrp_backend == "radio":
            sys.exit("--channel usrp --usrp-backend radio drives REAL USRPs, and a "
                     "single process has no peer to answer it. Run the two nodes as "
                     "separate processes (--role tx / --role rx), or use the default "
                     "--usrp-backend pyphy to run the same modem in one process.")
        # Validate the keys even here, so a typo is caught wherever it is typed — then
        # refuse rather than drop them: the in-process pyphy backend is the modem's DSP
        # called directly, not the CLI, so a modem option cannot reach it. Silently
        # ignoring them would produce a run that looks configured and is not.
        if _usrp_extra(a):
            sys.exit("--usrp-set configures the C++ modem process, which the default "
                     "--usrp-backend pyphy does not start (it calls the DSP in-process). "
                     "Use --usrp-backend radio with --role tx/rx, or drop --usrp-set.")
        return pl.make_channel("pyphy", scheme=a.scheme, fec=(a.fec or None),
                               snr_db=a.snr_db,
                               features=getattr(a, "phy_features", True))
    if kind == "lora":
        return pl.make_channel("lora", backend=a.lora_backend, sf=a.lora_sf,
                               cr=a.lora_cr, bw_hz=a.lora_bw, power_dbm=a.lora_power,
                               freq_hz=int(a.freq * 1e6), snr_db=a.snr_db,
                               port=a.lora_port, verbose=a.lora_verbose,
                               max_attempts=(8 if a.max_attempts is None
                                             else a.max_attempts), arq=a.arq,
                               **_lora_extra(a))
    return pl.make_channel("ideal")


# Knobs that belong to ONE PHY and mean nothing to the others. Different physical
# layers have genuinely different logic — the USRP's waveform, FEC and acknowledgement
# path are ours to choose, while a LoRa chip embeds its modulation and CRC and offers
# its own spreading factor instead. Passing one PHY's knob to another is always a
# mistake, and silently ignoring it would hide a wrong experiment.
PHY_ONLY_FLAGS = {
    "usrp": {"scheme": "--scheme", "fec": "--fec", "waveform": "--waveform",
             "usrp_set": "--usrp-set",
             "tx_subdev": "--tx-subdev", "rx_subdev": "--rx-subdev",
             "tx_ant": "--tx-ant", "rx_ant": "--rx-ant",
             "ack_transport": "--ack-transport", "ack_timeout": "--ack-timeout",
             "samp_rate": "--samp-rate", "symbol_rate": "--symbol-rate",
             "tx_gain": "--tx-gain", "rx_gain": "--rx-gain"},
    "lora": {"lora_set": "--lora-set", "lora_sf": "--lora-sf", "lora_cr": "--lora-cr", "lora_bw": "--lora-bw",
             "lora_power": "--lora-power", "lora_backend": "--lora-backend",
             "lora_port": "--lora-port"},
}


def _usrp_extra(a):
    """KEY=VALUE for the USRP, checked against sdr.py's OPTIONS — the modem's own
    auto-generated registry of every option it has."""
    pairs = _kv_pairs(getattr(a, "usrp_set", []), "usrp")
    if not pairs:
        return {}
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "..", "drivers", "usrp", "python"))
    import sdr
    known = {k.replace("-", "_") for k in sdr.OPTIONS}
    _check_keys(pairs, known, "usrp", "docs/PARAMETERS.md (or sdr_system --help)")
    return pairs


def _lora_extra(a):
    """KEY=VALUE for LoRa, checked against the driver's own signature."""
    pairs = _kv_pairs(getattr(a, "lora_set", []), "lora")
    if not pairs:
        return {}
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    "..", "drivers", "lora", "python"))
    import inspect, lora_driver
    known = set(inspect.signature(lora_driver.LoRaChannel.__init__).parameters) - {"self"}
    _check_keys(pairs, known, "lora", "drivers/lora/python/lora_driver.py")
    return pairs


def _kv_pairs(items, phy):
    """--usrp-set / --lora-set: KEY=VALUE pairs straight onto a PHY's own variables.

    The named flags above cover what most experiments touch. These cover EVERYTHING
    else — the USRP modem alone has ~100 options — without this file having to list
    them, which would rot the moment the PHY gains one. Keys are the PHY's own names
    (either spelling: det-mult or det_mult), and an unknown key is refused rather than
    ignored, because a typo that silently changes nothing is a wrong experiment that
    looks like a right one.
    """
    out = {}
    for item in items or []:
        if "=" not in item:
            sys.exit(f"--{phy}-set expects KEY=VALUE (got {item!r})")
        k, v = item.split("=", 1)
        k = k.strip().replace("-", "_")
        t = v.strip()
        if t.lower() in ("true", "false"):
            val = (t.lower() == "true")
        else:
            try:
                val = int(t)
            except ValueError:
                try:
                    val = float(t)
                except ValueError:
                    val = t
        out[k] = val
    return out


def _check_keys(pairs, known, phy, hint):
    """Refuse a key the PHY does not have, and say what it might have meant."""
    for k in pairs:
        if k in known:
            continue
        near = sorted(n for n in known if k[:4] and n.startswith(k[:4]))
        sys.exit(f"--{phy}-set: {phy} has no variable {k!r}"
                 + (f" — did you mean {', '.join(near[:4])}?" if near else "")
                 + f"\n  see {hint}")


US_ISM_MHZ = (902.0, 928.0)         # the band both radios are licensed to use here


def rx_mhz(a):
    """The carrier this node receives on: its own if one was given, else the common one."""
    v = getattr(a, "rx_freq", None)
    return a.freq if v is None else v


def tx_mhz(a):
    """...and the one it transmits on. Equal to rx_mhz in every single-carrier run."""
    v = getattr(a, "tx_freq", None)
    return a.freq if v is None else v


def _phy_profile_module():
    """phy_profile, imported the way run_algo has to import its siblings, or None."""
    try:
        import phy_profile as pp
        return pp
    except ImportError:
        try:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from union import phy_profile as pp
            return pp
        except Exception:
            return None
    except Exception:
        return None


def pick_freq(a, value, args=None, ant=None, subdev=None, label="carrier"):
    """A topology carrier is a NUMBER, or a candidate list the survey chooses from.

    [915, 925] means "whichever of these this radio measured as usable, preferring
    the first". That is the division that stops a topology going stale: the file says
    what the experiment will accept, the survey says what the air allows, and neither
    number has to be copied into the other by hand.

    A number passes through untouched, so every existing file behaves exactly as it
    did.
    """
    if value is None or isinstance(value, (int, float)):
        return value
    cands = list(value)
    if getattr(a, "no_phy_profile", False):
        print(f"[topology] {label}: --no-phy-profile, so no survey was consulted — "
              f"took {cands[0]:g} MHz, the first of {len(cands)} candidates")
        return cands[0]
    pp = _phy_profile_module()
    if pp is None or not hasattr(pp, "choose_candidate"):
        print(f"[topology] {label}: cannot read surveys here — took {cands[0]:g} MHz, "
              f"the first of {len(cands)} candidates")
        return cands[0]
    mhz, why = pp.choose_candidate(cands, band=getattr(a, "phy_profile_band", None),
                                   ant=ant, subdev=subdev, args=args)
    if mhz is None:
        # The author listed what the experiment accepts and the measurement accepts
        # none of it. Proceeding would put the link on a carrier the survey says is
        # occupied, which is the silent-failure this whole mechanism exists to avoid,
        # so say which candidates were rejected and what IS usable.
        sys.exit(f"--topology: {label} — {why}")
    print(f"[topology] {label}: {mhz:g} MHz from candidates "
          f"[{', '.join(f'{c:g}' for c in cands)}] — {why}")
    return mhz


def _tx_carrier_path(topo, nd):
    """Whose survey decides what this node TRANSMITS on. -> (args, ant, subdev, node-id)

    A transmit carrier belongs to the RECEIVER. Only the receiver measured the air it
    has to hear in; a transmitter's own noise floor says nothing about the far end, and
    prepare.sh refuses to survey a transmitter for exactly that reason. So a candidate
    list on a tx side is resolved against the PEER's receive survey.

    This is what makes a candidate list safe across two containers. Resolved against
    each box's own survey, the two ends rank the same list by different measurements
    and land on different carriers -- the author wrote one list, both boxes obeyed it,
    and they still cannot hear each other. A shared /workspace means either box can
    read the other's survey, so both sides resolve the data carrier from the sink's
    measurement and the ACK carrier from the source's, and they agree by construction.
    """
    for ln in topo.links_of(nd):
        peer = None
        if ln.a.id == nd.id:
            peer = ln.b                      # the data hop: the far end receives it
        elif ln.b.id == nd.id and ln.down == "wireless":
            peer = ln.a                      # an RF ACK travels back to the source
        if peer is not None and peer.radio and peer.can_rx():
            return ((peer.radio or {}).get("args"), peer.side("rx", "ant"),
                    peer.side("rx", "subdev"), peer.id)
    return (None, None, None, None)


def check_freq_units(a):
    """These flags are MHz here and Hz in radio.sh, under the SAME names.

    radio.sh passes --rx-freq straight to the C++ modem, which wants Hz: every worked
    example in COMMANDS_RUN and docs/ reads --rx-freq 2400e6. Typing that at run.sh
    would ask for 2.4 billion MHz, and a carrier that absurd is not a choice anyone
    made -- UHD would refuse it much later, naming a tune failure rather than a unit.
    So refuse it here, where the number is still recognisable as the Hz someone meant.
    """
    for flag, dest in (("--freq", "freq"), ("--rx-freq", "rx_freq"),
                       ("--tx-freq", "tx_freq")):
        v = getattr(a, dest, None)
        if v is not None and v >= 1e6:
            sys.exit(f"{flag} {v:g} looks like Hz, but run.sh takes MHz "
                     f"(radio.sh is the one that takes Hz). Use {flag} {v / 1e6:g}.")


def _modem_has(flag):
    """Does the BUILT modem accept this option? Unknown counts as yes."""
    try:
        import modem_opts
        return modem_opts.supports(flag)
    except Exception:
        return True


def apply_quiet_phy(ap, a):
    """--quiet-phy silences the C++ modem's per-block chatter.

    It reaches the modem the way every modem option does, through --usrp-set, which
    is why this is four lines rather than a new plumbing path. But it is injected ONLY
    where the modem process actually runs: the in-process pyphy backend REFUSES
    --usrp-set outright (rightly -- an option that cannot arrive must not look
    applied), so injecting it there would turn "I asked for quieter logs" into "the
    run will not start", which is the shape of a bug this file has already paid for
    once with det_mult.

    On that backend the chatter does not exist in the first place: pyphy calls the DSP
    blocks directly and never enters the pipeline loops those prints live in. So there
    is nothing to silence, and saying so is more useful than silently doing nothing.
    """
    if not getattr(a, "quiet_phy", False):
        return
    kind = CHANNEL_ALIASES.get(a.channel, a.channel)
    if kind != "usrp" or getattr(a, "usrp_backend", None) != "radio":
        print(f"[run_algo] --quiet-phy does nothing on this run: the per-block chatter "
              f"comes from the C++ modem PROCESS, which runs under --channel usrp "
              f"--usrp-backend radio (or radio.sh). This run is "
              f"{kind}/{getattr(a, 'usrp_backend', None) or 'n/a'}, where those lines "
              f"are never printed — use --no-phy-features for the [PHY-FEAT] lines.")
        return
    if not _modem_has("quiet_phy"):
        # Typed, and still impossible. Normally a typed option that cannot arrive
        # should stop the run -- but this one only changes how much is printed, and
        # refusing to run at all over that is the worse trade. Say what is missing and
        # what delivers it.
        print(f"[run_algo] --quiet-phy: this modem does not have it, so the per-block "
              f"chatter will print. It is a C++ option — deploy/initialization.sh "
              f"--only-build, or a newer image, delivers it.")
        return
    if "quiet_phy" not in getattr(a, "_typed_usrp", set()):
        a.usrp_set = list(getattr(a, "usrp_set", []) or []) + ["quiet_phy=true"]


def warn_rf_ack_one_carrier(a):
    """An RF acknowledgement needs TWO carriers. One radio transmitting and receiving
    at the same frequency swamps its own receiver -- the ACK path hears the data burst
    this node is sending, not the far end, however much isolation the two connectors
    have. So this configuration cannot work, and it is reachable by accident: give both
    directions the same candidate pool and, with no survey to separate them, each side
    takes the pool's first entry and the two collapse onto one frequency.

    Warned rather than refused, like the band check: this is a research testbed, and
    being told plainly beats being stopped.
    """
    if getattr(a, "ack_transport", None) != "rf":
        return                              # a TCP ACK is a socket; one carrier is fine
    if rx_mhz(a) != tx_mhz(a):
        return
    print(f"[run_algo] WARNING: the ACK returns over RF, but this node transmits and "
          f"receives on the SAME carrier ({rx_mhz(a):g} MHz). One radio cannot hear the "
          f"far end through its own transmission, so no acknowledgement will arrive.\n"
          f"              Give the two directions different frequencies — --rx-freq / "
          f"--tx-freq, or a separate candidate pool per side in the topology "
          f"(data [915, 905], ack [925, 935]), not one pool shared by both.")


def check_band(freq_mhz, kind, flag="--freq"):
    """The carrier is the experimenter's to choose, but not every choice is legal where
    the hardware lives. Warn rather than refuse: EU868 boards and other-region setups are
    real, and this is a research testbed, not a certification tool."""
    lo, hi = US_ISM_MHZ
    if lo <= freq_mhz <= hi:
        return
    where = {868.0: "EU 863-870", 433.0: "EU/Asia 433"}.get(round(freq_mhz), None)
    print(f"[run_algo] WARNING: {flag} {freq_mhz:g} MHz is OUTSIDE the US ISM band "
          f"({lo:g}-{hi:g} MHz)"
          + (f" — that is the {where} band" if where else "")
          + f". Legal only with the right hardware and region; a US {kind} radio should "
            f"stay inside {lo:g}-{hi:g} MHz.")


def uses_real_radio(a, kind, role):
    """Is this run actually driving hardware? Simulation-only knobs mean nothing if so."""
    if kind == "usrp" and a.usrp_backend == "radio":
        return "the USRP radio backend"
    if kind == "lora" and a.lora_backend in ("serial", "spi"):
        return f"the LoRa {a.lora_backend} backend"
    # the point-to-point roles with no --channel default to the USRP link (see build_link)
    if kind == "ideal" and role.lower() in ("tx", "rx", "relay"):
        return "the USRP link"
    return None


def warn_simulation_only_flags(a, ap, kind, role):
    """--snr-db sets the noise a SIMULATED channel adds. A real link's SNR is an outcome
    of gain, distance and interference — nothing here can dial it in, so saying so beats
    letting the flag look effective."""
    hw = uses_real_radio(a, kind, role)
    if hw and a.snr_db != ap.get_default("snr_db"):
        knob = ("--tx-gain / --rx-gain" if "USRP" in hw else "--lora-power / --lora-sf")
        print(f"[run_algo] NOTE: --snr-db is a simulation knob and does nothing on {hw}. "
              f"A real link's SNR is measured, not set — drive it with {knob}, and read the "
              f"SNR the receiver reports.")


def warn_foreign_flags(a, ap, kind):
    """Say so when a knob was given for a PHY that is not the one selected."""
    for phy, flags in PHY_ONLY_FLAGS.items():
        if phy == kind:
            continue
        used = [name for attr, name in flags.items()
                if getattr(a, attr, None) != ap.get_default(attr)]
        if used:
            verb = "configures" if len(used) == 1 else "configure"
            it = "is" if len(used) == 1 else "are"
            print(f"[run_algo] NOTE: {', '.join(used)} {verb} the {phy} PHY and {it} "
                  f"ignored with --channel {a.channel}. Each PHY has its own knobs: the "
                  f"USRP's waveform/FEC are chosen, LoRa's are embedded in the chip.")


def build_link(a, transport):
    """One END of a point-to-point link (--role tx / rx / relay), on the PHY --channel
    selects. Roles belong to the middleware, so every PHY offers all of them:

        --channel usrp --role tx     the USRP link (wireless request + TCP reply)
        --channel lora --role tx     the LoRa link (a transceiver: reply over the radio)

    The radio-free channels have no second host to talk to, so they are not links; a
    one-process run of the same experiment is --role loopback."""
    kind = CHANNEL_ALIASES.get(a.channel, a.channel)
    link_kind = getattr(a, "link", "auto")
    if link_kind == "tcp":
        # NO RADIO IN THE LOOP. Both directions over TCP/IP, which is what a session
        # with no antenna attached actually has — and what fl.py calls
        # --uplink tcp --downlink tcp. The hub collects one payload from every client
        # before it answers, so a server that averages really does average N models.
        if transport == "relay":
            sys.exit("--link tcp does not carry a relay yet: a store-and-forward middle "
                     "node exists for the radio path (--link usrp), where it is what "
                     "gets a client out of the server's range. Over TCP/IP the client "
                     "can reach the server directly — link it straight to the hub.")
        n_clients = a.clients if a.clients else 1
        return pl.TcpStar(role=transport, hub_host=a.net_host, hub_port=a.net_port,
                          clients=n_clients, node_id=_hub_index(a))
    if kind == "lora" or link_kind == "lora":
        _refuse_noack(a, "the LoRa link")
        sys.path.insert(0, os.path.join(REPO, "drivers", "lora", "python"))
        import lora_driver
        return lora_driver.LoRaLink(role=transport, node=(int(a.node) if a.node is not None else 0),
                                    backend=a.lora_backend, port=a.lora_port,
                                    sf=a.lora_sf, cr=a.lora_cr, bw_hz=a.lora_bw,
                                    power_dbm=a.lora_power, freq_hz=int(a.freq * 1e6),
                                    snr_db=a.snr_db, verbose=a.lora_verbose,
                                    max_attempts=(8 if a.max_attempts is None
                                                  else a.max_attempts), arq=a.arq)
    if link_kind == "chain":
        # A RELAY WHOSE TWO HOPS DIFFER. Each leg speaks what its neighbour speaks, so
        # the media are the hops' business, not the node's.
        up = a.up_medium or "wireless"
        down = a.down_medium or "tcp"
        radio = _radio_link(a, "relay") if "wireless" in (up, down) else None
        return pl.ChainRelay(up_medium=up, down_medium=down, radio=radio,
                             serve_host="0.0.0.0", serve_port=a.net_port,
                             down_host=(a.down_host or a.net_host),
                             down_port=(a.down_port or a.net_port + 1),
                             node_id=_hub_index(a))
    if kind == "ideal" and link_kind == "auto":
        # --channel has never applied to the point-to-point roles, which always meant
        # the USRP link. Keep every existing command working, and say which PHY it got.
        print(f"[run_algo] --role {transport} with no --channel: using the USRP link "
              f"(drivers/usrp). Add --channel lora for the LoRa link, or --link tcp to "
              f"run the same roles over TCP/IP with no radio.")
    # SEVERAL WIRELESS CLIENTS INTO ONE RECEIVER: they take turns on the air (RadioStar).
    # A plain RadioRoundTrip would let them all transmit at once into one sink_arq,
    # which accepts a single ACK socket -- the second client never gets on the air.
    star = (a.clients or 1) if transport == "rx" else (getattr(a, "star_clients", 1) or 1)
    if transport in ("tx", "rx") and star > 1 and a.ack_transport != "none":
        return pl.RadioStar(_radio_link(a, transport), role=transport,
                            hub_host=a.net_host, hub_port=a.net_port, clients=star,
                            node_id=_hub_index(a))
    return _radio_link(a, transport)


def _hub_index(a):
    """This node's index among the clients of the node it dials — what it stamps its
    frames with. Falls back to its place in its own role group, then to --node."""
    for attr in ("hub_index", "role_index"):
        v = getattr(a, attr, None)
        if v is not None:
            return int(v)
    return int(a.node or 0)


def _radio_link(a, transport):
    """The USRP link: request over the air, reply over TCP. Its own function because a
    ChainRelay borrows it for whichever of its two hops is wireless."""
    return pl.RadioRoundTrip(role=transport, tx_args=a.tx_args, rx_args=a.rx_args,
                             ack_host=a.ack_host, ack_port=a.ack_port,
                             net_host=a.net_host,
                             net_port=a.net_port, scheme=a.scheme, waveform=a.waveform,
                             tx_subdev=a.tx_subdev, rx_subdev=a.rx_subdev,
                             tx_ant=a.tx_ant, rx_ant=a.rx_ant,
                             extra_cfg=_usrp_extra(a),
                             down_host=a.down_host, down_port=a.down_port,
                             freq_hz=a.freq * 1e6,
                             rx_freq_hz=rx_mhz(a) * 1e6, tx_freq_hz=tx_mhz(a) * 1e6,
                             samp_rate=a.samp_rate,
                             symbol_rate=a.symbol_rate, fec=a.fec,
                             tx_gain=a.tx_gain, rx_gain=a.rx_gain,
                             ack_transport=a.ack_transport, ack_timeout_ms=a.ack_timeout,
                             max_attempts=(50 if a.max_attempts is None else a.max_attempts),
                             arq=a.arq, noack_lead_s=a.noack_lead)


def device_args(spec):
    """Normalise one node's USRP into UHD device args.

    A B210/B200 is addressed by SERIAL, an N210/X310 by IP ADDRESS, so both spellings
    have to be accepted:  serial=30CD424 · addr=192.168.40.2 · or the bare value, which
    is read as an address when it looks like one and as a serial otherwise."""
    s = (spec or "").strip()
    if not s or "=" in s:
        return s
    return f"addr={s}" if re.match(r"^\d{1,3}(\.\d{1,3}){3}$", s) else f"serial={s}"


def resolve_role(requested, alias2t, t2alias, algo):
    """Map what the experimenter typed onto (transport end, name the algorithm sees).

    Typing the PHY's own tx/rx still builds the algorithm under ITS name, so
    --role tx and --role client are the same run for an algorithm that declares
    ROLES = {"client": "tx", ...}."""
    r = requested.lower()
    if r in GROUP_ROLES:
        return r, None
    if r in alias2t:
        transport = alias2t[r]
        return transport, t2alias[transport]
    sys.exit(f"--role {requested!r} is not a role of algorithms/{algo}\n"
             f"  valid roles: {', '.join(GROUP_ROLES)}, {', '.join(sorted(alias2t))}")


def load_app_factory(name):
    """Return (factory(role, index=None, total=None) -> SdrApp, how, module).

    The algorithm only has to declare what to transmit and what to receive — provided as
    a make(role) binding, a plain class with transmit()/receive(msg), an SdrApp subclass,
    or module-level functions.

    A runner that builds MANY nodes (multi / chain / gossip) also offers each node its
    position in the group. An algorithm that wants it widens its binding to
    make(role, index=..., total=...) — e.g. to take its own data shard — and one that
    does not is called as make(role), exactly as before."""
    path = algo_path(name)
    if path is None:
        sys.exit(f"no algorithm {name!r} — looked in {', '.join(algo_search_path())}\n"
                 f"create algorithms/{name}/app.py (copy algorithms/_template/app.py)")
    sys.path.insert(0, os.path.dirname(path))
    # An algorithm's own sys.path escapes ("..", ..., "drivers") are written
    # relative to its folder, and a copy running from /workspace/experiments/
    # algorithms has no drivers/ above it — the escape points at nothing. A
    # nonexistent sys.path entry is harmless, so make the imports resolve by
    # APPENDING the repo's driver paths here (append, not insert: an algorithm
    # that ships its own copy of a module still wins).
    for d in (os.path.join(REPO, "drivers", "usrp", "python"),
              os.path.join(REPO, "drivers", "lora", "python")):
        if d not in sys.path:
            sys.path.append(d)
    spec = importlib.util.spec_from_file_location(f"algo_{name}", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # 1) a make(role) binding -> read ANY (untouched) algorithm
    if callable(getattr(mod, "make", None)):
        wants = set(inspect.signature(mod.make).parameters)      # does it want index/total?
        def f(role, index=None, total=None):
            kw = {k: v for k, v in (("index", index), ("total", total))
                  if k in wants and v is not None}
            return pl.adapt(mod.make(role, **kw), role)
        return f, "make(role) binding", mod
    own = [c for _, c in inspect.getmembers(mod, inspect.isclass) if c.__module__ == mod.__name__]
    # 2) an SdrApp subclass (advanced/stateful)
    subs = [c for c in own if issubclass(c, pl.SdrApp) and c is not pl.SdrApp]
    if subs:
        return (lambda role, index=None, total=None: subs[0](role)), \
               f"SdrApp subclass {subs[0].__name__}", mod
    # 3) a plain class exposing transmit()/receive()
    plains = [c for c in own if _has_io(c)]
    if plains:
        cls = plains[0]
        def f(role, index=None, total=None):
            try:
                obj = cls(role)
            except TypeError:
                obj = cls()
            return pl.adapt(obj, role)
        return f, f"plain class {cls.__name__}", mod
    # 4) module-level transmit()/receive() (single instance)
    if _has_io(mod):
        return (lambda role, index=None, total=None: pl.adapt(mod, role)), \
               "module-level transmit/receive", mod
    sys.exit(f"{path} exposes no algorithm interface "
             f"(need make(role), a class/SdrApp with transmit()/receive(), or module functions)")


# ══════════════════════════════════════════════════════════════════════════════
#  --topology as a FILE: the wiring of a whole experiment, read by every node
# ══════════════════════════════════════════════════════════════════════════════
#  One file says who the nodes are, what radio each owns, which connector and RF
#  channel it uses, which port it listens on, and how every link is carried. Each node
#  asks it "which node am I" (--node) and gets the rest of its command line.
#
#  PRECEDENCE: anything typed on the command line wins over the file. "Typed" means
#  "differs from the parser's own default" rather than "appears in argv", because
#  run.sh passes --channel/--steps on EVERY invocation — comparing against argv would
#  make the file lose to flags nobody typed.
MEDIUM_TRANSPORT = {"tcp": "tcp", "wireless": "usrp", "lora": "lora"}

# topology "defaults" -> the flag each one sets. Only knobs that mean the same thing to
# every node belong here; anything per-node is a property of the node.
TOPO_DEFAULTS = {"channel": "channel", "steps": "steps", "scheme": "scheme",
                 "fec": "fec", "waveform": "waveform", "samp_rate": "samp_rate",
                 "symbol_rate": "symbol_rate", "snr_db": "snr_db",
                 "sim_snr_db": "snr_db", "freq_mhz": "freq", "peer_port": "peer_port",
                 "arq": "arq", "max_attempts": "max_attempts",
                 "ack_transport": "ack_transport", "ack_timeout": "ack_timeout"}


# Modem options a topology may set in "defaults". They are NOT in TOPO_DEFAULTS
# because they have no run_algo flag of their own: they reach the C++ modem through
# --usrp-set, so they are injected there rather than assigned to a namespace dest.
#
# det_mult and sync_threshold were deliberately inexpressible here, on the reasoning
# that they are MEASUREMENTS and belong to the survey. That reasoning holds for where
# the numbers come from and not for where they may be written: a rig whose detector
# values are known and stable should be able to state them once, beside the gains and
# connectors they go with, instead of being retyped on every command. The survey is
# still consulted and still wins over nothing -- the order is unchanged,
#     typed --usrp-set  >  topology defaults  >  survey  >  modem's own default
# so a file that states them overrides a measurement, exactly as a file already
# overrides a measured carrier.
TOPO_MODEM = ("det_mult", "sync_threshold", "bytes_length", "quiet_phy")


def _inject_modem_defaults(ap, a, pairs):
    """Put a topology's modem defaults onto --usrp-set, where the modem reads them.

    Gated on the backend that actually starts the modem process. The in-process pyphy
    backend REFUSES --usrp-set outright, so injecting there would turn "my topology
    names a detector threshold" into "this topology cannot run at all" -- the same
    trap the surveyed det_mult fell into, and the reason apply_phy_profile checks the
    backend too.
    """
    if not pairs:
        return
    if getattr(a, "usrp_backend", None) != "radio":
        print(f"[topology] not applying {', '.join(sorted(pairs))}: these configure the "
              f"C++ modem, which only runs under --usrp-backend radio. This run uses "
              f"{getattr(a, 'usrp_backend', None) or 'no'} backend, where they would be "
              f"refused rather than ignored.")
        return
    # Appended AFTER anything the survey injected, because _kv_pairs builds a dict and
    # the last occurrence of a key wins -- which is what makes the file beat the
    # measurement. Keys the experimenter typed are skipped so they still beat both.
    typed = getattr(a, "_typed_usrp", set())
    def _fmt(v):
        # lowercase booleans: the announcement is read beside the file, which writes
        # JSON true/false, and Python's True in a message about a file is a small lie
        return str(v).lower() if isinstance(v, bool) else v
    # Same reason as in topology_radio: the modem refuses the whole run over an
    # option it does not know, and a logging preference must not cost a link.
    unknown = [k for k in pairs if k == "quiet_phy" and not _modem_has(k)]
    for k in unknown:
        print(f"[topology] not applying {k}: this modem has no --quiet-phy, so the "
              f"per-block chatter will print. It is a C++ option — "
              f"deploy/initialization.sh --only-build, or a newer image, delivers it.")
    add = [f"{k}={_fmt(v)}" for k, v in sorted(pairs.items())
           if k not in typed and k not in unknown]
    if add:
        a.usrp_set = list(getattr(a, "usrp_set", []) or []) + add
        print(f"[topology] modem: {' '.join(add)}")
    for k in sorted(set(pairs) & typed):
        print(f"[topology] {k}: kept what you typed, not the file's {pairs[k]}")


def _typed_flags(ap, argv=None):
    """Which settings did the experimenter actually TYPE? A flag whose value happens to
    equal the parser default is still a choice ('--steps 5' when 5 is the default), so
    argv is the authority; the value comparison below then catches anything reaching
    run_algo another way."""
    argv = sys.argv[1:] if argv is None else argv
    opt = {s: act.dest for act in ap._actions for s in act.option_strings}
    return {opt[t.split("=", 1)[0]] for t in argv
            if t.startswith("-") and t.split("=", 1)[0] in opt}


def _typed(ap, a, dest):
    """Did the experimenter actually choose this, or is it just the parser's default?"""
    if dest in getattr(a, "_typed", ()):
        return True
    # A value the PHY profile filled in is a measurement, not a choice, so a topology
    # file is still free to overwrite it. Without this exemption the value test below
    # cannot tell the two apart: the profile is applied first, so whatever it set no
    # longer equals the parser default and reads exactly like a flag someone typed.
    # That silently inverted the documented order into flag > profile > topology, and
    # the carrier is the setting where the inversion is both fatal and invisible --
    # the surveyed end tuned to its own recommendation while the other end tuned to
    # the number the topology pins for BOTH, and two radios on different frequencies
    # raise no error, they simply never hear each other.
    if dest in getattr(a, "_from_profile", ()):
        return False
    return getattr(a, dest, None) != ap.get_default(dest)


def _set(ap, a, dest, value):
    """Apply a value from the file, unless the command line already said otherwise."""
    if value is None or _typed(ap, a, dest):
        return False
    setattr(a, dest, value)
    # It is the file's value now, not the survey's: it stops being exempt from the
    # typed test above, and stops being reported as a carrier nobody agreed on.
    getattr(a, "_from_profile", set()).discard(dest)
    return True


def _peer_base_port(topo):
    """PeerLink gives node k the port base+k, so a file that lists per-node peer ports
    has to agree with that or two nodes end up dialling the same socket. Check it here,
    where the message can name both nodes, instead of at connect time."""
    bases = {}
    for nd in topo.nodes:
        if "peer" in nd.ports:
            bases.setdefault(nd.ports["peer"] - nd.index, []).append(nd.id)
    if not bases:
        return None
    if len(bases) > 1:
        got = "; ".join(f"base {b} from {', '.join(ids)}" for b, ids in sorted(bases.items()))
        sys.exit(f"--topology {topo.name}: peer ports must be base+index (node k listens "
                 f"on base+k), but this file implies more than one base — {got}")
    return next(iter(bases))


def _node_media(topo, nd):
    """(what this node TRANSMITS over, what it RECEIVES over) across all of its links.

    A link is ordered from -> to, and its two directions can use different media: the
    RX-only N210 rig is exactly {"up": "wireless", "down": "tcp"} — the client transmits
    over the air, the server answers over TCP."""
    out, inc = set(), set()
    for ln in topo.links_of(nd):
        if ln.a.id == nd.id:
            out.add(ln.up); inc.add(ln.down)
        else:
            out.add(ln.down); inc.add(ln.up)
    return out, inc


def _peer_transport(topo, nd):
    """Which transport carries a DECENTRALISED node's exchanges: tcp | usrp | lora.

    A peer is the one case where both directions may be wireless: PeerLink walks the
    shared edge schedule, so one end transmits while the other listens and then they
    swap — never at the same instant, which is all a half-duplex radio can do. The
    point-to-point roles resolve their media per HOP instead (see apply_topology), since
    a relay's two hops need not agree."""
    out, inc = _node_media(topo, nd)
    media = out | inc
    if media == {"tcp"}:
        return "tcp"
    if media == {"lora"}:
        return "lora"
    if media <= {"wireless", "tcp"} and "wireless" in media:
        return "usrp"
    sys.exit(f"--topology {topo.name}: node {nd.id} has links over "
             f"{', '.join(sorted(media))} — one node is attached one way. Split it into "
             f"two topologies, or give its links a single medium.")


# Roles with a partner on the air. Both ends must sit on the same carrier.
_RF_PAIRED = {"tx", "rx", "source_arq", "sink_arq", "relay", "peer",
              "client", "server"}


def warn_unpinned_carrier(a, topo):
    """A carrier that came from THIS node's own survey is not agreed with anyone.

    Each profile recommends the widest quiet region that node measured, and on
    two different testbeds that is two different frequencies. Two ends left to
    their own profiles tune apart and simply never hear each other -- no error,
    no failed connection, just silence, which is the most expensive way for this
    to go wrong.

    A topology pins the frequency for every node and wins over the profile, so a
    run that has one is fine. Otherwise say it out loud.
    """
    if "freq" not in getattr(a, "_from_profile", ()):
        return                      # typed, or from a topology: someone chose it
    if topo is not None:
        return                      # the wiring file speaks for both ends
    if str(getattr(a, "role", "")) not in _RF_PAIRED:
        return                      # nothing on the other end to disagree with
    where = ("this transmitter's own survey, which measures what it HEARS and so "
             "says nothing about the link"
             if str(getattr(a, "role", "")) == "tx"
             else "THIS node's own survey")
    print(f"[phy-profile] NOTE: --freq {a.freq:g} MHz came from {where}. The other "
          f"end picks from its own, and on a different testbed that is a different "
          f"frequency — they would tune apart and hear nothing.\n"
          f"              Use the RECEIVER's carrier (--phy-profile-node <its key>), "
          f"or pin one for both ends: `python3 union/phy_profile.py --common` shows "
          f"the spectrum every surveyed node can use.")


def resolve_peer_hosts(a):
    """Let --ack-host / --net-host name ANOTHER session instead of an address.

        --ack-host @siteB-gnuradio-0

    The two testbeds are separate clusters, so neither can reach the other's pod
    IPs and neither can query the other's API. Each session publishes the address
    the outside world must dial into /workspace, which both sites mount, and this
    reads the peer's record from there.

    Dialling a NodePort changes BOTH halves -- the peer answers on its node's
    address at a translated port, not on 5599 -- so resolving @name sets the port
    as well. That pairing is the step people get wrong by hand: they copy the IP
    and keep the container port, and the connection goes nowhere.

    Only the dialling side should use @name. A listener binds its own container
    port and has no peer to name.
    """
    try:
        try:
            import node_ports as npmod
        except ImportError:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from union import node_ports as npmod
    except Exception:
        return
    for host_dest, port_dest in (("ack_host", "ack_port"), ("net_host", "net_port")):
        val = getattr(a, host_dest, None)
        if not isinstance(val, str) or not val.startswith("@"):
            continue
        name = val[1:]
        port = getattr(a, port_dest, None)
        addr, note = npmod.resolve(name, port)
        if not addr:
            sys.exit(f"--{host_dest.replace('_', '-')} {val}: {note}")
        ip, np_ = addr.rsplit(":", 1)
        setattr(a, host_dest, ip)
        setattr(a, port_dest, int(np_))
        print(f"[ports] --{host_dest.replace('_', '-')} {val} -> {ip}:{np_}  ({note})")


def announce_ports(a):
    """Say what the OTHER machine has to dial to reach the ports this run binds.

    A container's port is not reachable at the host's address by itself -- the
    node receives the packet and nothing carries it inward. The node-side
    publisher (deploy/testbed/expose-session-ports.sh) opens a NodePort block for
    each session to fix that; this reads the record and prints the translation as
    a site NAME and a port, so nobody has to go and derive it from
    `kubectl get svc` on a machine they may not be able to log into -- and nobody
    is handed the lab's addressing to do it.

    Silent when nothing is published: on a laptop, or a single-box run, there is
    no translation to report and a warning would just be noise.
    """
    try:
        try:
            import node_ports as npmod
        except ImportError:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from union import node_ports as npmod
        mapping, path, _ = npmod.load()
    except Exception:
        return
    if not mapping:
        return

    want = []
    for dest, label in (("ack_port", "ACK"), ("net_port", "network"),
                        ("peer_port", "peer")):
        v = getattr(a, dest, None)
        if v is None:
            continue
        # a peer process binds base+k, not the base itself
        if dest == "peer_port" and getattr(a, "node", None) is not None:
            try:
                v = int(v) + int(a.node)
            except Exception:
                pass
        want.append((int(v), label))

    shown = [(p, label, mapping[p]) for p, label in want if p in mapping]
    if not shown:
        return
    print("[ports] reachable from another machine:")
    for p, label, (ip, np_) in shown:
        print(f"          {label:8s} container {p}  ->  dial {ip}:{np_}")


def apply_phy_profile(ap, a):
    """Fill freq / gain / detector thresholds from the node's measured PHY profile.

    Only what nobody else chose: an explicit flag wins, and so does a topology
    file, because both are someone stating an intent while the profile is only a
    measurement of where the radio happens to be standing. --no-phy-profile
    skips it, and everything applied is printed -- a default that arrives from a
    file without saying so is worse than no default at all.
    """
    if not hasattr(a, "_from_profile"):
        a._from_profile = set()     # which settings came from a survey, not a person
    if getattr(a, "no_phy_profile", False):
        return
    try:
        # run_algo is executed as a script from inside union/, so sys.path[0] is
        # union/ and `from union import ...` does not resolve. Import it as a
        # sibling first, and only then fall back to the package form.
        try:
            import phy_profile as pp
        except ImportError:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            from union import phy_profile as pp
    except Exception as e:
        # Never fail a run over this, but never fail it SILENTLY either: a
        # default that quietly did not arrive is indistinguishable from one that
        # did, which is the whole reason this layer has to announce itself.
        print(f"[phy-profile] unavailable ({e.__class__.__name__}: {e}) — "
              f"using built-in defaults")
        return
    # If the experimenter typed a frequency, it says which antenna's survey they
    # mean when a radio carries two; --phy-profile-band names it outright.
    near = a.freq if _typed(ap, a, "freq") else None
    # A survey taken on one connector says nothing about what the other hears, so
    # narrow by the RF channel and port this run will actually use -- but only
    # when they were named, since the parser's defaults are a guess about the
    # hardware, not a statement about it.
    role = "tx" if getattr(a, "role", None) == "tx" else "rx"
    ant = a.tx_ant if role == "tx" else a.rx_ant
    sub = a.tx_subdev if role == "tx" else a.rx_subdev
    if not _typed(ap, a, f"{role}_ant"):
        ant = None
    if not _typed(ap, a, f"{role}_subdev"):
        sub = None
    dev_args = (a.tx_args if role == "tx" else a.rx_args) or None
    named = getattr(a, "phy_profile", None)
    vals, path, why = pp.load(getattr(a, "phy_profile_node", None),
                              band=getattr(a, "phy_profile_band", None),
                              near_mhz=near, ant=ant, subdev=sub, args=dev_args,
                              path=named)
    if not path or not vals:
        # Naming a file is an assertion about which measurement this run used, so a
        # name that does not resolve must stop the run. Falling back to the resolver
        # would produce a run whose settings came from a different survey than the
        # one it says it used.
        if named:
            sys.exit(f"--phy-profile {named!r}: {why}")
        return

    applied = []
    # --freq is in MHz here, exactly as the profile records the carrier.
    if vals.get("freq") is not None and _set(ap, a, "freq", float(vals["freq"])):
        applied.append(f"freq={a.freq:g}MHz")
        a._from_profile.add("freq")

    # det_mult / sync_threshold reach the modem through --usrp-set, so add them
    # there only when the experimenter did not name them already -- AND only when the
    # backend actually starts the modem process they configure.
    #
    # The in-process pyphy backend calls the DSP directly, so it does not merely ignore
    # --usrp-set, it REFUSES the run (rightly: a typed option that cannot arrive must
    # not look applied). But these are not typed, they are ours. Injecting them into a
    # pyphy run turned "this radio has been surveyed" into "--channel usrp no longer
    # runs at all" -- and because the refusal names pyphy, it read as the extension
    # being broken. The machine that had done the most setup was the one where the
    # radio-free checks stopped working, and the remedy it suggested was to rebuild a
    # perfectly good extension.
    backend = getattr(a, "usrp_backend", None)
    named = set()
    for kv in getattr(a, "usrp_set", []) or []:
        if "=" in kv:
            named.add(kv.split("=", 1)[0].strip())
    extra = []
    if backend == "radio":
        for key in ("det_mult", "sync_threshold"):
            if vals.get(key) is not None and key not in named:
                extra.append(f"{key}={vals[key]}")
                applied.append(f"{key}={vals[key]}")
    if extra:
        a.usrp_set = list(getattr(a, "usrp_set", []) or []) + extra

    if applied:
        print(f"[phy-profile] {os.path.basename(path)} ({why}): "
              f"{' '.join(applied)}  — anything you typed still wins")


def apply_ack(ap, a, topo):
    """One switch for the acknowledgement: --ack (or UNION_ACK) > the topology's ack >
    --ack-transport. rf and tcp are where the ARQ ACK travels; none turns the ARQ off
    (union/phy_link.py NOACK_DEFAULTS)."""
    mode = a.ack or (topo.ack_mode if topo is not None else None)
    if not mode:
        return
    if a.ack and _typed(ap, a, "ack_transport") and a.ack_transport != a.ack:
        print(f"[run_algo] NOTE: --ack {a.ack} replaces --ack-transport {a.ack_transport}")
    elif not a.ack and _typed(ap, a, "ack_transport"):
        return                              # typed beats the file
    a.ack_transport = mode
    if mode == "none":
        print("[run_algo] ack none: no ARQ. Each chunk is sent "
              f"{pl.NOACK_DEFAULTS['tx_reps']} times and never acknowledged; a message "
              "missing a chunk is dropped for that exchange. Both ends must say --ack none.")


def _refuse_noack(a, what):
    if getattr(a, "ack_transport", None) == "none":
        sys.exit(f"--ack none is not available for {what}: its stop-and-wait lives in "
                 f"the LoRa driver's framing, which has no unacknowledged mode yet. "
                 f"Use the USRP, or leave --ack at its default.")


def apply_topology(ap, a):
    """Read the --topology file, if it names one, and fill this run's settings in.

    Returns the Topology (or None when --topology is ring / full / an edge list, which
    keeps every existing command working untouched)."""
    try:
        topo = tp.load_if_file(a.topology, ack=a.ack)
    except tp.TopologyError as e:
        sys.exit(f"--topology: {e}")
    if topo is None:
        if a.node is not None and not str(a.node).strip().isdigit():
            sys.exit(f"--node {a.node!r} is a name, but --topology {a.topology!r} is not "
                     f"a file that could define it. Give a topology file, or --node K.")
        return None

    print(f"[run_algo] topology {topo.name} ({len(topo.nodes)} nodes, "
          f"{len(topo.links)} links) from {topo.path}")
    if topo.algo and _typed(ap, a, "algo") and a.algo != topo.algo:
        print(f"[run_algo] NOTE: this file was written for --algo {topo.algo}, "
              f"running it with --algo {a.algo}")

    # An unrecognised "defaults" key used to be dropped in silence: the loop below only
    # looks for keys it knows, so a typo -- or a real modem option someone reasonably
    # expected to work -- configured nothing and said nothing. Name it instead.
    # ack_wireless is handled by topology.py (it rewrites every link's down medium),
    # so it reaches nothing here -- but it must still be a KNOWN key or the check
    # below would refuse the very switch the drafts tell people to use.
    _known_defaults = (set(TOPO_DEFAULTS) | set(TOPO_MODEM)
                       | {"medium", "ack_wireless", "ack"})
    unknown = [k for k in topo.defaults if k not in _known_defaults]
    if unknown:
        sys.exit(f"--topology {topo.name}: defaults has no setting called "
                 f"{', '.join(repr(k) for k in sorted(unknown))}. It would have been "
                 f"ignored silently, so it is refused here instead. Known: "
                 f"{', '.join(sorted(_known_defaults))}. Anything else the modem "
                 f"accepts goes on --usrp-set (see docs/PARAMETERS.md).")
    # A DRAFT is not runnable. prepare.sh writes one at the end of a survey with the
    # far end left as a placeholder, and it lives in topologies/ with everything else --
    # so the only thing standing between it and a confusing failure is this. Left to
    # UHD, "serial=REPLACE_ME_SOURCE_ID" surfaces as "no devices found", which sends
    # the reader to the radio, the cabling and the FPGA image rather than to the one
    # field they still owe.
    # scoped to THIS node: the far end's serial is the other container's to fill, and
    # refusing here would stop anyone bringing a link up one end at a time
    todo = tp.placeholders(topo, a.node)
    if todo:
        bullets = "\n".join(f"    {t}" for t in todo)
        sys.exit(f"--topology {topo.name} is still a DRAFT. "
                 f"{len(todo)} field(s) still to fill:\n{bullets}\n"
                 f"The file's own header says what each one wants. "
                 f"./run.sh topologies marks drafts as drafts.")
    modem_defaults = {k: topo.defaults[k] for k in TOPO_MODEM if k in topo.defaults}
    freq_candidates = None
    for key, dest in TOPO_DEFAULTS.items():         # experiment-wide knobs
        if key in topo.defaults:
            v = topo.defaults[key]
            # A candidate list has to wait for the node: a survey is per signal path,
            # and which path this is depends on the radio this node owns.
            if key == "freq_mhz" and isinstance(v, (list, tuple)):
                freq_candidates = list(v)
                continue
            _set(ap, a, dest, v)
    _set(ap, a, "agents", len(topo.nodes))
    base = _peer_base_port(topo)
    if base is not None:
        _set(ap, a, "peer_port", base)
    # the graph itself, in the edge-list spelling every runner already understands.
    # FILE ORDER is the schedule: one exchange at a time, so a half-duplex radio is
    # never asked to transmit and receive at once.
    a.topology = topo.edge_spec()

    if a.node is None:                              # a whole-network run in one process
        if freq_candidates is not None:
            # no node, so no signal path to narrow by -- the survey still answers if
            # this box has exactly one
            _set(ap, a, "freq", pick_freq(a, freq_candidates,
                                          label="defaults carrier"))
        _inject_modem_defaults(ap, a, modem_defaults)
        return topo
    try:
        nd = topo.node(a.node)
    except tp.TopologyError as e:
        sys.exit(f"--node: {e}")
    a.node = nd.index
    _set(ap, a, "role", nd.role)
    role_index, role_count = topo.role_group(nd)
    a.role_index = role_index
    if "ack" in nd.ports:            # what THIS node binds, when it is the sink
        _set(ap, a, "ack_port", nd.ports["ack"])

    # what the algorithm needs to know about its own place in the network. The
    # middleware publishes the facts; each algorithm reads the ones it cares about
    # (fl: which shard am I and how many clients does the server average over).
    # How many nodes ORIGINATE data — the client count a server aggregates over, and the
    # number of shards the data is split into. A node that both receives and sends is a
    # relay carrying somebody else's payload, not a source of its own, so counting every
    # node that dials would make a 3-node chain look like 2 clients. Derived from the
    # graph, so no algorithm vocabulary leaks into the middleware.
    dialers = sum(1 for x in topo.nodes
                  if any(ln.a.id == x.id for ln in topo.links_of(x))
                  and not any(ln.b.id == x.id for ln in topo.links_of(x)))
    os.environ.update({"UNION_NODE": nd.id, "UNION_INDEX": str(nd.index),
                       "UNION_NODES": str(len(topo.nodes)),
                       "UNION_ROLE_INDEX": str(role_index),
                       "UNION_ROLE_COUNT": str(role_count),
                       "UNION_CLIENTS": str(max(1, dialers)),
                       "UNION_TOPOLOGY": topo.name})

    is_peer = (a.role or nd.role) in ("peer", "gossip")
    transport = _peer_transport(topo, nd) if is_peer else None
    _set(ap, a, "peers", ",".join(x.dial_host() or "127.0.0.1" for x in topo.nodes))
    # A peer normally listens on base+k, so everyone can work out everyone else's port.
    # A published port breaks that arithmetic — a NodePort is whatever the cluster gave
    # out — so the dial ports travel as a list whenever they are not base+k.
    base = a.peer_port
    dial = [x.dial_port("peer", base + x.index) for x in topo.nodes]
    if any(p != base + i for i, p in enumerate(dial)):
        _set(ap, a, "peer_ports", ",".join(str(p) for p in dial))
    uses_rf = False

    if is_peer:
        _set(ap, a, "peer_link", {"tcp": "tcp", "usrp": "wireless",
                                  "lora": "lora"}[transport])
        missing = [x.id for x in topo.peers_of(nd) if not x.dial_host()]
        if missing and not _typed(ap, a, "peers"):
            print(f"[run_algo] NOTE: {', '.join(missing)} ha"
                  f"{'s' if len(missing) == 1 else 've'} no host in {topo.name}, so this "
                  f"node will look for them on 127.0.0.1. That is right for several "
                  f"processes on one machine; give --peers <host per node> otherwise.")
    else:
        # ── a point-to-point role: EVERY HOP HAS ITS OWN MEDIUM ──
        # A link is ordered from -> to, so `up` is the medium that carries the DATA and
        # `down` the one that carries the reply. Links where this node is `to` bring
        # data in; links where it is `from` take data out. A relay has both, and the
        # two need not agree — that is the whole point.
        in_links = [ln for ln in topo.links_of(nd) if ln.b.id == nd.id]
        out_links = [ln for ln in topo.links_of(nd) if ln.a.id == nd.id]
        arrives = {ln.up for ln in in_links}
        leaves = {ln.up for ln in out_links}
        replies = {ln.down for ln in in_links} | {ln.down for ln in out_links}
        for what, media in (("receives on", arrives), ("transmits on", leaves)):
            if len(media) > 1:
                sys.exit(f"--topology {topo.name}: node {nd.id} {what} "
                         f"{', '.join(sorted(media))} at once. A node is attached one "
                         f"way per direction; give those links one medium.")
        all_media = arrives | leaves
        # A WIRELESS REPLY is allowed when the radio that must send it can transmit.
        # This used to be refused outright, on the grounds that "the RX-only N210
        # never transmits" -- true of one rig, and written as though it were true of
        # every rig. Two B210s each have two RF channels, so the reply can go over the
        # air exactly as the data does: the sink receives on one channel and ACKs on
        # the other, the source transmits on one and listens for the ACK on the other.
        # That is the modem's --ack-transport rf, so declaring the down medium
        # wireless selects it rather than needing a separate flag.
        #
        # The check is now about hardware rather than assumption: on a link A -> B the
        # REPLY travels B -> A, so B is the one that needs a tx radio. A node declaring
        # no tx block cannot transmit, and that is refused with the specific reason.
        # Whether the radios can actually do this is NOT re-checked here: topology.py
        # already refuses a wireless direction whose source has no radio.tx or whose
        # destination has no radio.rx, per direction, when the file is loaded -- and it
        # does it with a better message than a second copy here would. A duplicate
        # guard downstream of a stricter one is unreachable code wearing the costume of
        # safety; the only thing left to decide is the transport.
        rf_reply = any(ln.down == "wireless" for ln in in_links + out_links)
        if rf_reply:
            # the ACK rides a second RF path on this node's own radio, which is what
            # the modem means by rf: tx-args == rx-args, different subdev.
            _set(ap, a, "ack_transport", "rf")
        if all_media != {"lora"} and (replies - {"tcp", "wireless"}):
            sys.exit(f"--topology {topo.name}: node {nd.id} has a link whose DOWN "
                     f"direction is {', '.join(sorted(replies - {'tcp', 'wireless'}))}. "
                     f"A reply travels over tcp, or over the air when both ends can "
                     f"transmit. Set that link's down medium to tcp.")
        med_in = next(iter(arrives)) if arrives else None
        med_out = next(iter(leaves)) if leaves else None
        uses_rf = "wireless" in all_media
        family = {"tcp": "tcp", "wireless": "usrp", "lora": "lora"}

        # Who am I to the node I dial? Its hub counts its clients 0..N-1 and tracks which
        # of them have finished BY THAT INDEX, so a frame stamped with a node index the
        # hub never assigned is discarded — and the hub then waits for a goodbye that
        # already came. This is that index, and it is not the same number as --node.
        if out_links:
            nxt = out_links[0].b
            sources = [ln.a.id for ln in topo.links_of(nxt) if ln.b.id == nxt.id]
            a.hub_index = sources.index(nd.id) if nd.id in sources else 0
            # how many wireless senders share that node's receiver: >1 means take turns
            a.star_clients = sum(1 for ln in topo.links_of(nxt)
                                 if ln.b.id == nxt.id and ln.up == "wireless")

        if in_links and out_links:
            # A RELAY: one hop in, one hop out, each on its own medium. Both wireless is
            # the shape RadioRoundTrip already carries; anything else is ChainRelay.
            a.up_medium, a.down_medium = med_in, med_out
            if "lora" in all_media:
                _set(ap, a, "link", "lora")
            elif med_in == "wireless" and med_out == "wireless":
                _set(ap, a, "link", "usrp")
            else:
                _set(ap, a, "link", "chain")
            _set(ap, a, "net_host", nd.host or "0.0.0.0")   # what UPSTREAM dials
            _set(ap, a, "net_port", nd.port("net", 5700))
            _set(ap, a, "down_host", nxt.dial_host() or "127.0.0.1")
            # the next hop's port: this node may name it explicitly (ports.down), else it
            # is the port that node PUBLISHES (which is the one it serves on, unless a
            # NodePort renumbered it)
            _set(ap, a, "down_port", nd.ports.get("down")
                 or nxt.dial_port("net", nd.port("net", 5700) + 1))
            if med_out == "wireless":            # this relay transmits to the next hop
                _set(ap, a, "ack_host", nxt.dial_host() or "127.0.0.1")
                _set(ap, a, "ack_port", nxt.dial_port("ack", 5599))
        elif out_links:
            # A CLIENT: transmits to the next node and reads its reply
            hub = out_links[0].b
            _set(ap, a, "link", family[med_out])
            # ALWAYS, whatever the media say. RadioRoundTrip is "request over the air,
            # reply over TCP" by construction: the sink answers with _tcp_serve_once and
            # the source dials net_host every step, so a socket is opened even when both
            # declared media are wireless -- ack_wireless moves the ARQ ACK, not the
            # application reply. Gating this on a TCP medium silenced the one message
            # that explains a source dialling 127.0.0.1 and finding nothing there.
            if not hub.host and not _typed(ap, a, "net_host"):
                print(f"[run_algo] NOTE: {hub.id} has no host in {topo.name}, so {nd.id} "
                      f"will dial 127.0.0.1. That is right for both on one machine; pass "
                      f"--net-host <address> when {hub.id} is somewhere else (a session "
                      f"pod's address changes every session, which is why a file should "
                      f"not carry it).")
            _set(ap, a, "net_host", hub.dial_host() or "127.0.0.1")
            _set(ap, a, "net_port", hub.dial_port("net", 5700))
            # THE ARQ ACK IS THE SINK'S SOCKET. main.cpp: sink_arq calls accept_one(),
            # source_arq calls connect_to() — so the receiver listens and the transmitter
            # dials. A transmitter therefore takes the port of the node it is dialling,
            # not its own; taking its own is how two nodes end up on different ports and
            # the ACK never arrives.
            _set(ap, a, "ack_host", hub.dial_host() or "127.0.0.1")
            if med_out == "wireless":
                _set(ap, a, "ack_port", hub.dial_port("ack", 5599))
        else:
            # A SERVER: receives, aggregates, answers. Bind the address this node is
            # reachable at — a client on another machine cannot reach 127.0.0.1.
            _set(ap, a, "link", family[med_in])
            _set(ap, a, "net_host", nd.host or "127.0.0.1")
            _set(ap, a, "net_port", nd.port("net", 5700))
            _set(ap, a, "clients", max(1, len(in_links)))

    # the radio this node owns, and the CONNECTOR each direction uses
    if nd.radio:
        args = nd.radio["args"]
        if nd.can_tx():
            _set(ap, a, "tx_args", args)
            _set(ap, a, "tx_ant", nd.side("tx", "ant"))
            # an N210/X310 board is A:0; RadioRoundTrip's own default (A:A) is the B210's,
            # which UHD rejects on an N210 ("A:A is not a valid tx subdevice")
            _set(ap, a, "tx_subdev", nd.side("tx", "subdev")
                 or ("A:0" if nd.radio.get("device") in ("n210", "n200", "usrp2",
                                                          "x310", "x300") else None))
            _set(ap, a, "tx_gain", nd.side("tx", "gain"))
        if nd.can_rx():
            _set(ap, a, "rx_args", args)
            _set(ap, a, "rx_ant", nd.side("rx", "ant"))
            _set(ap, a, "rx_subdev", nd.side("rx", "subdev"))
            _set(ap, a, "rx_gain", nd.side("rx", "gain"))
        # Per DIRECTION, because an RF ACK returns on its own carrier and the file
        # says so per side. These used to collapse into one `freq` as
        #     freq = tx.freq_mhz or rx.freq_mhz
        # which silently discarded the other side: echo-pair-wireless declares data at
        # 915 and ACK at 925, and resolved to the source transmitting at 915 while the
        # sink listened at 925. Nothing is received and nothing says why -- the two
        # numbers are both in the file, both correct, and only one of them arrived.
        rx_side = pick_freq(a, nd.side("rx", "freq_mhz"), args=args,
                            ant=nd.side("rx", "ant"), subdev=nd.side("rx", "subdev"),
                            label=f"node {nd.id} receive carrier")
        p_args, p_ant, p_sub, p_id = _tx_carrier_path(topo, nd)
        tx_side = pick_freq(
            a, nd.side("tx", "freq_mhz"),
            args=p_args or args,
            ant=p_ant if p_args else nd.side("tx", "ant"),
            subdev=p_sub if p_args else nd.side("tx", "subdev"),
            label=(f"node {nd.id} transmit carrier (what {p_id} measured, since {p_id} "
                   f"is the end that must hear it)" if p_args
                   else f"node {nd.id} transmit carrier"))
        # A TYPED --freq means "this carrier, here" and has to reach BOTH directions,
        # so it suppresses the file's per-side numbers rather than landing in a third
        # dest that leaves one side on the file's value. Without this, --freq on a
        # topology run moved only the transmit side and the node tuned its two
        # directions to two different experimenters' intentions.
        if _typed(ap, a, "freq"):
            if rx_side and tx_side and rx_side != tx_side:
                print(f"[run_algo] WARNING: {topo.name} gives this node a carrier per "
                      f"direction (rx {rx_side:g} / tx {tx_side:g}), but --freq "
                      f"{a.freq:g} was typed and applies to both — which collapses the "
                      f"split an RF acknowledgement depends on. Use --rx-freq/--tx-freq "
                      f"to move one side only.")
        else:
            _set(ap, a, "rx_freq", rx_side)
            _set(ap, a, "tx_freq", tx_side)
        # and the common carrier, for everything that asks for one number: a one-way
        # link, a TCP ACK, the band check, the simulated PHYs.
        # the RESOLVED sides, not the raw field: a candidate list reaching this would
        # put a list where a carrier in MHz belongs
        freq = tx_side or rx_side
        _set(ap, a, "freq", freq)
        # a run that really drives a USRP should say so, so the band check and the
        # simulation-only warnings apply to it
        if transport == "usrp" or uses_rf:
            _set(ap, a, "channel", "usrp")
            _set(ap, a, "usrp_backend", "radio")
    if nd.lora:
        for key, dest in (("backend", "lora_backend"), ("port", "lora_port"),
                          ("sf", "lora_sf"), ("cr", "lora_cr"), ("bw", "lora_bw"),
                          ("power", "lora_power")):
            if key in nd.lora:
                _set(ap, a, dest, nd.lora[key])
    # the experiment-wide candidate list, now that the node's radio is known. _set
    # defers to anything already chosen, so a per-side list or number still wins.
    if freq_candidates is not None:
        side = "rx" if (nd.radio and nd.can_rx()) else "tx"
        _set(ap, a, "freq", pick_freq(a, freq_candidates,
                                      args=(nd.radio or {}).get("args"),
                                      ant=nd.side(side, "ant") if nd.radio else None,
                                      subdev=nd.side(side, "subdev") if nd.radio else None,
                                      label="defaults carrier"))
    _inject_modem_defaults(ap, a, modem_defaults)
    return topo


def print_plan(a, topo):
    """What this node resolved to — the answer to 'is the file wired the way I think?'
    without spending a run to find out."""
    if topo is not None:
        print(topo.summary())
    print("\n  this node")
    peer = (a.role or "").lower() in ("peer", "gossip")
    radio = bool(a.tx_args or a.rx_args)
    fields = [("algo", a.algo), ("node", a.node), ("role", a.role),
              ("agents", a.agents), ("steps", a.steps), ("graph", a.topology),
              ("channel", a.channel), ("link", None if peer else a.link),
              ("peer-link", a.peer_link if peer else None),
              ("peers", a.peers if peer else None),
              ("peer-port", a.peer_port if peer else None),
              ("peer-dial", a.peer_ports if peer and a.peer_ports else None),
              ("net", None if peer else f"{a.net_host}:{a.net_port}"),
              ("hop in", getattr(a, "up_medium", None)),
              ("hop out", getattr(a, "down_medium", None)),
              # an RF acknowledgement opens no socket, so printing a host:port for it
              # names a thing that does not exist and hides the thing that does
              ("ack", (("rf — no socket, returns on the rx carrier"
                        if getattr(a, "ack_transport", None) == "rf"
                        else "none — no ARQ: each chunk sent "
                             f"{pl.NOACK_DEFAULTS['tx_reps']}x, nothing acknowledged"
                        if getattr(a, "ack_transport", None) == "none"
                        else f"{a.ack_host}:{a.ack_port}") if radio else None)),
              ("down", f"{a.down_host}:{a.down_port}" if a.down_host else None),
              ("clients", a.clients),
              ("freq-MHz", (f"{a.freq:g}" if rx_mhz(a) == tx_mhz(a)
                            else f"rx {rx_mhz(a):g}  tx {tx_mhz(a):g}  (split)")
                           if radio else None),
              ("tx", f"{a.tx_args} ant={a.tx_ant} subdev={a.tx_subdev} "
                     f"gain={a.tx_gain} freq={tx_mhz(a):g}MHz" if a.tx_args else None),
              ("rx", f"{a.rx_args} ant={a.rx_ant} subdev={a.rx_subdev} "
                     f"gain={a.rx_gain} freq={rx_mhz(a):g}MHz" if a.rx_args else None)]
    for k, v in fields:
        if v is not None:
            print(f"    {k:<10} {v}")
    env = {k: v for k, v in os.environ.items() if k.startswith("UNION_")}
    if env:
        print("    env        " + "  ".join(f"{k}={v}" for k, v in sorted(env.items())))


def build_parser():
    """The CLI, as its own function so it can be inspected and tested without
    running an experiment. main() is a thin wrapper over it."""
    ap = argparse.ArgumentParser(description="run an uploaded algorithm over the PHY")
    ap.add_argument("--algo", required=True,
                help="folder name under deploy/workspace/algorithms/")
    ap.add_argument("--role", default=None,
                    help="loopback | chain | gossip | multi | aircomp | tx | rx | relay | peer, "
                         "or any role the algorithm declares in ROLES (e.g. client / server). "
                         "Case-insensitive. Defaults to loopback, or to peer when --node is given.")
    ap.add_argument("--node", default=None, metavar="K|NAME",
                    help="which node of the experiment am I: a 0-based index, or the id "
                         "of a node in the --topology file. Implies --role peer unless "
                         "the file gives this node a role; --agents says how many nodes "
                         "there are and --topology which of them I exchange with.")
    ap.add_argument("--link", default="auto",
                    choices=["auto", "tcp", "usrp", "lora", "chain"],
                    help="how the two ends of a point-to-point role (--role tx/rx/relay, "
                         "or an algorithm's client/server) are attached: tcp (plain "
                         "TCP/IP — no radio at all), usrp (over the air, reply over TCP), "
                         "lora, or chain (a relay whose two hops use DIFFERENT media — "
                         "see --up-medium/--down-medium). 'auto' follows --channel, which "
                         "is the older behaviour. A --topology file sets this per link.")
    ap.add_argument("--up-medium", default=None, choices=["tcp", "wireless"],
                    help="--link chain: what carries data INTO this relay (default "
                         "wireless). From a topology file this is the `up` medium of the "
                         "link that ends here.")
    ap.add_argument("--down-medium", default=None, choices=["tcp", "wireless"],
                    help="--link chain: what carries data OUT of this relay towards the "
                         "next hop (default tcp). From a topology file this is the `up` "
                         "medium of the link that starts here.")
    ap.add_argument("--clients", type=int, default=None,
                    help="--link tcp, server end: how many clients the hub collects from "
                         "before it answers (one FedAvg round). Taken from the topology "
                         "file when there is one.")
    ap.add_argument("--print-plan", action="store_true",
                    help="print the topology and the settings this node resolves to, "
                         "then exit without running anything")
    ap.add_argument("--peers", default="",
                    help="comma-separated host per node, indexed by node id "
                         "(default: all 127.0.0.1, i.e. several terminals on this machine)")
    ap.add_argument("--peer-port", type=int, default=5800,
                    help="base TCP port for peer exchange; node k listens on peer-port + k")
    ap.add_argument("--peer-ports", default="",
                    help="comma-separated port per node to DIAL, indexed by node id, when "
                         "they are not peer-port + k — which is what a NodePort does to "
                         "them. Each node still LISTENS on peer-port + its own id.")
    ap.add_argument("--peer-link", default=None, choices=["tcp", "wireless", "lora"],
                    help="how decentralised peers exchange: tcp (LAN / same machine), "
                         "wireless (the USRP radio), lora (the LoRa radio). Defaults to "
                         "the PHY --channel names — lora for --channel lora, else tcp.")
    ap.add_argument("--channel", default="ideal",
                    choices=["ideal", "sim", "usrp", "pyphy", "lora"],
                    help="WHICH PHY carries the payloads: ideal (radio-free, lossless), "
                         "usrp (drivers/usrp), lora (drivers/lora). HOW that "
                         "PHY is attached is the matching --<phy>-backend flag. Aliases: "
                         "sim=ideal, pyphy=usrp.")
    ap.add_argument("--usrp-backend", default="pyphy", choices=["pyphy", "radio"],
                    help="how the USRP PHY is attached: pyphy (the repo's real C++ modem "
                         "in-process, no radio) or radio (real USRPs — needs the two-host "
                         "role split, --role tx / --role rx)")
    ap.add_argument("--steps", type=int, default=5)
    ap.add_argument("--agents", type=int, default=4, help="number of agents (--role multi)")
    ap.add_argument("--relays", type=int, default=1,
                    help="number of relay nodes between the two ends (--role chain)")
    ap.add_argument("--topology", default="ring",
                    help="THE WIRING. A built-in graph (ring | full), an explicit edge "
                         "list such as 0-1,1-2,2-0, or the name of a topology file in "
                         "/workspace/experiments/topologies (e.g. fl-star-tcp) — which "
                         "additionally says what radio each node owns, which connector "
                         "it uses, which port it listens on and how each link is "
                         "carried. Anything typed on the command line wins over it.")
    # ── the one RF knob both radios genuinely share: where in the band we sit ──
    ap.add_argument("--no-phy-profile", action="store_true",
                    help="ignore the PHY profile prepare_phy measured for this "
                         "node (union/phy_profile.py). By default freq, gain and "
                         "the detector thresholds are filled from it when neither "
                         "the command line nor the topology names them.")
    ap.add_argument("--phy-profile", default=None, metavar="FILE",
                    help="use THIS searching/ profile outright (a path, or the bare "
                         "filename) instead of resolving one by radio/band/antenna. "
                         "Pins the run to one survey; an unresolvable name is a "
                         "hard error, never a silent fallback")
    ap.add_argument("--phy-profile-band", default=None, metavar="BAND",
                    help="which antenna's survey to use when one radio carries "
                         "two (vert900 / ism915 / vert2450 / vert2450-5g)")
    ap.add_argument("--phy-profile-node", default=None, metavar="KEY",
                    help="use the profile filed under this key instead of the "
                         "one for this node (see prepare_phy --node).")
    ap.add_argument("--freq", type=float, default=915.0, metavar="MHz",
                    help="centre frequency in MHz (default 915). Both PHYs use it, and "
                         "both directions, unless --rx-freq/--tx-freq split them. The "
                         "US ISM band is 902-928 MHz and a value outside it is flagged.")
    ap.add_argument("--quiet-phy", action="store_true",
                    help="silence the C++ modem's per-block chatter ([FILTER], "
                         "[MODULATION], [DEMODULATION], [AGC], [DETECTOR] — one or more "
                         "lines per block per stage). Diagnosis still prints: [ACQ], "
                         "CRC, ARQ progress, clip guard, RX timeouts, [BER], [ERROR]. "
                         "Only the radio backend runs the process that prints them.")
    ap.add_argument("--view", choices=console.VIEWS, default=console.default_view(),
                    help="user (default): the terminal shows only the algorithm's own "
                         "output and one [channel] line per transfer (SNR, RSSI, CQI, "
                         "EVM, BER, airtime -- whatever the PHY measures); everything "
                         "the platform and the modem print goes to a debug log named on "
                         "the first line. Errors always show. full: print everything "
                         "here, as before. UNION_VIEW=full makes full the default.")
    ap.add_argument("--phy-log", choices=("on", "off"), default=console.default_phy_log(),
                    help="in the user view, show every line the C++ PHY prints ([ACQ], [SYNC], "
                         "[MODULATION], [DEMODULATION], [AGC], ... whatever its tag) "
                         "alongside the [channel] lines; platform lines stay in the "
                         "debug log. off (default) keeps them all in the log. "
                         "UNION_PHY_LOG=on makes on the default.")
    ap.add_argument("--channel-report", choices=console.REPORTS, default="every",
                    help="in the user view: a [channel] line for every transfer "
                         "(default), only the end-of-run summary, or neither")
    ap.add_argument("--rx-freq", type=float, default=None, metavar="MHz",
                    help="carrier to RECEIVE on, when it differs from --freq. With an "
                         "RF acknowledgement the two directions use different "
                         "frequencies: on the source this is where the ACK arrives, on "
                         "the sink it is where the data arrives.")
    ap.add_argument("--tx-freq", type=float, default=None, metavar="MHz",
                    help="carrier to TRANSMIT on, when it differs from --freq. On the "
                         "source that is the data, on the sink the ACK. Must equal the "
                         "other end's --rx-freq or neither side hears anything.")
    # ── USRP PHY knobs (--channel usrp; drivers/usrp). We assemble this PHY, so
    #    the waveform, the rates, the coding and the gains are all ours to choose. ──
    ap.add_argument("--tx-gain", type=float, default=70.0, help="USRP transmit gain, dB")
    ap.add_argument("--rx-gain", type=float, default=30.0, help="USRP receive gain, dB")
    ap.add_argument("--samp-rate", type=float, default=2e6,
                    help="USRP sample rate in Hz (default 2e6)")
    # ARQ. Both PHYs run STOP-AND-WAIT — it is the only scheme the C++ PHY implements
    # (ACQ_stop_and_wait.hpp) and what the LoRa driver's framing does. What differs is
    # where the acknowledgement travels, and that is the USRP's choice to make: a LoRa
    # module acknowledges over the same radio, so it has no such knob.
    ap.add_argument("--ack-transport", default="tcp", choices=["tcp", "rf"],
                    help="USRP ACK path: tcp (a socket — no reverse RF needed) or rf (a "
                         "second RF path, RF B, which needs the reverse link and a "
                         "full-duplex box). The DATA always goes over RF either way.")
    ap.add_argument("--ack", choices=tp.ACK_MODES, default=tp.default_ack(),
                    help="the ARQ acknowledgement: rf (over the air, a second carrier), "
                         "tcp (over a socket) or none (no ARQ: each chunk is sent "
                         "several times and never acknowledged, so a lost one stays "
                         "lost). Replaces the topology's ack / ack_wireless and "
                         "--ack-transport. UNION_ACK=none makes none the default. Both "
                         "ends must use the same one. USRP only.")
    ap.add_argument("--noack-lead", type=float, default=6.0, metavar="S",
                    help="--ack none, sender: wait this long before each transmission "
                         "so the receiver's modem is up (default 6 s; nothing else "
                         "tells the sender it is listening)")
    ap.add_argument("--ack-timeout", type=int, default=3000, metavar="MS",
                    help="USRP: how long the source waits for an ACK before resending "
                         "(default 3000 ms). LoRa derives its own from the airtime of a "
                         "frame, which scales correctly across SF7..SF12.")
    ap.add_argument("--arq", default="stop-and-wait", choices=list(pl.ARQ_SCHEMES),
                    help="retransmission policy. Only stop-and-wait is implemented so "
                         "far (the C++ ACQ_stop_and_wait.hpp, and the LoRa driver's "
                         "framing); naming it means a run records the policy it used, "
                         "and a new scheme is an entry in ARQ_SCHEMES rather than an "
                         "edit everywhere. A PHY that lacks the one you ask for says so.")
    ap.add_argument("--max-attempts", type=int, default=None,
                    help="stop-and-wait: give up on a chunk after this many un-ACKed "
                         "sends. Applies to whichever PHY is selected; the default is "
                         "each PHY's own (USRP 50, LoRa 8 — LoRa retries are expensive "
                         "because each one costs a full frame of airtime).")
    ap.add_argument("--symbol-rate", type=float, default=1e6,
                    help="USRP symbol rate in Hz (default 1e6; sample rate / this is the "
                         "oversampling factor the receiver expects)")
    # LoRa channel knobs (--channel lora; drivers/lora)
    ap.add_argument("--lora-backend", default="sim", choices=["sim", "serial", "spi"],
                    help="how the SX1276 is attached: sim (no hardware), serial "
                         "(Arduino/Teensy on USB), spi (Pi with the radio on its SPI bus)")
    ap.add_argument("--lora-sf", type=int, default=9, choices=range(7, 13), metavar="7..12",
                    help="spreading factor: higher reaches further and costs "
                         "exponentially more airtime")
    ap.add_argument("--lora-cr", type=int, default=5, choices=[5, 6, 7, 8], metavar="5..8",
                    help="coding rate denominator (4/5 .. 4/8)")
    ap.add_argument("--lora-bw", type=int, default=125000,
                    choices=[125000, 250000, 500000],
                    help="bandwidth in Hz. The SX1276 supports more, but these are the "
                         "ones used in US 902-928 operation: 125 kHz (the normal "
                         "channels), 250 kHz, and 500 kHz (the wide channel). Doubling "
                         "the bandwidth halves the airtime and costs ~3 dB of "
                         "sensitivity.")
    ap.add_argument("--lora-power", type=int, default=14, help="TX power in dBm")
    ap.add_argument("--lora-port", default=None,
                    help="serial backend: the port the radio is on, e.g. /dev/ttyUSB0")
    ap.add_argument("--lora-verbose", action="store_true",
                    help="print fragments / retransmissions / airtime for every message")
    # pyphy channel knobs
    # Named exactly as the modem names them (drivers/usrp/src/main.cpp), so a flag found
    # in PARAMETERS.md or a radio.sh command is typed identically here.
    # Default ON: the per-packet PHY numbers are the first thing anyone asks for
    # when a link misbehaves, and they cost nothing -- the modem already has both
    # the sent and received symbols in hand when it computes them.
    ap.add_argument("--phy-features", dest="phy_features", action="store_true",
                    default=True,
                    help="print one [PHY-FEAT] line per packet: measured SNR, EVM, "
                         "BER, bit errors, scheme/FEC (default: on)")
    ap.add_argument("--no-phy-features", dest="phy_features", action="store_false",
                    help="silence the per-packet [PHY-FEAT] lines")
    ap.add_argument("--usrp-set", action="append", metavar="KEY=VALUE", default=[],
                    help="any other USRP modem variable, by its own name — repeatable. "
                         "e.g. --usrp-set det_mult=5 --usrp-set viz=true. "
                         "Full list: docs/PARAMETERS.md or sdr_system --help")
    ap.add_argument("--lora-set", action="append", metavar="KEY=VALUE", default=[],
                    help="any other LoRa driver variable, by its own name — repeatable. "
                         "e.g. --lora-set seed=7 --lora-set reply_timeout=60")
    ap.add_argument("--waveform", default="sc", choices=["sc", "ofdm"],
                    help="USRP waveform: single-carrier, or OFDM (CFO-robust — worth "
                         "trying on a marginal link). Both ends must agree.")
    ap.add_argument("--tx-subdev", default="A:A", metavar="SPEC",
                    help="USRP transmit RF channel (B210: A:A = RF A, A:B = RF B)")
    ap.add_argument("--rx-subdev", default="A:0", metavar="SPEC",
                    help="USRP receive RF channel (N210/X310: A:0)")
    ap.add_argument("--tx-ant", default="TX/RX", metavar="PORT",
                    help="USRP transmit connector (default TX/RX)")
    ap.add_argument("--rx-ant", default="RX2", metavar="PORT",
                    help="USRP receive connector (default RX2)")
    ap.add_argument("--scheme", "--modulation", dest="scheme", default="QPSK",
                    help="USRP modulation (BPSK/QPSK/8-PSK/16-QAM/DBPSK/DQPSK). "
                         "--modulation is the same flag.")
    ap.add_argument("--fec", default="turbo", choices=["", "conv", "ldpc", "turbo"],
                    help="USRP forward error correction. LoRa has its coding rate "
                         "(--lora-cr) and its CRC in the chip instead.")
    ap.add_argument("--sim-snr-db", "--snr-db", dest="snr_db", type=float, default=8.0,
                    help="SIMULATION ONLY (--snr-db is the older spelling): the link SNR the simulated channels model — "
                         "--usrp-backend pyphy adds AWGN at this Es/N0, and --lora-backend "
                         "sim tests it against the spreading factor's demodulator floor. On "
                         "REAL hardware SNR is MEASURED, not set: drive the link with "
                         "--tx-gain/--rx-gain (USRP) or --lora-power/--lora-sf (LoRa) and read "
                         "the SNR the receiver reports back.")
    # radio knobs
    ap.add_argument("--radio", default="",
                    help="THIS node's USRP: serial=30CD424 (B210) or addr=192.168.40.2 "
                         "(X310/N210); a bare serial or IP also works. Sets both --tx-args "
                         "and --rx-args, so one flag names the radio this process owns. "
                         "Give --tx-args/--rx-args instead when a node has two radios.")
    ap.add_argument("--tx-args", default="", help="UHD device args of the transmit radio")
    ap.add_argument("--rx-args", default="", help="UHD device args of the receive radio")
    ap.add_argument("--ack-host", default="127.0.0.1")
    ap.add_argument("--ack-port", type=int, default=5599,
                    help="TCP port the USRP ARQ acknowledgement travels on (default "
                         "5599). Two nodes sharing a host need different ones, which is "
                         "what a topology file's ports.ack is for.")
    ap.add_argument("--net-host", default="127.0.0.1")
    ap.add_argument("--net-port", type=int, default=5700,
                    help="TCP reply port this node SERVES to the node upstream of it")
    ap.add_argument("--down-host", default=None,
                    help="relay only: host of the next hop downstream")
    ap.add_argument("--down-port", type=int, default=None,
                    help="relay only: that node's --net-port (default: --net-port + 1)")
    return ap


def main():
    ap = build_parser()
    a = ap.parse_args()
    a.role_index = a.hub_index = None
    a._typed = _typed_flags(ap)         # what was actually typed, vs what merely defaulted
    a._from_profile = set()             # ...and what a survey filled in, which a topology may overwrite
    # Captured BEFORE any layer injects: once the survey and the topology have appended
    # their own --usrp-set entries, "what was typed" is no longer recoverable from it.
    a._typed_usrp = {kv.split("=", 1)[0].strip().replace("-", "_")
                     for kv in (getattr(a, "usrp_set", []) or []) if "=" in kv}

    # THE USER VIEW starts here, before any layer below announces anything, so the
    # experimenter sees their algorithm and the channel and the rest goes to the log.
    # Not for --print-plan: there the platform's resolution IS what was asked for.
    if not a.print_plan:
        console.install(view=a.view, report=a.channel_report, algo=a.algo,
                        role=(a.role or (f"node {a.node}" if a.node is not None else "loopback")),
                        phy=CHANNEL_ALIASES.get(a.channel, a.channel),
                        phy_log=a.phy_log)

    # the wiring file, when --topology names one: it fills in everything about THIS node
    # that was not typed on the command line (role, ports, hosts, radio, medium).
    # What prepare_phy measured on this testbed goes on FIRST, so the topology's
    # own _set can still overwrite it (that helper only defers to flags the
    # experimenter actually typed). The resulting order is
    #     explicit flag  >  topology file  >  phy profile  >  built-in default
    # which is right: the first two are someone stating an intent, while the
    # profile is only a measurement of where this radio happens to be standing.
    apply_phy_profile(ap, a)

    topo = apply_topology(ap, a)
    apply_ack(ap, a, topo)

    # A peer named with @ is resolved through the shared workspace before anything
    # tries to dial it, then we say how another machine reaches US.
    check_freq_units(a)
    apply_quiet_phy(ap, a)
    warn_rf_ack_one_carrier(a)
    resolve_peer_hosts(a)
    announce_ports(a)
    warn_unpinned_carrier(a, topo)

    if a.node is not None:
        a.node = int(a.node)                # a name has been resolved to its index

    if a.role is None:                      # --node 3 alone means "I am one peer of the network"
        a.role = "peer" if a.node is not None else "loopback"

    if a.print_plan:
        print_plan(a, topo)
        return

    if a.radio:                             # one flag names the radio this node process owns
        dev = device_args(a.radio)
        a.tx_args = a.tx_args or dev        # explicit --tx-args/--rx-args still win
        a.rx_args = a.rx_args or dev
        print(f"[run_algo] radio: tx_args={a.tx_args!r} rx_args={a.rx_args!r}")

    kind_sel = CHANNEL_ALIASES.get(a.channel, a.channel)
    warn_foreign_flags(a, ap, kind_sel)
    warn_simulation_only_flags(a, ap, kind_sel, a.role or "loopback")
    if kind_sel != "ideal" or a.node is not None or a.role in ("tx", "rx", "relay"):
        kind_band = kind_sel if kind_sel != "ideal" else "usrp"
        # every carrier this node actually tunes -- an RF ACK on a second frequency is
        # as subject to the band as the data is, and checking only the common one let
        # half the link sit outside it unremarked
        # name the flag the carrier actually came from: "--freq 2450 is outside the
        # band" sends the reader to a flag they may not have typed when it was
        # --rx-freq that put the ACK up there.
        seen = {}
        for mhz, flag in ((a.freq, "--freq"), (rx_mhz(a), "--rx-freq"),
                          (tx_mhz(a), "--tx-freq")):
            seen.setdefault(mhz, flag)
        for mhz, flag in seen.items():
            check_band(mhz, kind_band, flag)

    factory, how, mod = load_app_factory(a.algo)
    alias2t, t2alias = role_map(mod)
    transport, algo_role = resolve_role(a.role, alias2t, t2alias, a.algo)
    print(f"[run_algo] loaded algorithms/{a.algo} via {how}")
    if algo_role is not None and algo_role != transport:
        print(f"[run_algo] role {algo_role!r} -> PHY end {transport!r}")

    ch = None
    if transport == "loopback":
        ch = build_channel(a)
        # both ends in one process, each built under its OWN role name
        ini = factory(t2alias["tx"], index=0, total=2)
        res = factory(t2alias["rx"], index=1, total=2)
        st = pl.run_loopback(ini, res, ch, steps=a.steps)
        print(f"[run_algo] loopback done: {st['delivered']}/{st['steps']} round-trips "
              f"delivered over channel={ch.name}")
    elif transport == "chain":
        # MULTI-HOP archetype: initiator -> N relays -> responder, every hop over the PHY
        ch = build_channel(a)
        n_chain = a.relays + 2
        nodes = ([factory(t2alias["tx"], index=0, total=n_chain)]
                 + [factory(t2alias["relay"], index=1 + i, total=n_chain)
                    for i in range(a.relays)]
                 + [factory(t2alias["rx"], index=n_chain - 1, total=n_chain)])
        st = pl.run_chain(nodes, ch, steps=a.steps)
        print(f"[run_algo] chain done ({a.relays} relay(s), {2*(a.relays+1)} hops/round-trip, "
              f"channel={ch.name}): {st['delivered']}/{st['steps']} round-trips delivered "
              f"over {st['hops']} hops")
    elif transport == "gossip":
        # DECENTRALISED archetype: N peers over a graph, no server and no access point
        ch = build_channel(a)
        peer = t2alias["tx"]                      # every node runs the same program
        try:
            pl.gossip_edges(a.agents, a.topology)          # validate before building nodes
        except ValueError as e:
            sys.exit(f"--topology: {e}")
        nodes = [factory(peer, index=i, total=a.agents) for i in range(a.agents)]
        st = pl.run_gossip(nodes, ch, rounds=a.steps, topology=a.topology)
        print(f"[run_algo] gossip done ({st['nodes']} peers, {a.topology} graph, "
              f"{st['edges']} edges, channel={ch.name}): {st['rounds']} rounds, "
              f"{st['exchanges']} exchanges, {st['hops']} PHY hops, {st['lost']} lost")
        if callable(getattr(mod, "report", None)):        # optional end-of-run summary
            mod.report([getattr(nd, "_src", nd) for nd in nodes])
    elif transport == "multi":
        ch = build_channel(a)
        agents = [factory("agent", index=i, total=a.agents)       # N independent agents
                  for i in range(a.agents)]
        st = pl.run_slotted(agents, ch, slots=a.steps)
        ptx = [getattr(g._src, "p_transmit", lambda: float("nan"))() for g in agents]
        n = a.agents
        opt = (1 - 1.0 / n) ** (n - 1)                        # slotted-ALOHA optimal throughput
        print(f"[run_algo] multi done ({n} agents, channel={ch.name}, {st['slots']} slots): "
              f"throughput={st['delivered']/max(1,st['slots']):.2f}/slot "
              f"(slotted-ALOHA optimum = {opt:.2f})  "
              f"collision-rate={st['collisions']/max(1,st['slots']):.2f}  "
              f"per-agent P(transmit)=[{', '.join(f'{p:.2f}' for p in ptx)}]")
        # Collisions are decided ABOVE the PHY (two transmitters in a slot never reach
        # transfer()), so the channel summary alone reads 100% delivered while half the
        # slots collided. The contention is channel state too: say it in the user view.
        sl = max(1, st["slots"])
        console.result(f"[channel] MAC   {n} agents, {st['slots']} slots: "
                       f"throughput {st['delivered']/sl:.2f}/slot (slotted-ALOHA "
                       f"optimum {opt:.2f}), collisions {st['collisions']/sl:.2f}, "
                       f"idle {st['idle']/sl:.2f}; P(transmit) per agent "
                       f"[{', '.join(f'{p:.2f}' for p in ptx)}]")
    elif transport == "aircomp":
        # COMPUTE archetype: N sensors superpose -> AP recovers Σ v_i (the app owns the driver)
        if not callable(getattr(mod, "run", None)) or not callable(getattr(mod, "make", None)):
            sys.exit(f"algorithms/{a.algo} needs make(role) + run(sensors, ...) for --role aircomp")
        sensors = [mod.make("sensor") for _ in range(a.agents)]
        mod.run(sensors, snr_db=a.snr_db, steps=a.steps)
    elif transport == "peer":
        # ONE node of a decentralised network, in its own process (its own terminal or
        # its own computer). It is both TX and RX, at different steps of the round.
        if a.node is None:
            sys.exit("--role peer needs --node K (which node am I, 0-based). "
                     "Use --agents for how many nodes there are, --topology for the graph.")
        hosts = [h.strip() for h in a.peers.split(",") if h.strip()] or None
        os.environ["UNION_ROLE"] = "peer"        # tell the algorithm it is running standalone
        # the PHY the experimenter picked decides how peers exchange, unless overridden
        kind = CHANNEL_ALIASES.get(a.channel, a.channel)
        peer_link = a.peer_link or ("lora" if kind == "lora" else "tcp")
        if peer_link == "lora":
            _refuse_noack(a, "the LoRa peer link")
        try:
            dial_ports = [int(p) for p in a.peer_ports.split(",") if p.strip()] or None
            link = pl.PeerLink(node_id=a.node, n_nodes=a.agents, topology=a.topology,
                               peers=hosts, base_port=a.peer_port, link=peer_link,
                               peer_ports=dial_ports, ack_port=a.ack_port,
                               tx_args=a.tx_args, rx_args=a.rx_args, scheme=a.scheme,
                               waveform=a.waveform, tx_subdev=a.tx_subdev,
                               rx_subdev=a.rx_subdev, tx_ant=a.tx_ant, rx_ant=a.rx_ant,
                               extra_cfg=_usrp_extra(a),
                               lora_backend=a.lora_backend, lora_port=a.lora_port,
                               lora_sf=a.lora_sf, lora_cr=a.lora_cr, lora_bw=a.lora_bw,
                               lora_power=a.lora_power, lora_snr_db=a.snr_db,
                               ack_transport=a.ack_transport, noack_lead_s=a.noack_lead)
        except ValueError as e:
            sys.exit(str(e))
        app = factory(algo_role, index=a.node, total=a.agents)
        n = 0
        try:
            while n < a.steps and link.step(app):
                n += 1
        finally:
            link.close()
        print(f"[run_algo] node {a.node}/{a.agents} done: {n} rounds over the "
              f"{a.topology} graph ({peer_link})")
        if callable(getattr(mod, "report", None)):
            mod.report([getattr(app, "_src", app)])
    else:
        # ONE end of the link, in its own process (the other end runs on the peer host).
        # The link is driven by the PHY end (tx/rx/relay); the app is built under its own
        # name. WHICH PHY carries it is --channel, exactly as for the group runners: the
        # roles are the middleware's, not any one driver's.
        link = console.watch_link(build_link(a, transport), "lora")
        app = factory(algo_role, index=a.role_index, total=a.clients)
        n = 0
        try:
            while link.step(app):
                n += 1
                if transport == "tx" and n >= a.steps:
                    break
        finally:
            # a node that stops because it ran out of --steps still owes the other end a
            # goodbye — without it the far side waits for a round that never comes
            if callable(getattr(link, "close", None)):
                link.close()
        print(f"[run_algo] {algo_role} ({transport}) done: {n} steps")

    # What did the PHY actually cost? For LoRa this is the headline number — the
    # airtime an experiment would really have spent on the air.
    if ch is not None and hasattr(ch, "stats"):
        print(f"[run_algo] {ch.name} PHY: {ch.stats()}")


if __name__ == "__main__":
    main()
