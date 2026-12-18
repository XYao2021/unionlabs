// ============================================================
//  main.cpp — QPSK transceiver test entry point
//  Supports --mode source (TX) and --mode sink (RX).
//  All PHY parameters are set via command-line flags.
// ============================================================

#include <boost/program_options.hpp>
#include <boost/format.hpp>
#include <uhd/utils/safe_main.hpp>

#include <iostream>
#include <csignal>
#include <thread>
#include <chrono>
#include <vector>
#include <string>
#include <memory>
#include <cmath>
#include <algorithm>
#include <random>
#include <fstream>

#include "physical_layer.hpp"
#include "ACQ_stop_and_wait.hpp"
#include "fec.hpp"
#include "viz.hpp"
#include "phy_tap.hpp"
#include <sstream>
#include "lora.hpp"
#include <filesystem>
#include "phy_log.hpp"

namespace po = boost::program_options;

// ─────────────────────────────────────────────────────────────
int UHD_SAFE_MAIN(int argc, char* argv[])
{
    // ── Parameter declarations ──────────────────────────────
    PHYSICAL_CONFIG config;

    std::string mode;
    int         timeout_ms      = 3000;
    int         timer_interval  = 20;      // sink poll interval (ms); sets ACK latency
    int         max_attempts    = 50;      // source_arq: give up on a chunk after N (0=never)
    bool        serve_forever   = false;   // sink_arq: keep the radio warm, re-accept per source
    bool        on_demand       = false;   // source_arq: keep the radio warm, send one packet per stdin line
    int         num_bits        = 1000;
    int         interval_ms     = 3000;
    int         tx_reps         = 20;      // one-way (role tx) repetitions
    double      rx_idle_timeout = 8.0;     // role rx: auto-stop after N s of no bursts
    bool        stop_on_complete = true;   // role rx: stop as soon as every chunk verified
    bool        marl_report     = false;   // role rx: emit a machine line per CRC-OK burst (MARL AP)
    bool        skip_rate_check = false;   // bypass the rate-chain consistency check
    bool        quiet_phy       = false;   // silence per-block pipeline chatter (see phy_log.hpp)
    std::string tx_mode         = "burst"; // burst (finite, gaps) | continuous (until Ctrl-C)
    std::string message_type    = "bytes"; // bytes | random | sine | cosine
    std::string message_str;               // override text for --message-type bytes
    std::string payload_file;              // TX: send raw bytes from this file (binary payload)
    std::string out_file;                  // RX: write decoded payload bytes to this file
    std::string ber_expected_file;         // RX: known TX payload -> per-burst BER diagnostic
    double      tone_freq       = 100e3;   // sine/cosine baseband freq (Hz)
    float       tone_amp        = 0.5f;    // sine/cosine amplitude (< 1.0)
    double      chirp_bw        = 0.0;     // LoRa/CSS chirp sweep bandwidth (Hz); 0 -> full tx-rate band
    int         chirp_sf        = 7;       // LoRa spreading factor (7-12); symbol dur = 2^SF / bandwidth
    bool        chirp_down      = false;   // generate a down-chirp instead of an up-chirp
    double      sense_window_ms   = 10.0;  // role sense: energy-integration window (ms)
    double      sense_threshold_db = -30.0;// role sense: busy if avg power_db exceeds this
    int         sense_count       = 1;     // role sense: number of windows to report
    bool        viz_on          = true;    // dump signals + save plots (default on)
    std::string viz_dir         = "results/phy_outputs";
    std::string rx_tap;                    // --rx-tap: RX stages to dump IQ from
    int         rx_tap_max      = 20;      // per-stage cap on tapped blocks
    std::string preamble_type;
    size_t      bytes_length    = 125;

    // ── CLI options ─────────────────────────────────────────
    // Wide line_length (200) so --help doesn't hard-break long words mid-token
    // (keeps each description clean for the auto-generated Python API / PARAMETERS.md).
    po::options_description desc("Allowed options", 200);
    desc.add_options()
        ("help", "show this help message")
        ("config", po::value<std::string>(),
                     "read options from a config file (one 'name = value' per line, "
                     "'#' comments; use the long option name without '--'). Any option "
                     "given on the COMMAND LINE overrides the file. Generate a fully "
                     "defaulted template with:  sdr_system --help  (or see phy.cfg).")

        // Mode
        ("mode",     po::value<std::string>(&mode)->default_value("source"),
                     "Operation mode: source or sink")
        ("role",     po::value<std::string>(&config.role)->default_value("both"),
                     "tx = transmit only (one B210), rx = receive only (other B210), "
                     "source_arq / sink_arq = the two ends of stop-and-wait ARQ, "
                     "sense = channel-occupancy sensing (RX energy over a window, no decode), "
                     "both = original single-box full-duplex/loopback")
        ("tx-reps",  po::value<int>(&tx_reps)->default_value(20),
                     "role tx: how many times to cycle through all chunks (one-way, no ACK)")
        ("rx-idle-timeout", po::value<double>(&rx_idle_timeout)->default_value(8.0),
                     "role rx: auto-stop and print the message after this many seconds "
                     "with no new bursts (TX has finished). 0 = run until Ctrl-C")
        ("stop-on-complete", po::value<bool>(&stop_on_complete)->default_value(true),
                     "role rx: stop as soon as every chunk of a finite message "
                     "(bytes / fixed-length random) is CRC-verified (default true). "
                     "false = keep receiving (collect duplicates / measure the link) "
                     "until the idle timeout or Ctrl-C. Ignored for continuous TX.")
        ("marl-report", po::value<bool>(&marl_report)->default_value(false),
                     "role rx: emit one machine-readable line per CRC-OK burst — "
                     "'[BURST] id=<payload byte0> idx=<i> tot=<t> nbytes=<n> hex=<HEX>' — "
                     "for the MARL multi-agent AP to route an ACK to the transmitting "
                     "agent (payload byte 0 = agent id). No effect on the decoded message.")
        ("ack-transport", po::value<std::string>(&config.ack_transport)->default_value("tcp"),
                     "ARQ ACK channel: tcp (default, ACK over a socket — no reverse RF "
                     "needed) or rf (ACK over the second RF path, RF B)")
        ("ack-host", po::value<std::string>(&config.ack_host)->default_value("127.0.0.1"),
                     "TCP ACK: host/IP of the sink that the source connects to "
                     "(default localhost)")
        ("ack-port", po::value<int>(&config.ack_port)->default_value(5599),
                     "TCP ACK: socket port")
        ("skip-rate-check", po::value<bool>(&skip_rate_check)->default_value(false)->implicit_value(true),
                     "bypass the startup rate-chain consistency check (run even if rates mismatch)")
        ("quiet-phy", po::value<bool>(&quiet_phy)->default_value(false)->implicit_value(true),
                     "silence the per-block pipeline chatter ([MODULATION] [DEMODULATION] "
                     "[FILTER] [DETECTOR] [AGC] [DIFF_ENCODE] [PSD] -- one or more lines per "
                     "block per stage, saying only that a block passed through). Diagnosis is "
                     "never silenced: [ACQ], CRC, ARQ progress, clip guard, RX timeouts, "
                     "[BER], [ERROR] and [WARNING] always print")
        ("viz", po::value<bool>(&viz_on)->default_value(true),
                     "capture TX/RX signals and auto-save the plot to "
                     "<viz-dir>/<scheme>/figure.png (default true; --viz false disables)")
        ("viz-dir", po::value<std::string>(&viz_dir)->default_value("results/phy_outputs"),
                     "base directory for --viz output, relative to the working directory "
                     "(a per-modulation subfolder is made). Defaults under results/ so a "
                     "run does not scatter output across the repo root.")
        ("rx-tap", po::value<std::string>(&rx_tap)->default_value(""),
                     "dump the IQ samples LEAVING one or more RX stages to "
                     "<viz-dir>/<scheme>/taps/<stage>/block_<id>.txt. Comma-separated, "
                     "in pipeline order: recv,detect,agc,mf,sync,cfo,phase,eq. Unlike "
                     "--viz these are raw -- 'detect' is taken before the AGC rescales "
                     "the burst to RMS 1.0, so absolute amplitude survives -- and many "
                     "blocks are kept rather than only the first. A tap does NOT cut the "
                     "chain: the stage still feeds the next one and the run proceeds "
                     "normally, so CRC/BER stay meaningful.")
        ("rx-tap-max", po::value<int>(&rx_tap_max)->default_value(20),
                     "--rx-tap: most blocks written PER STAGE (<=0 = unlimited). One file "
                     "per block, written synchronously inside the pipeline, so an uncapped "
                     "tap on a long run both floods the folder and slows the chain.")
        ("timeout",  po::value<int>(&timeout_ms)->default_value(3000),
                     "ACK timeout in ms (source)")
        ("timer_interval", po::value<int>(&timer_interval)->default_value(20),
                     "sink FIFO poll interval in ms — this SETS the ACK round-trip "
                     "latency, so keep it small (was 1000, which made ARQ ~5x slower)")
        ("max-attempts", po::value<int>(&max_attempts)->default_value(50),
                     "source_arq: give up on a chunk after this many un-ACKed sends. "
                     "0 = never give up (keeps TX/RX in lockstep on a marginal link, "
                     "since a given-up chunk desyncs a paired sender/receiver loop).")
        ("serve-forever", po::value<bool>(&serve_forever)->default_value(false)->implicit_value(true),
                     "sink_arq: act as a persistent access point — keep the radio warm "
                     "and re-accept a new source per session instead of exiting after one "
                     "message (for fire-on-demand random access, e.g. the MARL bridge).")
        ("on-demand", po::value<bool>(&on_demand)->default_value(false)->implicit_value(true),
                     "source_arq: warm transmitter — keep the radio warm and send ONE "
                     "packet each time a line is read on stdin, printing 'RESULT acked=0|1' "
                     "per fire. No per-fire radio re-init (pairs with a --serve-forever AP).")

        // Message
        ("num_bits", po::value<int>(&num_bits)->default_value(1000),
                     "Payload bits per packet")
        ("interval", po::value<int>(&interval_ms)->default_value(3000),
                     "TX interval between packets (ms)")
        ("tx-mode", po::value<std::string>(&tx_mode)->default_value("burst"),
                     "role tx transmission mode: burst (discrete packets/tone bursts "
                     "with --interval gaps, repeated --tx-reps times then stop) or "
                     "continuous (transmit until Ctrl-C — a continuous data loop or "
                     "an unbroken carrier for sine/cosine)")
        ("message-type", po::value<std::string>(&message_type)->default_value("bytes"),
                     "payload: bytes (given text, default Star Wars crawl; set with "
                     "--message) | random (num_bits random bits) | sine | cosine "
                     "(raw baseband test tone) | chirp (LoRa/CSS up-chirp sweep; see "
                     "--chirp-bw/--chirp-sf) — raw waveforms are role tx/rx only)")
        ("message", po::value<std::string>(&message_str),
                     "text payload for --message-type bytes (overrides the default "
                     "Star Wars crawl)")
        ("bytes-length", po::value<size_t>(&bytes_length)->default_value(125),
                     "payload bytes per chunk (default 125). Larger chunks amortise the "
                     "per-burst detect/sync/ACK overhead — higher throughput. MUST match "
                     "on TX and RX. The receiver accepts at most 64 chunks per message "
                     "(a sanity guard on the header, not a field limit — idx and tot are "
                     "8-bit), so the largest message is 64 x this value.")
        ("payload-file", po::value<std::string>(&payload_file),
                     "TX: send the raw bytes of this file as the payload (binary, e.g. a "
                     "serialized gradient). Overrides --message / --message-type.")
        ("out-file", po::value<std::string>(&out_file),
                     "RX (rx / sink_arq): write the decoded payload as raw bytes to this "
                     "file (pairs with --payload-file for a binary byte-pipe).")
        ("ber-expected", po::value<std::string>(&ber_expected_file),
                     "rx / sink_arq: file with the KNOWN transmitted message; every "
                     "rejected burst is then scored against it, printing pre-FEC BER vs "
                     "the closest chunk. ~50% = the bits are not framed where sync thinks "
                     "they are; a few % = link margin; ~0% = only the header/CRC disagrees.")
        ("sense-window", po::value<double>(&sense_window_ms)->default_value(10.0),
                     "role sense: energy-integration window in ms (default 10)")
        ("sense-threshold-db", po::value<double>(&sense_threshold_db)->default_value(-30.0),
                     "role sense: channel is 'busy' when the window's avg power (dB) "
                     "exceeds this. Calibrate to your gain/noise floor (channel_sense.py "
                     "can auto-calibrate).")
        ("sense-count", po::value<int>(&sense_count)->default_value(1),
                     "role sense: number of consecutive windows to measure/report "
                     "(0 = stream forever until Ctrl-C — for a persistent sensing feed)")
        ("tone-freq", po::value<double>(&tone_freq)->default_value(100e3),
                     "sine/cosine baseband frequency in Hz (default 100 kHz)")
        ("tone-amp", po::value<float>(&tone_amp)->default_value(0.5f),
                     "sine/cosine amplitude, keep < 1.0 to avoid DAC clipping")
        ("chirp-bw", po::value<double>(&chirp_bw)->default_value(0.0),
                     "LoRa/CSS chirp sweep bandwidth in Hz (--message-type chirp); "
                     "0 = full sampled band (tx-rate)")
        ("chirp-sf", po::value<int>(&chirp_sf)->default_value(7),
                     "LoRa spreading factor 7-12; chirp symbol duration = 2^SF / bandwidth")
        ("chirp-down", po::value<bool>(&chirp_down)->default_value(false)->implicit_value(true),
                     "generate a down-chirp instead of an up-chirp (default up)")
        ("preamble", po::value<std::string>(&preamble_type)->default_value("m-sequence"),
                     "Preamble type: m-sequence or zadoff")
        ("m",        po::value<int>(&config.preamble_length)->default_value(6),
                     "m-sequence order (length = 2^m-1). Default 6 (63 symbols): on N210 "
                     "links a 31-symbol preamble (m=5) failed to acquire. MUST match on TX and RX.")
        ("add_preamble", po::value<bool>(&config.add_preamble)->default_value(true),
                     "Prepend preamble to each packet")

        // Filter
        ("U",           po::value<int>(&config.U)->default_value(2),
                        "TX pulse-shaper upsampling factor (wire sps = U/D)")
        ("D",           po::value<int>(&config.D)->default_value(1),
                        "TX pulse-shaper downsampling factor (wire sps = U/D)")
        ("filter_type", po::value<std::string>(&config.filter_type)->default_value("rrc"),
                        "Filter type: rrc / rc / lp")
        ("symbol_rate", po::value<double>(&config.symbol_rate)->default_value(0.8e6),
                        "Symbol rate (Hz)")
        ("num_taps",    po::value<int>(&config.num_taps)->default_value(151),
                        "Filter tap count")
        ("roll_off",    po::value<double>(&config.roll_off)->default_value(0.25),
                        "Roll-off factor")
        ("num_threads", po::value<int>(&config.num_threads)->default_value(1),
                        "FFT threads")

        // TX hardware
        ("tx-args",   po::value<std::string>(&config.tx_args)->default_value(""),
                      "UHD TX device args (e.g. serial=XXXXXXX)")
        ("tx-rate",   po::value<double>(&config.tx_rate)->default_value(1.6e6),
                      "TX sample rate (Hz) = symbol_rate * U/D")
        ("tx-freq",   po::value<double>(&config.tx_freq)->default_value(2.412e9),
                      "TX centre frequency (Hz)")
        ("tx-gain",   po::value<double>(&config.tx_gain)->default_value(20.0),
                      "TX gain (dB)")
        ("tx-bw",     po::value<double>(&config.tx_bw)->default_value(1.0e6),
                      "TX bandwidth (Hz)")
        ("tx-ant",    po::value<std::string>(&config.tx_ant)->default_value("TX/RX"),
                      "TX antenna port")
        ("tx-channel",po::value<int>(&config.tx_channel)->default_value(0),
                      "TX channel index")
        ("tx-subdev", po::value<std::string>(&config.tx_subdev)->default_value("A:A"),
                      "TX subdev spec")

        // RX hardware
        ("rx-args",   po::value<std::string>(&config.rx_args)->default_value(""),
                      "UHD RX device args")
        ("rx-rate",   po::value<double>(&config.rx_rate)->default_value(1.6e6),
                      "RX sample rate (Hz) = tx_rate (integer samples/symbol)")
        ("rx-freq",   po::value<double>(&config.rx_freq)->default_value(2.412e9),
                      "RX centre frequency (Hz)")
        ("rx-gain",   po::value<double>(&config.rx_gain)->default_value(30.0),
                      "RX gain (dB)")
        ("rx-bw",     po::value<double>(&config.rx_bw)->default_value(1.0e6),
                      "RX bandwidth (Hz)")
        ("rx-ant",    po::value<std::string>(&config.rx_ant)->default_value("RX2"),
                      "RX antenna port")
        ("rx-channel",po::value<int>(&config.rx_channel)->default_value(0),
                      "RX channel index")
        ("rx-subdev", po::value<std::string>(&config.rx_subdev)->default_value("A:A"),
                      "RX subdev spec")

        // Common RF
        ("ref",      po::value<std::string>(&config.ref)->default_value("internal"),
                     "Clock reference: internal / external / mimo")
        ("settling", po::value<double>(&config.settling_time)->default_value(0.2),
                     "Settling time (s)")
        ("uhd_timeout", po::value<double>(&config.uhd_timeout)->default_value(1000.0),
                     "UHD TX timeout (ms)")

        // Energy detection
        ("alpha",
         po::value<float>(&config.alpha)->default_value(0.95f),
         "Energy-detector IIR smoothing: filtered = (1-alpha)*inst + alpha*prev, "
         "so LARGER alpha = MORE smoothing. The old 0.02 barely smoothed, so the "
         "detector fired on every noise spike (thousands of false bursts) and cut "
         "real bursts apart on the RRC envelope. 0.95 (~20-sample time constant) "
         "gives one clean capture per burst.")
        ("energy_threshold",
         po::value<float>(&config.energy_threshold)->default_value(1e-7f),
         "Fixed energy threshold (used only if the adaptive detector is off). "
         "Alias: --det-threshold")
        ("det-threshold", po::value<float>(),
         "alias for --energy_threshold (fixed detector threshold)")
        ("energy_packet_size",
         po::value<size_t>(&config.energy_packet_size)->default_value(3300),
         "Samples to collect after energy detection")
        ("IIR_window_size",
         po::value<size_t>(&config.IIR_window_size)->default_value(20),
         "IIR window size")
        ("IIR_threshold_adaptive",
         po::value<bool>(&config.IIR_threshold_adaptive)->default_value(true),
         "Use the auto (adaptive) detection threshold = noise_floor × multiplier. "
         "Alias: --det-adaptive")
        ("det-adaptive", po::value<bool>(),
         "alias for --IIR_threshold_adaptive (use the auto detector threshold)")
        ("IIR_threshold_multiplier",
         po::value<float>(&config.IIR_threshold_multiplier)->default_value(5.0f),
         "Auto detector threshold = measured noise_floor × this. RAISE it "
         "over-the-air (e.g. 10-30) so the detector fires only on real bursts, "
         "not ambient RF; too high and it misses weak bursts. Alias: --det-mult")
        ("det-mult", po::value<float>(),
         "alias for --IIR_threshold_multiplier (auto-threshold noise multiplier)")
        ("det-continuous",
         po::value<bool>(&config.det_continuous_track)->default_value(true),
         "Continuously re-track the noise floor during idle (default true), vs a "
         "one-shot startup calibration. Robust to drifting ambient noise.")

        // Synchronisation
        ("sps_sync",
         po::value<int>(&config.sps_sync)->default_value(5),
         "Samples per symbol at match-filter output")
        ("sync_threshold",
         po::value<float>(&config.sync_threshold)->default_value(15.0f),
         "ACQ correlation threshold — raise it over-the-air so ambient-noise bursts "
         "are rejected (a real preamble peaks near the preamble length ~31 after AGC; "
         "noise correlates far lower). Watch the '[ACQ]   Peak correlation' lines and "
         "set it below the true peak but above the noise. Alias: --sync-threshold")
        ("sync-threshold",
         po::value<float>(),
         "alias for --sync_threshold (hyphenated spelling)")
        ("recv_msg_len",
         po::value<int>(&config.message_length)->default_value(508),
         "Data symbols to extract (QPSK: 1016bits/2bps=508)")

        // Receiver buffering
        ("samps_per_buff",
         po::value<int>(&config.samps_per_buff)->default_value(10000),
         "Samples per UHD receive buffer")
        ("num_recv_request",
         po::value<int>(&config.num_recv_request)->default_value(0),
         "Total samples to receive (0=continuous)")

        // AGC
        ("AGC_type",
         po::value<std::string>(&config.AGC_type)->default_value("Feed"),
         "AGC type: Feed or Closed")
        ("dc-block",
         po::value<bool>(&config.dc_block)->default_value(false),
         "Experimental per-burst DC-block high-pass on the RX (default false). "
         "A gentle cutoff barely dents the cable leakage; an aggressive one "
         "distorts the preamble and breaks sync — prefer --tx-dc-i/--tx-dc-q.")
        ("tx-dc-i",
         po::value<float>(&config.tx_dc_i)->default_value(0.0f),
         "Manual TX LO-leakage null, I component (normalized [-1,1]). Tune with "
         "--tx-dc-q to minimize the RX DC spike on a direct cable (dense QAM).")
        ("tx-dc-q",
         po::value<float>(&config.tx_dc_q)->default_value(0.0f),
         "Manual TX LO-leakage null, Q component (normalized [-1,1]).")

        // Modulation
        ("scheme",
         po::value<std::string>(&config.scheme)->default_value("QPSK"),
         "Modulation: QPSK / DQPSK / DBPSK / 16-QAM / ...")
        ("fec",
         po::value<bool>(&config.fec)->default_value(false),
         "Forward Error Correction (rate-1/2 K=7 convolutional + Viterbi). "
         "Corrects bit errors so a noisy link decodes error-free; must match on "
         "both ends. Halves the payload rate (2x the symbols).")
        ("fec_soft",
         po::value<bool>(&config.fec_soft)->default_value(false)->implicit_value(true),
         "Soft-decision decode (needs --fec true). RX passes per-bit LLRs to the "
         "decoder for ~2-3 dB coding gain vs hard-decision. Coherent schemes only "
         "(differential fall back to hard). RX-side only; TX unaffected. For LDPC "
         "this is the native decode path — recommended whenever --fec-type ldpc.")
        ("fec-type",
         po::value<std::string>(&config.fec_type)->default_value("conv"),
         "FEC code family (needs --fec true; must MATCH on both ends): "
         "conv = rate-1/2 K=7 convolutional + Viterbi (default), "
         "ldpc = rate-1/2 systematic IRA/staircase LDPC + min-sum belief propagation, "
         "turbo = rate-1/2 punctured PCCC (two (7,5) RSC + interleaver) + iterative "
         "max-log-MAP BCJR. ldpc/turbo are soft-native — pair with --fec_soft.")
        ("ldpc-k",
         po::value<int>(&config.ldpc_k)->default_value(256),
         "LDPC/turbo info-block size in bits. Payload is segmented into k-bit blocks "
         "(last zero-padded); both ends MUST use the same k so the code matches. "
         "Larger k codes better but adds latency.")
        ("fec-iters",
         po::value<int>(&config.fec_iters)->default_value(0),
         "Tuning: max decoder iterations (LDPC belief-prop / turbo BCJR). 0 = default "
         "(LDPC 50, turbo 6). Raise (e.g. turbo 8-12) if a marginal link won't "
         "converge. Decoder-only — need not match the other end.")
        ("fec-scale",
         po::value<float>(&config.fec_scale)->default_value(0.0f),
         "Tuning: min-sum (LDPC) / extrinsic (turbo) normalization scale, 0.7-0.9 "
         "typical. 0 = default 0.75. Decoder-only — need not match the other end.")
        ("ldpc-col-weight",
         po::value<int>(&config.ldpc_col_weight)->default_value(3),
         "Tuning: LDPC variable-node degree (default 3). Higher = denser code, "
         "sometimes stronger. CHANGES the parity-check matrix, so BOTH ends must "
         "match. Ignored by conv/turbo.")
        ("waveform",
         po::value<std::string>(&config.waveform)->default_value("sc"),
         "Waveform: sc (single-carrier) or ofdm. OFDM handles multipath/CFO "
         "natively (per-subcarrier equalization) — best for dense QAM.")
        ("ofdm-fft",
         po::value<int>(&config.ofdm_fft)->default_value(64),
         "OFDM FFT size (number of subcarriers)")
        ("ofdm-cp",
         po::value<int>(&config.ofdm_cp)->default_value(16),
         "OFDM cyclic-prefix length (>= channel delay spread)")
        ("allow-rate-coercion", po::value<bool>(&config.allow_rate_coercion)->default_value(false),
                     "Transmit/receive even when UHD could not give the exact --tx-rate / "
                     "--rx-rate you asked for. Off by default: a coerced rate leaves the "
                     "preamble correlating but drifts the payload's symbol timing, so the "
                     "link syncs and then decodes garbage. Prefer a rate the device can "
                     "hit exactly (master_clock_rate / integer).")
        ("tx-lead-us", po::value<double>(&config.tx_lead_us)->default_value(64.0),
                     "Silent lead-in (microseconds of zero samples) sent before every "
                     "burst so the transmit front end settles before the guard and "
                     "preamble. N210 SBX/CBX front ends pull the frequency for ~40 us "
                     "at each burst start. 0 = none (previous behaviour).")
        ("tx-spb", po::value<size_t>(&config.tx_spb)->default_value(0),
                     "Samples per send() call in the transmit loop (0 = the device's "
                     "get_max_num_samps()). Diagnostic: if a defect sits at a fixed "
                     "offset inside every burst, changing this moves it when a chunk "
                     "boundary is responsible, and leaves it put when one is not.")
        ("tx-scale", po::value<float>(&config.tx_scale)->default_value(1.0f),
                     "TX digital back-off for the single-carrier waveform, multiplied "
                     "into every sample before the DAC (1.0 = unchanged). fc32 full "
                     "scale is 1.0, so if [TX VALIDATE] reports a peak above that the "
                     "DAC is clipping — which distorts the payload while the preamble "
                     "still correlates. Try 0.7, then lower.")
        ("ofdm-tx-peak",
         po::value<float>(&config.ofdm_tx_peak)->default_value(0.5f),
         "OFDM TX peak scaling (high PAPR — keep the DAC out of clipping)")
        ("lora-sf",
         po::value<int>(&config.lora_sf)->default_value(8),
         "LoRa/CSS spreading factor 7-12 for --waveform lora (2^SF chips/symbol; "
         "higher = more processing gain / range, slower)")
        ("lora-sync-word",
         po::value<int>(&config.lora_sync_word)->default_value(0x12),
         "LoRa network id (2 sync symbols after the preamble); RX rejects frames with "
         "a different word. 18=0x12 private, 52=0x34 public. Must match TX & RX")
        ("sps",
         po::value<int>(&config.sps)->default_value(2),
         "Samples per symbol (informational)")

        // Timing recovery (timing_interp.hpp)
        ("timing",
         po::value<std::string>(&config.timing_mode)->default_value("interp"),
         "Symbol-timing recovery after ACQ: integer | interp | gardner | oerder. "
         "integer = legacy whole-sample ACQ choice (up to +-1/2 sample error: "
         "T/4 at 2 sps, which breaks 16-QAM+). interp = preamble-correlation "
         "fractional estimate + windowed-sinc interpolation (default; data-aided, "
         "no loop). gardner = interp start + Gardner TED loop that tracks "
         "sample-clock drift over long bursts (see --timing_loop_bw). oerder = "
         "Oerder-Meyr square-law estimate over the whole burst (non-data-aided). "
         "RX-side only.")
        ("timing_loop_bw",
         po::value<float>(&config.timing_loop_bw)->default_value(0.002f),
         "Gardner loop noise bandwidth BnT (--timing gardner only). Larger "
         "follows faster drift but adds jitter on dense QAM.")
        ("timing_damping",
         po::value<float>(&config.timing_damping)->default_value(0.707f),
         "Gardner loop damping factor (--timing gardner only)")

        // Carrier frequency offset
        ("cfo_prior_alpha",
         po::value<float>(&config.cfo_prior_alpha)->default_value(1.0f),
         "Cross-burst CFO estimate smoothing (EMA alpha). 1.0=per-burst (cold LO, "
         "default); <1.0 blends history (warm resident LO only, e.g. 0.5)")

        // Phase correction
        ("phase_loop_bw",
         po::value<float>(&config.phase_loop_bw)->default_value(0.02f),
         "Phase PLL loop bandwidth")
        ("phase_damping",
         po::value<float>(&config.phase_damping)->default_value(0.707f),
         "Phase PLL damping factor")

        // Equaliser (preamble_eq.hpp)
        ("eq_type",
         po::value<std::string>(&config.eq_type)->default_value("None"),
         "Channel equaliser, trained per burst on the known preamble (no blind "
         "convergence): none | ls | lms | dfe. ls = linear FIR, least-squares "
         "trained then frozen (safe for every scheme; removes static ISI from "
         "filters, residual timing and short multipath). lms = ls + decision-"
         "directed NLMS tracking (--eq_mu). dfe = ls feed-forward + decision-"
         "feedback taps (--eq_fb_taps) for strong post-cursor echoes. The decision "
         "delay is chosen per burst. (RLS is retired and maps to ls.) RX-side only.")
        ("eq_taps",
         po::value<int>(&config.eq_taps)->default_value(11),
         "Equaliser feed-forward taps (made odd). The 63-symbol preamble trains "
         "up to ~25 taps; more taps = more noise enhancement on clean links.")
        ("eq_fb_taps",
         po::value<int>(&config.eq_fb_taps)->default_value(3),
         "DFE feedback taps (--eq_type dfe)")
        ("eq_mu",
         po::value<float>(&config.eq_mu)->default_value(0.01f),
         "NLMS step for --eq_type lms, or dfe with --eq_dd. Keep <= 0.02 on dense QAM.")
        ("eq_dd",
         po::value<bool>(&config.eq_decision_directed)->default_value(false),
         "dfe only: also adapt the DFE by decision-directed NLMS over the data "
         "(lms always adapts; ls never does).");

    po::variables_map vm;
    // Command line first — boost keeps the FIRST stored value for each option, so
    // anything on the CLI overrides the config file (you change only what you need).
    po::store(po::parse_command_line(argc, argv, desc), vm);
    if (vm.count("config")) {
        std::string cfg = vm["config"].as<std::string>();
        std::ifstream cfg_in(cfg);
        if (!cfg_in) {
            std::cerr << "[MAIN] --config: cannot open '" << cfg << "'\n";
            return EXIT_FAILURE;
        }
        try {
            po::store(po::parse_config_file(cfg_in, desc), vm);   // fills in the rest
            std::cout << "[MAIN] loaded config file: " << cfg << "\n";
        } catch (const std::exception& e) {
            std::cerr << "[MAIN] --config parse error in '" << cfg << "': " << e.what() << "\n";
            return EXIT_FAILURE;
        }
    }
    po::notify(vm);

    // Set before any pipeline thread starts, and never written again, so the threads
    // need no synchronisation to read it. Chatter only -- see phy_log.hpp for which
    // lines this covers and why diagnosis is deliberately not among them.
    phylog::quiet() = quiet_phy;

    if (vm.count("help")) {
        std::cout << desc << "\n";
        return EXIT_SUCCESS;
    }

    // Visualization capture: per-modulation subfolder, ideal constellation +
    // metadata (so the plotter can compute EVM and title the figure).
    if (viz_on) {
        viz::enabled = true;
        viz::dir     = viz_dir + "/" + config.scheme;      // e.g. results/phy_outputs/16-QAM
        std::error_code ec; std::filesystem::create_directories(viz::dir, ec);
        try {
            Modulator vmod(string_to_mod_type(config.scheme));
            viz::save_iq("ideal", vmod.get_constellation());   // ideal points for EVM
        } catch (...) {}
        std::ofstream meta(viz::dir + "/meta.txt");
        if (meta.is_open()) {
            meta << "scheme " << config.scheme << "\n"
                 << "waveform " << config.waveform << "\n"
                 << "fs " << config.rx_rate << "\n"
                 << "fec " << (config.fec ? 1 : 0) << "\n";
        }
        std::cout << "[MAIN] --viz on: capturing to '" << viz::dir
                  << "/' (figure auto-saved on exit)\n";
    }

    // Per-stage IQ taps. The directories are created HERE, before any pipeline
    // thread starts, rather than on first write: creating them in the hot loop is
    // exactly what left the predecessor (save_block_to_txt) printing "cannot open
    // file" once per burst whenever its fixed 'debugging/' folder was absent --
    // which is why all eight of its call sites ended up commented out.
    if (!rx_tap.empty()) {
        phytap::dir        = viz_dir + "/" + config.scheme + "/taps";
        phytap::max_blocks = rx_tap_max;

        std::string want;
        std::stringstream ss(rx_tap);
        std::string one;
        while (std::getline(ss, one, ',')) {
            one.erase(0, one.find_first_not_of(" \t"));
            one.erase(one.find_last_not_of(" \t") + 1);
            if (one.empty()) continue;

            bool known_stage = false;
            for (const auto& k : phytap::known())
                if (k == one) { known_stage = true; break; }
            if (!known_stage) {
                std::cerr << "[ERROR] --rx-tap " << one << ": unknown stage. Known "
                             "stages, in pipeline order:";
                for (const auto& k : phytap::known()) std::cerr << " " << k;
                std::cerr << "\n        (demodulation emits bits, not samples, so "
                             "there is no IQ tap after 'eq'.)\n";
                return EXIT_FAILURE;
            }
            phytap::stages().insert(one);
            std::error_code tec;
            std::filesystem::create_directories(phytap::dir + "/" + one, tec);
            if (tec) {
                std::cerr << "[ERROR] --rx-tap: cannot create " << phytap::dir << "/"
                          << one << " (" << tec.message() << ")\n";
                return EXIT_FAILURE;
            }
            want += (want.empty() ? "" : ", ") + one;
        }

        std::error_code aec;
        const auto abs_dir = std::filesystem::absolute(phytap::dir, aec);
        std::cout << "[MAIN] --rx-tap on: " << want << "  (max "
                  << (rx_tap_max > 0 ? std::to_string(rx_tap_max) : std::string("unlimited"))
                  << " blocks/stage)\n"
                  << "[MAIN] tap files -> "
                  << (aec ? phytap::dir : abs_dir.string()) << "/<stage>/block_<id>.txt\n";
    }

    // Hyphenated aliases override their underscore originals when given (matches
    // the hyphen convention of --rx-gain / --tx-args etc.).
    if (vm.count("sync-threshold"))
        config.sync_threshold = vm["sync-threshold"].as<float>();
    if (vm.count("det-mult"))
        config.IIR_threshold_multiplier = vm["det-mult"].as<float>();
    if (vm.count("det-threshold"))
        config.energy_threshold = vm["det-threshold"].as<float>();
    if (vm.count("det-adaptive"))
        config.IIR_threshold_adaptive = vm["det-adaptive"].as<bool>();

    // ── Apply preamble type ─────────────────────────────────
    config.preamble_type = preamble_type;

    // ── Select the FEC code family ──────────────────────────
    // Must run before any fec_encoded_len()/encode/decode below so both the
    // symbol-sizing math and the runtime codec agree. No-op unless --fec is on,
    // but selecting it unconditionally keeps the encoded-length helper correct.
    fec_set_tuning(config.fec_iters, config.fec_scale, config.ldpc_col_weight);
    fec_set_type(config.fec_type, config.ldpc_k);
    if (config.fec) {
        const char* fam = fec_is_ldpc() ? "LDPC" : (fec_is_turbo() ? "turbo" : "conv (K=7 Viterbi)");
        std::cout << "[MAIN] FEC: " << fam
                  << (config.fec_soft ? " soft-decision" : " hard-decision")
                  << ((fec_is_ldpc() || fec_is_turbo()) ? " (k=" + std::to_string(config.ldpc_k) + ")" : "")
                  << "\n";
    }

    // ── Auto-size detect/sync lengths for the chosen modulation ──
    // The number of DATA symbols in a packet depends on bits/symbol, so both the
    // sync-extraction length (recv_msg_len) and the energy detector's minimum
    // burst length (energy_packet_size) must scale with --scheme. Otherwise the
    // QPSK-tuned defaults (508 data symbols, 3300-sample burst) reject or
    // mis-extract every other modulation. Explicit --recv_msg_len /
    // --energy_packet_size still win (only auto-set when left at their defaults).
    {
        Modulator probe(string_to_mod_type(config.scheme));
        int bps          = probe.get_bits_per_symbol();
        // Derive the preamble length from the ACTUAL generated preamble so it is
        // correct for either an m-sequence (2^m-1) or a Zadoff-Chu sequence.
        int preamble_len = (int)generate_preamble(config.preamble_type,
                                                  config.preamble_length).size();
        const int guard  = 10;                                       // matches modulate()
        int packet_bits  = 16 + static_cast<int>(bytes_length) * 8 + 16;  // header + chunk + CRC-16
        // With FEC, the modulator carries the ENCODED bits (rate 1/2 → ~2x).
        int coded_bits   = config.fec ? fec_encoded_len(packet_bits) : packet_bits;
        int data_syms    = (coded_bits + bps - 1) / bps;            // ceil (QAM symbols)
        int total_syms   = guard + preamble_len + data_syms;

        if (vm["recv_msg_len"].defaulted())
            config.message_length = data_syms;              // data QAM symbols per chunk

        if (config.waveform == "ofdm") {
            // OFDM frame = [SC | chest | data] OFDM symbols on the wire, one
            // sample per wire sample (no RRC). data subcarriers = fft-2 (skip
            // DC + Nyquist). The energy detector gate is ~0.6x the frame length.
            OFDM ofdm_probe(config.ofdm_fft, config.ofdm_cp);
            int dsc  = std::max(1, ofdm_probe.data_per_sym());   // data SC (excl. pilots)
            int nsym = (data_syms + dsc - 1) / dsc;
            int frame_samples = ofdm_probe.frame_len(data_syms);
            if (vm["energy_packet_size"].defaulted())
                config.energy_packet_size = (size_t)std::lround(0.6 * frame_samples);
            std::cout << "[MAIN] OFDM: fft=" << config.ofdm_fft << " cp=" << config.ofdm_cp
                      << " data_sc=" << dsc << " -> " << nsym << " data OFDM syms, frame="
                      << frame_samples << " samples, energy_packet_size="
                      << config.energy_packet_size << "\n";
        }
        else if (vm["energy_packet_size"].defaulted()) {
            // Detector works in RF samples: at rx_rate there are
            // (rx_rate/symbol_rate) samples/symbol, so a packet is
            // that many * total_syms samples. Use ~0.75x of that as the minimum
            // burst-length gate (real bursts include extra guard samples and
            // easily exceed it; short noise glitches don't).
            double det_sps = config.rx_rate / config.symbol_rate;
            config.energy_packet_size =
                static_cast<size_t>(std::lround(0.75 * det_sps * total_syms));
        }

        std::cout << "[MAIN] Auto-size for " << config.scheme << ": " << bps
                  << " bits/sym -> data_syms=" << data_syms << " (recv_msg_len), packet="
                  << total_syms << " sym, det_sps=" << (config.rx_rate/config.symbol_rate)
                  << " -> energy_packet_size=" << config.energy_packet_size
                  << " samples  (override via --recv_msg_len / --energy_packet_size)\n";
    }

    // ── OFDM waveform: no symbol_rate/RRC chain; the OFDM samples ARE the
    //    baseband, sent at tx_rate directly. Only require rx_rate == tx_rate. ──
    if (config.waveform == "ofdm") {
        std::cout << "[MAIN] Waveform: OFDM (fft=" << config.ofdm_fft
                  << ", cp=" << config.ofdm_cp << ").  OFDM samples sent at tx_rate="
                  << config.tx_rate << " Hz directly (no RRC / match filter).\n";
        if (std::abs(config.rx_rate - config.tx_rate) > 1e-3 * config.tx_rate) {
            std::cerr << "  [FAIL] OFDM needs rx_rate == tx_rate (" << config.tx_rate
                      << "). Set --rx-rate " << config.tx_rate << ".\n";
            if (!skip_rate_check) return EXIT_FAILURE;
        } else {
            std::cout << "  [OK] rx_rate == tx_rate; OFDM does its own sync/CFO/eq.\n\n";
        }
    } else {

    // ── Report the RX oversampling used for ACQ symbol timing ──
    // The RX front-end runs entirely at an INTEGER samples/symbol `os`
    // (= rx_rate/symbol_rate). The matched filter is single-rate at `os`, and
    // ACQ correlates at samples_per_symbol = os to pick the sampling instant
    // (no Gardner loop). --sps_sync is retained for compatibility but unused by
    // the RX pipeline (timing is done inside ACQ).
    {
        double os_f = config.rx_rate / config.symbol_rate;
        int    os_i = std::max(1, (int)std::lround(os_f));
        std::cout << "[MAIN] RX oversampling os = " << os_i
                  << " samples/symbol (= rx_rate/symbol_rate = " << os_f
                  << "); ACQ does joint frame+symbol timing at this rate.";
        if (std::abs(os_f - os_i) > 0.01)
            std::cout << "  [WARNING: non-integer — set rx_rate = k*symbol_rate]";
        std::cout << "\n";
    }

    // ── Rate-chain consistency check ─────────────────────────
    // Pipeline (this order): receive -> energy -> AGC -> matched filter (single
    //   rate at os) -> time sync (ACQ, joint frame+symbol timing) -> CFO ->
    //   phase -> strip preamble -> demod.
    // Requirements:
    //   1. tx_rate == symbol_rate * U/D          (pulse-shaper output rate)
    //   2. rx_rate == tx_rate                    (RX samples exactly what TX sent)
    //   3. os = rx_rate/symbol_rate is an integer >= 1  (clean integer sps)
    {
        const double rel = 1e-3;
        const double tx_rate_expected = config.symbol_rate
                                        * (double)config.U / (double)config.D;
        const double os = config.rx_rate / config.symbol_rate;       // integer samples/symbol

        std::cout << "[CONSISTENCY] rate chain (samples/symbol through the RX):\n"
                  << "  symbol_rate       = " << config.symbol_rate << " Hz\n"
                  << "  TX RRC U/D         = " << config.U << "/" << config.D
                  << "  => tx_rate should be symbol_rate*U/D = " << tx_rate_expected << " Hz\n"
                  << "  tx_rate (set)      = " << config.tx_rate << " Hz\n"
                  << "  rx_rate (set)      = " << config.rx_rate << " Hz\n"
                  << "  RX oversampling os = rx_rate/symbol_rate = " << os
                  << "   (matched filter single-rate; ACQ times at this sps)\n";

        bool fatal = false;
        if (std::abs(config.tx_rate - tx_rate_expected) > rel * tx_rate_expected) {
            std::cerr << "  [FAIL] tx_rate (" << config.tx_rate << ") != symbol_rate*U/D ("
                      << tx_rate_expected << "). The pulse shaper outputs at symbol_rate*U/D; "
                      << "set --tx-rate " << tx_rate_expected
                      << " (or change --symbol_rate / --U / --D).\n";
            fatal = true;
        }
        if (std::abs(config.rx_rate - config.tx_rate) > rel * config.tx_rate) {
            std::cerr << "  [FAIL] rx_rate (" << config.rx_rate << ") != tx_rate ("
                      << config.tx_rate << "). The RX must sample exactly what the TX sent; "
                      << "set --rx-rate " << config.tx_rate << ".";
            if (config.rx_rate < config.tx_rate)
                std::cerr << "  (rx_rate < tx_rate also aliases the signal.)";
            std::cerr << "\n";
            fatal = true;
        }
        if (std::abs(os - std::lround(os)) > 0.01) {
            std::cerr << "  [FAIL] os = rx_rate/symbol_rate = " << os
                      << " is not an integer. The RX front-end needs an integer number of "
                      << "samples/symbol; set symbol_rate so rx_rate/symbol_rate is a whole "
                      << "number (e.g. rx_rate = 2*symbol_rate).\n";
            fatal = true;
        }

        if (!fatal) {
            std::cout << "  [OK] integer sps front-end: matched filter + ACQ time cleanly.\n\n";
        } else if (skip_rate_check) {
            std::cerr << "  [CONSISTENCY] rate mismatch above, but --skip-rate-check is set: "
                         "continuing anyway (expect garbled output).\n\n";
        } else {
            std::cerr << "[CONSISTENCY] Fatal rate mismatch (see above). Fix the rates, or pass "
                         "--skip-rate-check to run regardless.\n";
            return EXIT_FAILURE;
        }
    }
    }   // end single-carrier (non-OFDM) rate-check branch

    // ── Role / mode routing ─────────────────────────────────
    // role = "tx": transmit only on the TX B210 (--tx-args serial=...).
    // role = "rx": receive only on the RX B210 (--rx-args serial=...).
    // role = "both": original single-box behaviour, where --mode source/sink
    //                selects the loopback device/frequency swap.
    if (config.role == "tx") {
        // transmit-only: use --tx-* exactly as given, RX pipeline not launched.
        mode = "source";
        std::cout << "[MAIN] Role tx  -> TX device '" << config.tx_args
                  << "' subdev " << config.tx_subdev << " ant " << config.tx_ant << "\n";
    } else if (config.role == "rx") {
        // receive-only: use --rx-* exactly as given, TX pipeline not launched.
        mode = "sink";
        std::cout << "[MAIN] Role rx  -> RX device '" << config.rx_args
                  << "' subdev " << config.rx_subdev << " ant " << config.rx_ant << "\n";
    } else if (config.role == "sense") {
        // channel sensing: RX only, integrate energy over a window (no decode pipeline).
        mode = "sink";
        std::cout << "[MAIN] Role sense  -> RX device '" << config.rx_args
                  << "' — measuring channel occupancy\n";
    } else if (config.role == "source_arq" || config.role == "sink_arq") {
        // ── Two-box stop-and-wait ARQ ──
        // DATA always travels over RF (source TX -> sink RX). The ACK uses the
        // transport chosen by --ack-transport:
        //   tcp (default): ACK over a socket; each box needs only its DATA RF
        //                  path (one cable). Source connects to --ack-host:--ack-port;
        //                  sink listens there.
        //   rf           : ACK back over the air, on the box's OWN transmit path --
        //                  RfAckLink calls phy_.transmit() and poll_ack() pops
        //                  phy_.rx_bits_fifo, i.e. the same PHYSICAL_LAYER the data
        //                  uses. "RF A" and "RF B" name the two DIRECTIONS of one
        //                  full-duplex radio, not two daughterboards: the only
        //                  requirement is that the box can transmit and receive at
        //                  once, which one X310 daughterboard does across its TX/RX
        //                  and RX2 connectors, and a B210 does across A:A and A:B.
        //                  Hence --tx-args == --rx-args (the same radio).
        if (config.ack_transport == "rf") {
            if (config.tx_args.empty() || config.tx_args != config.rx_args) {
                std::cerr << "[ERROR] " << config.role << " with --ack-transport rf needs "
                             "--tx-args and --rx-args set to the SAME radio (this box): "
                             "the ACK goes back out through this node's own transmit "
                             "path, so one radio has to do both directions at once. "
                             "Give the two directions different CONNECTORS (--tx-ant "
                             "TX/RX with --rx-ant RX2), and different carriers.\n";
                return EXIT_FAILURE;
            }
        } else if (config.ack_transport != "tcp") {
            std::cerr << "[ERROR] --ack-transport must be 'tcp' or 'rf'\n";
            return EXIT_FAILURE;
        } else if (config.role == "source_arq" &&
                   (config.ack_host.empty() || config.ack_host == "0.0.0.0" ||
                    config.ack_host == "::" || config.ack_host == "*")) {
            // A wildcard is what a LISTENER binds; it is not a destination. Dialling it
            // just blocks, which used to surface as an endless "waiting for sink ACK
            // server" — a wrong address that looked like a slow start.
            std::cerr << "[ERROR] --ack-host '" << config.ack_host << "' is a listen "
                         "address, not a destination. source_arq CONNECTS to the sink, so "
                         "pass the SINK's IP here (127.0.0.1 if it runs on this machine). "
                         "The sink itself takes no address — it binds every interface.\n";
            return EXIT_FAILURE;
        }
        if (config.role == "sink_arq" && vm.count("ack-host")) {
            std::cerr << "[NOTE] --ack-host is ignored for sink_arq: the sink LISTENS on "
                         "every interface. Set it on the source instead, to this host's "
                         "address.\n";
        }
        std::cout << "[MAIN] Role " << config.role << "  ACK transport: "
                  << config.ack_transport;
        if (config.ack_transport == "tcp")
            std::cout << "  (" << config.ack_host << ":" << config.ack_port << ")";
        std::cout << "\n";
    } else if (config.role == "both") {
        // ── Legacy single-box routing (unchanged) ───────────
        // source: TX and RX on the same physical device (different ports)
        // sink  : swap TX/RX device serials and frequencies
        std::string tx_serial  = config.tx_args;
        std::string rx_serial  = config.rx_args;
        double      tx_freq_   = config.tx_freq;
        double      rx_freq_   = config.rx_freq;

        if (mode == "source") {
            if (config.rx_args.empty())
                config.rx_args = tx_serial;
        } else if (mode == "sink") {
            config.tx_args = rx_serial;
            config.rx_args = tx_serial;
            config.tx_freq = rx_freq_;
            config.rx_freq = tx_freq_;
        } else {
            std::cerr << "[ERROR] Unknown mode: " << mode
                      << "  (use source or sink)\n";
            return EXIT_FAILURE;
        }
    } else {
        std::cerr << "[ERROR] Unknown role: " << config.role
                  << "  (use tx | rx | both | source_arq | sink_arq)\n";
        return EXIT_FAILURE;
    }

    // ── Register SIGINT handler ─────────────────────────────
    std::signal(SIGINT, global_sig_int_handler);

    // ── Build message ───────────────────────────────────────
    static const std::string STAR_WARS =
        "It is a period of civil war.\n"
        "Rebel spaceships, striking\n"
        "from a hidden base, have won\n"
        "their first victory against\n"
        "the evil Galactic Empire.\n"
        "\n"
        "During the battle, Rebel\n"
        "spies managed to steal secret\n"
        "plans to the Empire's\n"
        "ultimate weapon, the DEATH\n"
        "STAR, an armored space\n"
        "station with enough power to\n"
        "destroy an entire planet.\n"
        "\n"
        "Pursued by the Empire's\n"
        "sinister agents, Princess\n"
        "Leia races home aboard her\n"
        "starship, custodian of the\n"
        "stolen plans that can save\n"
        "her people and restore\n"
        "freedom to the galaxy....";

    // A test tone (sine/cosine) is a raw waveform, not framed data — no preamble,
    // chunks or CRC — so it cannot be ACKed. Only role tx (transmit) and role rx
    // (monitor) make sense; ARQ roles are rejected.
    const bool is_tone = (message_type == "sine" || message_type == "cosine");
    const bool is_chirp = (message_type == "chirp");             // LoRa/CSS raw chirp
    if ((is_tone || is_chirp) && config.role != "tx" && config.role != "rx") {
        std::cerr << "[ERROR] --message-type " << message_type << " (raw waveform) needs "
                  << "--role tx (transmit) or --role rx (monitor); it is not framed "
                  << "data, so ARQ (source_arq/sink_arq) does not apply.\n";
        return EXIT_FAILURE;
    }

    // Channel sensing (--role sense), like a tone/chirp, carries no framed payload.
    const bool sense_mode = (config.role == "sense");
    const bool no_payload = is_tone || is_chirp || sense_mode;

    // Framed payload: given bytes (text) or random bits. Both are split into
    // fixed-size chunks below, so message length / --num_bits drive the chunk count.
    std::string original_message;
    if (!payload_file.empty() && !no_payload) {
        // Raw binary payload from a file (e.g. a serialized gradient). Highest
        // priority — overrides --message / --message-type. Read as bytes.
        std::ifstream f(payload_file, std::ios::binary);
        if (!f) {
            std::cerr << "[ERROR] cannot open --payload-file '" << payload_file << "'\n";
            return EXIT_FAILURE;
        }
        original_message.assign(std::istreambuf_iterator<char>(f),
                                std::istreambuf_iterator<char>());
        std::cout << "[MAIN] Payload file: " << payload_file << " -> "
                  << original_message.size() << " bytes\n";
    } else if (message_type == "bytes" && !no_payload) {
        original_message = message_str.empty() ? STAR_WARS : message_str;
    } else if (message_type == "random" && !no_payload) {
        int nbytes = std::max(1, num_bits / 8);          // --num_bits random bits
        std::mt19937 rng(0xC0FFEEu);                     // fixed seed → reproducible
        original_message.resize(nbytes);
        for (auto& ch : original_message) ch = static_cast<char>(rng() & 0xFF);
        std::cout << "[MAIN] Random payload: " << nbytes << " bytes ("
                  << num_bits << " bits)\n";
    } else if (!no_payload) {
        std::cerr << "[ERROR] unknown --message-type '" << message_type
                  << "' (use: bytes | random | sine | cosine | chirp)\n";
        return EXIT_FAILURE;
    }

    // Split into fixed-size chunks (tones carry no framed message → chunks empty).
    // Pad the final short chunk up to bytes_length so EVERY packet is the same size
    // (the RX detect/sync path is sized for a full chunk).
    auto chunks = split_message_into_chunks(original_message, bytes_length);
    for (auto& c : chunks)
        if (c.size() < bytes_length) c.resize(bytes_length, ' ');
    if (chunks.size() > 255) {
        std::cerr << "[ERROR] payload needs " << chunks.size() << " chunks but the "
                  << "packet header (uint8 total) allows at most 255. Increase "
                  << "--bytes-length (currently " << bytes_length << ").\n";
        return EXIT_FAILURE;
    }
    if (!no_payload)
        std::cout << "[MAIN] Message: " << original_message.size() << " bytes -> "
                  << chunks.size() << " chunk(s) of " << bytes_length << " bytes\n";

    // ── Start physical layer ────────────────────────────────
    std::cout << "[MAIN] Mode: " << mode << "\n";
    std::cout << "[MAIN] Scheme: " << config.scheme << "\n";
    std::cout << "[MAIN] ACQ sync_threshold: " << config.sync_threshold
              << "  (raise for over-the-air; watch '[ACQ]   Peak correlation')\n";
    if (config.IIR_threshold_adaptive)
        std::cout << "[MAIN] Energy detector: AUTO threshold = noise_floor x "
                  << config.IIR_threshold_multiplier << " (--det-mult)"
                  << "  (raise over-the-air to reject ambient RF)\n";
    else
        std::cout << "[MAIN] Energy detector: FIXED threshold = "
                  << config.energy_threshold << " (--det-threshold)\n";
    std::cout << "[MAIN] TX " << config.tx_freq/1e9 << " GHz  gain="
              << config.tx_gain << " dB\n";
    std::cout << "[MAIN] RX " << config.rx_freq/1e9 << " GHz  gain="
              << config.rx_gain << " dB\n";

    // role rx + a sine/cosine "message" = raw tone monitor: configure the radio
    // but skip the decode pipeline (the monitor streams samples itself).
    const bool tone_monitor = (config.role == "rx" && is_tone);
    PHYSICAL_LAYER transceiver(config);
    transceiver.start(tone_monitor || sense_mode);

    // ── Channel sensing: measure occupancy over N windows, then exit ──
    if (sense_mode) {
        std::cout << "[MAIN] Sensing " << sense_count << " window(s) of "
                  << sense_window_ms << " ms, busy if avg power > "
                  << sense_threshold_db << " dB\n";
        transceiver.run_channel_sense(sense_window_ms / 1000.0,
                                      sense_threshold_db, sense_count);
        transceiver.stop();
        return EXIT_SUCCESS;
    }

    // ── LoRa/CSS waveform: self-contained TX (modulate + transmit_samples) and RX
    //    (capture_raw + lora::demodulate), reusing the packet framing + CRC + FEC.
    //    One-way (no ARQ yet). The CSS DSP is proven by tools/lora_loopback_test.cpp;
    //    this is the radio plumbing (validate on hardware). ──
    if (config.waveform == "lora" && (config.role == "tx" || config.role == "rx")) {
        const int SF = config.lora_sf;
        const int N  = 1 << SF;
        const int pre_bits = 16 + (int)bytes_length * 8 + 16;          // header+payload+CRC
        const int mod_bits = config.fec ? fec_encoded_len(pre_bits) : pre_bits;
        if (config.role == "tx") {
            const bool continuous = (tx_mode == "continuous");
            std::cout << "[MAIN] LoRa/CSS TX: SF=" << SF << " (" << N << " chips/sym), "
                      << chunks.size() << " chunk(s), fec=" << (config.fec ? "on" : "off")
                      << "\n";
            for (int r = 0; (continuous || r < tx_reps) && !global_stop_signal.load(); ++r)
                for (size_t idx = 0; idx < chunks.size() && !global_stop_signal.load(); ++idx) {
                    auto bits = build_packet_bits(chunks[idx], (uint8_t)idx,
                                                  (uint8_t)chunks.size());
                    if (config.fec) bits = fec_encode_block(bits);
                    auto samps = lora::modulate(bits, SF, 8, config.lora_sync_word);
                    transceiver.transmit_samples(samps);
                    std::cout << "[LoRa TX] chunk " << idx + 1 << "/" << chunks.size()
                              << " -> " << samps.size() << " samples\n";
                    std::this_thread::sleep_for(std::chrono::milliseconds(interval_ms));
                }
            while (transceiver.tx_pending() > 0 && !global_stop_signal.load())
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
            transceiver.stop();
            return EXIT_SUCCESS;
        } else {                                                       // role rx
            std::cout << "[MAIN] LoRa/CSS RX: SF=" << SF << " listening (Ctrl-C to stop)\n";
            int nsym = (mod_bits + SF - 1) / SF;
            size_t framelen = (size_t)(8 + 2 + 2 + nsym) * N;          // preamble+sync+SFD+data
            while (!global_stop_signal.load()) {
                auto samps = transceiver.capture_raw(framelen * 2);    // 2x for a full frame in-window
                auto bits = lora::demodulate(samps, SF, mod_bits, 8, config.lora_sync_word);
                if (bits.empty()) continue;
                if (config.fec) bits = fec_decode_block(bits, pre_bits);
                auto [idx, tot, payload, crc_ok] = decode_packet_bits(bits);
                std::cout << "[LoRa RX] chunk " << (int)idx << "/" << (int)tot
                          << "  CRC=" << (crc_ok ? "OK" : "FAIL");
                if (crc_ok) std::cout << "  payload=\"" << payload << "\"";
                std::cout << "\n";
            }
            transceiver.stop();
            return EXIT_SUCCESS;
        }
    }

    // ── Run according to role ───────────────────────────────
    if (config.role == "source_arq" && on_demand) {
        // WARM TRANSMITTER: the radio (started above) stays warm; send exactly ONE
        // packet each time a line arrives on stdin, then print "RESULT acked=0|1".
        // A fresh ACK connection per fire (cheap ~ms) lets a --serve-forever AP
        // re-accept; the radio never re-inits (the expensive part). This is the
        // fire-on-demand-but-stay-warm transmitter for random access / the MARL bridge.
        std::cout << "[SOURCE-ARQ] on-demand warm transmitter: one packet per stdin line "
                     "('go'), EOF to stop. Radio stays warm.\n";
        std::cout.flush();
        std::string line;
        while (std::getline(std::cin, line) && !global_stop_signal.load()) {
            int fd = -1;
            for (int i = 0; i < 60 && fd < 0 && !global_stop_signal.load(); ++i) {
                try { fd = net::connect_to(config.ack_host, config.ack_port); }
                catch (const std::exception&) {
                    std::this_thread::sleep_for(std::chrono::milliseconds(100));
                }
            }
            if (fd < 0) { std::cout << "RESULT acked=0\n"; std::cout.flush(); continue; }
            TcpAckLink ack(fd);                          // closes on scope exit -> AP re-accepts
            SOURCE source(transceiver, ack, timeout_ms, num_bits, max_attempts, config.fec);
            source.start(chunks);                        // chunks = the single packet
            while (!source.done() && !global_stop_signal.load())
                std::this_thread::sleep_for(std::chrono::milliseconds(20));
            source.stop();
            std::cout << "RESULT acked=" << (source.unacked() == 0 ? 1 : 0) << "\n";
            std::cout.flush();
        }
        transceiver.stop();
        return EXIT_SUCCESS;

    } else if (config.role == "source_arq") {
        // Stop-and-wait ARQ transmitter: send each chunk, wait for its ACK,
        // retransmit on timeout, advance when ACKed. Exits when every chunk is
        // ACKed (or gives up per SOURCE max-attempts).
        std::unique_ptr<AckLink> ack;
        if (config.ack_transport == "tcp") {
            // Source is the TCP client — connect to the sink (retry until it's up).
            int fd = -1;
            for (int i = 0; i < 60 && fd < 0 && !global_stop_signal.load(); ++i) {
                try { fd = net::connect_to(config.ack_host, config.ack_port); }
                catch (const std::exception&) {
                    if (i == 0) std::cout << "[SOURCE-ARQ] waiting for sink ACK server at "
                                          << config.ack_host << ":" << config.ack_port << " ...\n";
                    std::this_thread::sleep_for(std::chrono::milliseconds(300));
                }
            }
            if (fd < 0) { std::cerr << "[SOURCE-ARQ] could not connect ACK socket\n"; transceiver.stop(); return EXIT_FAILURE; }
            std::cout << "[SOURCE-ARQ] ACK socket connected to " << config.ack_host
                      << ":" << config.ack_port << "\n";
            ack.reset(new TcpAckLink(fd));
        } else {
            ack.reset(new RfAckLink(transceiver, bytes_length, config.fec));
        }
        std::cout << "[SOURCE-ARQ] " << chunks.size() << " chunks, timeout "
                  << timeout_ms << " ms, ACK via " << ack->name()
                  << (config.fec ? ", FEC on" : "") << ". Ctrl-C to abort.\n";
        SOURCE source(transceiver, *ack, timeout_ms, num_bits, max_attempts, config.fec);
        source.start(chunks);
        while (!source.done() && !global_stop_signal.load())
            std::this_thread::sleep_for(std::chrono::milliseconds(200));
        source.stop();
        std::cout << "[SOURCE-ARQ] Finished.\n";

    } else if (config.role == "sink_arq") {
        // Stop-and-wait ARQ receiver: CRC-verify each data chunk, send an ACK,
        // reassemble. Exits once all chunks are received — UNLESS --serve-forever,
        // in which case it acts as a persistent access point: the radio (started
        // above) stays warm and settled while we re-accept a new source per
        // session. Only the lightweight TCP accept + SINK bookkeeping recycle; the
        // RX pipeline never re-inits, so a fire-on-demand agent always meets a
        // warm receiver (a cold sink misses the lone burst — see marl_phy.py).
        if (serve_forever)
            std::cout << "[SINK-ARQ] persistent access point (--serve-forever): "
                         "radio stays warm, re-accepting per source. Ctrl-C to stop.\n";
        do {
            std::unique_ptr<AckLink> ack;
            if (config.ack_transport == "tcp") {
                // Sink is the TCP server — accept the source's ACK connection.
                std::cout << "[SINK-ARQ] waiting for source to connect ACK socket on port "
                          << config.ack_port << " ...\n";
                int fd = -1;
                try { fd = net::accept_one(config.ack_port); }
                catch (const std::exception& e) {
                    std::cerr << "[SINK-ARQ] ACK accept failed: " << e.what() << "\n";
                    if (serve_forever && !global_stop_signal.load()) continue;  // retry
                    transceiver.stop(); return EXIT_FAILURE;
                }
                std::cout << "[SINK-ARQ] ACK socket connected\n";
                ack.reset(new TcpAckLink(fd));
            } else {
                ack.reset(new RfAckLink(transceiver, bytes_length, config.fec));
            }
            std::cout << "[SINK-ARQ] Waiting for chunks; ACKing verified ones via "
                      << ack->name() << (config.fec ? ", FEC on" : "") << ".\n";
            SINK sink(transceiver, *ack, timer_interval, config.fec, bytes_length, config.fec_soft);
            if (!ber_expected_file.empty()) {
                std::ifstream bf(ber_expected_file, std::ios::binary);
                if (bf) sink.set_ber_expected(std::vector<uint8_t>(
                    std::istreambuf_iterator<char>(bf), std::istreambuf_iterator<char>()));
                else std::cerr << "[SINK] cannot open --ber-expected '"
                               << ber_expected_file << "'\n";
            }
            sink.start();
            // Per-session timeout (serve-forever only): if a source's burst never
            // decodes (link loss / collision) the source gives up and disconnects,
            // and the SINK would never reach 'done'. Cap the wait so we loop back
            // and re-accept the NEXT fire instead of deadlocking on a source that left.
            auto sess0 = std::chrono::steady_clock::now();
            while (!sink.done() && !global_stop_signal.load()) {
                std::this_thread::sleep_for(std::chrono::milliseconds(200));
                if (serve_forever && std::chrono::duration<double>(
                        std::chrono::steady_clock::now() - sess0).count() > 5.0)
                    break;                       // source finished/left; re-accept
            }
            // Grace period so a lost final ACK is re-sent when the source retransmits
            // its last chunk (the sink re-ACKs duplicates).
            //
            // DERIVED FROM THE ACK TIMEOUT, not a constant. It was 2000 ms while the
            // source waits timeout_ms (3000 by default) before retransmitting, so the
            // sink always left before the retransmission it was waiting for could
            // arrive -- the recovery path could not fire even once. The symptom is a
            // sink that reports success and stops while the source retransmits into
            // nothing, which reads as "the ACK never works" rather than "the ACK was
            // missed once and the second chance expired early".
            //
            // Two timeouts plus a margin: one to cover the retransmission itself and
            // one so a second miss is still recoverable. Floored at the old 2000 ms so
            // a very short --timeout cannot make the window useless.
            if (sink.done()) {
                const int grace_ms = std::max(2000, 2 * timeout_ms + 500);
                std::cout << "[SINK] holding " << grace_ms << " ms to re-ACK a "
                          << "retransmission (source ACK timeout is " << timeout_ms
                          << " ms)\n";
                std::this_thread::sleep_for(std::chrono::milliseconds(grace_ms));
            }
            sink.stop();
            sink.print_received_message(true);   // the one report, at the end
            if (!out_file.empty()) sink.save_message(out_file);
        } while (serve_forever && !global_stop_signal.load());

    } else if (config.role == "tx" && on_demand) {
        // WARM ONE-WAY TRANSMITTER: the radio (started above) stays warm; transmit
        // the framed packet ONCE per stdin line, then print "SENT". Unlike the finite
        // role tx (which re-opens the radio each run), the LO stays settled between
        // fires -> reliable single-shot decode. Pairs with the MARL AP (ap_multi),
        // which ACKs by decoding the id-tagged burst; no ARQ/ACK here (one-way).
        std::cout << "[TX] on-demand warm transmitter: one burst per stdin line ('go'), "
                     "EOF to stop. Radio stays warm.\n";
        std::cout.flush();
        uint8_t total = static_cast<uint8_t>(chunks.size());
        std::string line;
        while (std::getline(std::cin, line) && !global_stop_signal.load()) {
            for (uint8_t idx = 0; idx < total && !global_stop_signal.load(); ++idx) {
                auto bits = build_packet_bits(chunks[idx], idx, total);
                if (config.fec) bits = fec_encode_block(bits);       // rate-1/2 K=7
                transceiver.transmit(bits);
            }
            // Settle briefly so the pipeline picks up the burst, then wait for it to
            // drain onto the air before reporting — so the caller fires the next
            // packet only after this one is transmitted (bounded so it can't wedge).
            std::this_thread::sleep_for(std::chrono::milliseconds(50));
            for (int w = 0; w < 200 && transceiver.tx_pending() > 0
                                    && !global_stop_signal.load(); ++w)
                std::this_thread::sleep_for(std::chrono::milliseconds(5));
            std::cout << "SENT\n";
            std::cout.flush();
        }
        transceiver.stop();
        return EXIT_SUCCESS;

    } else if (config.role == "tx") {
        // ONE-WAY TRANSMIT (no ARQ).  --tx-mode burst = a finite number of
        // transmissions (--tx-reps) with --interval gaps; --tx-mode continuous =
        // transmit until Ctrl-C (a repeating data loop, or an unbroken carrier for
        // the sine/cosine test tone).
        const bool continuous = (tx_mode == "continuous");
        if (is_tone || is_chirp) {
            // ── Raw waveform generator: push samples straight to the USRP,
            //    bypassing modulation & pulse-shaping (test tone or LoRa/CSS chirp). ──
            const bool   cosine = (message_type == "cosine");
            const int    N      = 8000;                                // ~5 ms/block @ 1.6 MHz
            // tone state
            const double dphi   = 2.0 * M_PI * tone_freq / config.tx_rate;
            double phase = 0.0;
            // chirp state: linear frequency sweep over 2^SF/BW seconds, cyclic (LoRa base up-chirp)
            const double BW  = (chirp_bw > 0.0) ? chirp_bw : config.tx_rate;
            const long   Nc  = std::max(1L, std::lround(std::pow(2.0, chirp_sf)
                                                        * config.tx_rate / BW));
            const double csign = chirp_down ? -1.0 : 1.0;
            double cphase = 0.0; long ci = 0;
            if (is_chirp)
                std::cout << "[TX] LoRa/CSS chirp: BW=" << BW/1e3 << " kHz  SF=" << chirp_sf
                          << "  (" << Nc << " samp/symbol)  amp=" << tone_amp
                          << (chirp_down ? "  down" : "  up") << "  (" << tx_mode
                          << ").  Ctrl-C to stop.\n";
            else
                std::cout << "[TX] Test tone: " << message_type << " @ " << tone_freq/1e3
                          << " kHz  amp=" << tone_amp << "  (" << tx_mode
                          << ").  Ctrl-C to stop.\n";
            auto gen = [&](std::vector<std::complex<float>>& blk) {
                blk.resize(N);
                for (int n = 0; n < N; ++n) {
                    if (is_chirp) {                                   // cyclic linear chirp
                        double f = csign * (-BW / 2.0 + BW * (double)ci / (double)Nc);
                        blk[n] = std::complex<float>(
                            static_cast<float>(tone_amp * std::cos(cphase)),
                            static_cast<float>(tone_amp * std::sin(cphase)));
                        cphase += 2.0 * M_PI * f / config.tx_rate;
                        if (cphase >  M_PI) cphase -= 2.0 * M_PI;
                        else if (cphase < -M_PI) cphase += 2.0 * M_PI;
                        if (++ci >= Nc) ci = 0;
                    } else {                                         // fixed test tone
                        float s = tone_amp * static_cast<float>(cosine ? std::cos(phase)
                                                                       : std::sin(phase));
                        blk[n] = std::complex<float>(s, 0.0f);
                        phase += dphi; if (phase > 2.0 * M_PI) phase -= 2.0 * M_PI;
                    }
                }
            };
            std::vector<std::complex<float>> blk;
            if (continuous) {                                          // unbroken carrier
                while (!global_stop_signal.load()) {
                    if (transceiver.tx_pending() < 8) {                // keep the FIFO fed
                        gen(blk); transceiver.transmit_samples(blk);
                    } else std::this_thread::sleep_for(std::chrono::milliseconds(2));
                }
            } else {                                                   // tone bursts
                for (int r = 0; r < tx_reps && !global_stop_signal.load(); ++r) {
                    gen(blk); transceiver.transmit_samples(blk);
                    std::cout << "[TX] tone burst " << r + 1 << "/" << tx_reps << "\n";
                    std::this_thread::sleep_for(std::chrono::milliseconds(interval_ms));
                }
            }
        } else {
            // ── Framed data (bytes / random): burst = tx_reps cycles then stop,
            //    continuous = loop the message until Ctrl-C. ──
            uint8_t total = static_cast<uint8_t>(chunks.size());
            std::cout << "[TX] One-way transmit: " << (int)total << " chunk(s), scheme "
                      << config.scheme << "  ("
                      << (continuous ? std::string("continuous")
                                     : std::to_string(tx_reps) + " reps")
                      << ").  Ctrl-C to stop.\n";
            for (int r = 0; (continuous || r < tx_reps) && !global_stop_signal.load(); ++r) {
                for (uint8_t idx = 0; idx < total && !global_stop_signal.load(); ++idx) {
                    auto bits = build_packet_bits(chunks[idx], idx, total);
                    if (config.fec) bits = fec_encode_block(bits);   // rate-1/2 K=7
                    transceiver.transmit(bits);
                    std::cout << "[TX] queued chunk " << (int)idx + 1 << "/" << (int)total
                              << (continuous ? "  (continuous)"
                                             : "  (rep " + std::to_string(r + 1) + "/"
                                               + std::to_string(tx_reps) + ")") << "\n";
                    std::this_thread::sleep_for(std::chrono::milliseconds(interval_ms));
                }
            }
        }
        // let the final burst drain out of the TX pipeline before shutting down
        std::this_thread::sleep_for(std::chrono::milliseconds(1000));
        std::cout << "[TX] Done.\n";

    } else if (config.role == "rx" && is_tone) {
        // TONE MONITOR. Stream raw samples and report the dominant tone's
        // frequency + power directly (no decode pipeline). Works with either
        // continuous or burst transmit — it doesn't rely on burst detection.
        std::cout << "[RX] Tone monitor for --message-type " << message_type << ".\n";
        transceiver.run_tone_monitor(global_stop_signal);

    } else if (config.role == "rx") {
        // ONE-WAY RECEIVE (no ARQ). Pull decoded packets from the RX pipeline,
        // place each chunk by its header index, and print the running message.
        // Auto-terminate: the TX process exits once it has sent all repetitions,
        // after which no more bursts arrive. When no packet has been received for
        // rx_idle_timeout seconds (only armed AFTER the first burst, so the RX can
        // be started first and wait for the TX), stop, assemble, and print. Ctrl-C
        // still works. --rx-idle-timeout 0 restores the old run-until-Ctrl-C.
        // CRC-VERIFIED COLLECTION. Each packet carries a CRC-16, so a chunk is
        // accepted only when its CRC checks out — i.e. it arrived with NO bit
        // errors. The TX repeats every chunk (--tx-reps), so a corrupted copy is
        // simply dropped and a later clean copy is taken instead. This guarantees
        // an error-free reassembled message over the current one-way link, with
        // no reverse ACK channel. The RX stops as soon as every chunk has a
        // CRC-verified copy (or on the idle timeout / Ctrl-C).
        std::cout << "[RX] One-way receive (CRC-verified), scheme " << config.scheme
                  << ". "
                  << (stop_on_complete ? "Auto-stops when all chunks verified, or "
                                       : "Keeps receiving (--stop-on-complete false) until ")
                  << rx_idle_timeout
                  << " s after the last burst (Ctrl-C also stops).\n";
        std::vector<std::string> parts;
        std::vector<bool>        got;
        int total = 0;
        long rx_bursts = 0, crc_pass = 0, crc_fail = 0;
        // --ber-expected in one-way rx: the known transmitted message. We do not
        // know which chunk a failed burst was meant to be, so on every rejection
        // we score the demodulated bits against the coded bits of EVERY chunk and
        // report the closest. That single number is the whole diagnosis:
        //   ~50% off every chunk -> the bits are not framed where sync thinks
        //                           they are (sync/length problem, not the link)
        //   a few % off one chunk -> genuine bit errors, i.e. link margin
        //   ~0% off one chunk     -> the payload is right and only the CRC or
        //                           the header disagrees (framing/length)
        std::vector<std::string> ber_chunks;
        if (!ber_expected_file.empty()) {
            std::ifstream bf(ber_expected_file, std::ios::binary);
            if (bf) {
                std::string exp((std::istreambuf_iterator<char>(bf)),
                                 std::istreambuf_iterator<char>());
                ber_chunks = split_message_into_chunks(exp, bytes_length);
                for (auto& c : ber_chunks)
                    if (c.size() < bytes_length) c.resize(bytes_length, ' ');
                std::cout << "[RX] BER reference loaded: " << ber_chunks.size()
                          << " chunk(s) of " << bytes_length << " bytes\n";
            } else {
                std::cerr << "[RX] cannot open --ber-expected '"
                          << ber_expected_file << "'\n";
            }
        }
        bool got_any = false, announced_complete = false;
        auto last_rx = std::chrono::steady_clock::now();
        while (!global_stop_signal.load()) {
            std::pair<size_t, std::vector<uint8_t>> rx;
            if (transceiver.rx_bits_fifo.pop(rx)) {
                // Any burst (valid or not) counts as TX activity: keep the link
                // alive while the transmitter is still sending.
                got_any = true;
                rx_bursts++;
                last_rx = std::chrono::steady_clock::now();
                // FEC: Viterbi-decode the (encoded) demod bits back to packet
                // bits before the CRC check. Truncate any symbol padding first.
                std::vector<uint8_t> raw = rx.second;
                if (config.fec) {
                    int info_len = 16 + (int)bytes_length * 8 + 16;
                    int coded    = fec_encoded_len(info_len);
                    if ((int)raw.size() >= coded) raw.resize(coded);
                    raw = fec_decode_block(raw, info_len);
                } else {   // no FEC: drop symbol padding (>= 1 byte from 512-QAM up)
                    int info_len = 16 + (int)bytes_length * 8 + 16;
                    if ((int)raw.size() > info_len) raw.resize(info_len);
                }
                auto [idx, tot, payload, crc_ok] = decode_packet_bits(raw);
                // Accept ONLY error-free frames: CRC must pass, and the header
                // must be self-consistent (belt-and-suspenders against the ~1/65536
                // CRC false-accept). A failed CRC means bit errors → drop it and
                // wait for a clean retransmission.
                if (!crc_ok || tot == 0 || tot > 64 || idx >= tot) {
                    crc_fail++;
                    // Print every rejection: a silent drop makes a broken link
                    // indistinguishable from a quiet one. The header fields say
                    // WHICH failure this is — a plausible idx/tot with CRC=FAIL
                    // means a few flipped bits, while garbage idx/tot means the
                    // demodulated bit stream is not framed where we think it is.
                    // Show what we actually decoded. This one line separates the
                    // three failure modes on sight: readable text with a few wrong
                    // characters = bit errors (link margin); readable text but a bad
                    // idx/tot = header corruption; noise = the bit stream is not
                    // framed where sync thinks it is.
                    // The CRC covers idx and tot as well as the payload, so a
                    // byte-perfect payload still fails if the 16-bit header is
                    // wrong. Recompute it here and show it against the CRC that
                    // actually arrived: equal means the frame is self-consistent
                    // and the rejection came from the header sanity check;
                    // different means something in [idx|tot|payload] flipped.
                    uint16_t rx_crc = 0, calc_crc = 0;
                    {
                        std::vector<uint8_t> fb;
                        fb.push_back(idx);
                        fb.push_back(tot);
                        for (unsigned char c : payload) fb.push_back(c);
                        calc_crc = crc16_ccitt(fb);
                        const size_t crc_off = 16 + payload.size() * 8;
                        if (raw.size() >= crc_off + 16)
                            for (int b = 0; b < 16; ++b)
                                rx_crc = (uint16_t)((rx_crc << 1) | (raw[crc_off + b] & 1));
                    }
                    // Print the WHOLE payload, not a prefix: the first bytes
                    // looking right says nothing about the other hundred.
                    std::string prev;
                    for (unsigned char c : payload)
                        prev += (c >= 0x20 && c < 0x7F) ? (char)c
                              : (c == '\n' ? '/' : '.');
                    std::cout << "[RX] burst " << rx_bursts << " blk=" << rx.first
                              << " REJECTED: crc=" << (crc_ok ? "PASS" : "FAIL")
                              << " idx=" << (int)idx << " tot=" << (int)tot
                              << " demod_bits=" << rx.second.size()
                              << " payload_bytes=" << payload.size()
                              << std::hex << std::showbase
                              << "  crc_rx=" << rx_crc << " crc_calc=" << calc_crc
                              << std::dec << std::noshowbase
                              << (rx_crc == calc_crc ? " (MATCH)" : " (DIFFER)")
                              << "\n      text=\"" << prev << "\""
                              << std::endl;
                    // Score the raw demodulated bits against every known chunk.
                    if (!ber_chunks.empty()) {
                        double best = 2.0; int best_i = -1; size_t best_e = 0, best_n = 0;
                        for (size_t ci = 0; ci < ber_chunks.size(); ++ci) {
                            auto exp_pkt = build_packet_bits(ber_chunks[ci],
                                                             (uint8_t)ci,
                                                             (uint8_t)ber_chunks.size());
                            std::vector<uint8_t> exp_tx =
                                config.fec ? fec_encode_block(exp_pkt) : exp_pkt;
                            size_t n = std::min(rx.second.size(), exp_tx.size()), e = 0;
                            if (!n) continue;
                            for (size_t i = 0; i < n; ++i) e += (rx.second[i] != exp_tx[i]);
                            double r = (double)e / (double)n;
                            if (r < best) { best = r; best_i = (int)ci; best_e = e; best_n = n; }
                        }
                        if (best_i >= 0) {
                            std::cout << "      pre-FEC BER vs closest chunk ("
                                      << best_i + 1 << "/" << ber_chunks.size() << "): "
                                      << 100.0 * best << "%  (" << best_e << "/"
                                      << best_n << " bits)" << std::endl;
                            // A uniform BER means noise. A clean prefix followed
                            // by a region that matches again once you shift by a
                            // bit or two means samples went MISSING mid-burst --
                            // a slip, not noise, and no amount of gain fixes it.
                            // Report where the match breaks and whether the rest
                            // realigns under a small shift.
                            auto exp_pkt = build_packet_bits(ber_chunks[best_i],
                                                             (uint8_t)best_i,
                                                             (uint8_t)ber_chunks.size());
                            std::vector<uint8_t> exp_tx =
                                config.fec ? fec_encode_block(exp_pkt) : exp_pkt;
                            size_t n = std::min(rx.second.size(), exp_tx.size());
                            size_t first_bad = n;
                            for (size_t i = 0; i < n; ++i)
                                if (rx.second[i] != exp_tx[i]) { first_bad = i; break; }
                            std::cout << "      first mismatching coded bit: " << first_bad
                                      << " of " << n;
                            if (first_bad < n) {
                                int best_shift = 0; double best_rate = 1.0;
                                for (int sh = -4; sh <= 4; ++sh) {
                                    size_t e = 0, cnt = 0;
                                    for (size_t i = first_bad; i < n; ++i) {
                                        long j = (long)i + sh;
                                        if (j < 0 || j >= (long)exp_tx.size()) continue;
                                        e += (rx.second[i] != exp_tx[j]); ++cnt;
                                    }
                                    if (cnt > 32) {
                                        double r = (double)e / (double)cnt;
                                        if (r < best_rate) { best_rate = r; best_shift = sh; }
                                    }
                                }
                                std::cout << "  |  tail best match at shift "
                                          << best_shift << " with "
                                          << 100.0 * best_rate << "% errors"
                                          << (best_shift != 0 && best_rate < 0.10
                                              ? "  <-- SLIP: samples lost mid-burst"
                                              : (best_rate > 0.35
                                                 ? "  <-- tail is noise, not the signal"
                                                 : ""));
                            }
                            std::cout << std::endl;
                        }
                    }
                    continue;
                }
                crc_pass++;
                // MARL multi-agent AP: emit a machine-readable line per CRC-OK
                // burst so the Python AP can route an ACK to the transmitting agent
                // (payload byte 0 = agent id). Printed for EVERY good burst
                // (including duplicates), regardless of message-type, and flushed so
                // the AP reads it immediately. hex carries the full payload in case
                // the AP needs more than the id.
                if (marl_report) {
                    static const char* HX = "0123456789ABCDEF";
                    std::string hex;
                    for (unsigned char c : payload) { hex += HX[c >> 4]; hex += HX[c & 0xF]; }
                    int id = payload.empty() ? -1
                                             : (int)(unsigned char)payload[0];
                    std::cout << "[BURST] id=" << id
                              << " idx=" << (int)idx << " tot=" << (int)tot
                              << " nbytes=" << payload.size()
                              << " hex=" << hex << std::endl;   // std::endl flushes
                }
                total = tot;
                if ((int)parts.size() < tot) { parts.resize(tot); got.resize(tot, false); }
                bool first = !got[idx];
                parts[idx] = payload; got[idx] = true;
                int have = 0; for (bool g : got) have += g ? 1 : 0;
                std::cout << "[RX] chunk " << (int)idx + 1 << "/" << (int)tot
                          << (first ? "  [CRC OK, new]" : "  [CRC OK, dup]")
                          << " burst=" << rx_bursts   // n-th [EVM] line = n-th burst
                          << "  (" << have << "/" << (int)tot << " verified)";
                // Text is printed inline; random bytes aren't readable, so only
                // the final hex summary is shown (below), not per-chunk garbage.
                if (message_type != "random")
                    std::cout << ": \"" << payload << "\"";
                std::cout << "\n";
                if (have == total) {
                    if (stop_on_complete) {
                        std::cout << "[RX] all " << total
                                  << " chunks CRC-verified — message complete, stopping.\n";
                        break;
                    } else if (!announced_complete) {
                        announced_complete = true;
                        std::cout << "[RX] all " << total << " chunks CRC-verified — "
                                  << "message complete (--stop-on-complete false: still "
                                  << "receiving; stops on idle timeout / Ctrl-C).\n";
                    }
                }
            } else {
                std::this_thread::sleep_for(std::chrono::milliseconds(50));
                if (rx_idle_timeout > 0.0 && got_any) {
                    double idle = std::chrono::duration<double>(
                        std::chrono::steady_clock::now() - last_rx).count();
                    if (idle >= rx_idle_timeout) {
                        std::cout << "[RX] no new bursts for " << idle
                                  << " s (>= " << rx_idle_timeout
                                  << " s) — TX finished, stopping.\n";
                        break;
                    }
                }
            }
        }
        std::cout << "[RX] bursts=" << rx_bursts << "  CRC-pass=" << crc_pass
                  << "  CRC-fail(dropped)=" << crc_fail << "\n";
        {
            int have = 0; for (bool g : got) have += g ? 1 : 0;
            if (total > 0 && have < total)
                std::cout << "[RX] WARNING: only " << have << "/" << total
                          << " chunks verified — message INCOMPLETE (raise --tx-reps"
                             " or link margin).\n";
        }
        std::string full; for (auto& p : parts) full += p;
        if (!out_file.empty()) {
            std::ofstream o(out_file, std::ios::binary);
            if (o) { o.write(full.data(), (std::streamsize)full.size());
                     std::cout << "[RX] wrote " << full.size() << " bytes to "
                               << out_file << "\n"; }
            else std::cerr << "[RX] could not open out-file " << out_file << "\n";
        }
        std::cout << "\n================ DECODED MESSAGE ================\n";
        if (message_type == "random") {
            // Random bytes aren't readable — show a byte count + hex preview.
            static const char* HX = "0123456789ABCDEF";
            std::string hs;
            for (size_t i = 0; i < full.size() && i < 32; ++i) {
                unsigned char c = static_cast<unsigned char>(full[i]);
                hs += HX[c >> 4]; hs += HX[c & 0xF]; hs += ' ';
            }
            std::cout << "[random payload] " << full.size()
                      << " bytes, all CRC-verified (bit-error free).\n"
                      << "hex: " << hs << (full.size() > 32 ? "..." : "") << "\n";
        } else {
            std::cout << full << "\n";
        }
        std::cout << "=================================================\n";

    } else if (mode == "source") {   // role both (legacy single-box loopback ARQ)
        RfAckLink ack(transceiver, bytes_length, config.fec);   // ACK over RF (loopback)
        SOURCE source(transceiver, ack, timeout_ms, num_bits, max_attempts, config.fec);
        source.start(chunks);

        std::cout << "[SOURCE] Running — Ctrl-C to stop\n";
        while (!global_stop_signal.load())
            std::this_thread::sleep_for(std::chrono::milliseconds(500));

        source.stop();

    } else {   // role both, mode sink (legacy single-box loopback ARQ)
        RfAckLink ack(transceiver, bytes_length, config.fec);   // ACK over RF (loopback)
        SINK sink(transceiver, ack, timer_interval, config.fec, bytes_length);
        sink.start();

        std::cout << "[SINK] Running — Ctrl-C to stop\n";
        while (!global_stop_signal.load())
            std::this_thread::sleep_for(std::chrono::milliseconds(500));

        sink.stop();
        sink.print_received_message(true);       // the one report, at the end
    }

    transceiver.stop();

    // Auto-render the figure from the captured signals (best effort — needs
    // python3 + numpy + matplotlib). Data files remain either way.
    if (viz_on) {
        std::string script;
        for (const char* c : {"tools/plot_viz.py", "../tools/plot_viz.py",
                              "../../tools/plot_viz.py"})
            if (std::filesystem::exists(c)) { script = c; break; }
        if (!script.empty()) {
            std::string cmd = "MPLBACKEND=Agg python3 \"" + script + "\" \"" + viz::dir
                + "\" --fs " + std::to_string(config.rx_rate)
                + " --save \"" + viz::dir + "/figure.png\" 2>/dev/null";
            int rc = std::system(cmd.c_str());
            if (rc == 0)
                std::cout << "[VIZ] figure saved to " << viz::dir << "/figure.png\n";
            else
                std::cout << "[VIZ] auto-plot failed (need python3+numpy+matplotlib). "
                             "Run: python3 " << script << " " << viz::dir << "\n";
        } else {
            std::cout << "[VIZ] plot_viz.py not found; run it on " << viz::dir << " to plot.\n";
        }
    }

    std::cout << "[MAIN] Finished\n";
    return EXIT_SUCCESS;
}
