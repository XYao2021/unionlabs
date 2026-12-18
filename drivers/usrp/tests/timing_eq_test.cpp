// Offline check of the --timing modes (timing_interp.hpp) and --eq_type modes
// (preamble_eq.hpp). No hardware is needed.
//
// TX: [63-symbol m-sequence preamble | data], RRC-shaped (roll-off 0.25) at os
//     samples/symbol, with a chosen fractional start delay, optional sample-clock
//     drift and an optional multipath channel, plus AWGN.
// RX: 151-tap RRC matched filter, then an integer brute-force ACQ (like
//     synchronization.hpp), then timing recovery, then preamble LS gain/phase, then
//     the optional equaliser. Reports EVM (dB) and symbol errors on the data.
//
// Build: g++ -std=c++17 -O2 -include atomic -include cstdint -Itests/stub -Iinclude \
//            -o tests/timing_eq_test src/modulator.cpp tests/timing_eq_test.cpp
#include "modulator.hpp"
#include "modulator_extended.hpp"
#include "messages.hpp"
#include "taps.hpp"
#include "timing_interp.hpp"
#include "preamble_eq.hpp"
#include <cstdio>
#include <random>

using cf = std::complex<float>;

static double rrc(double t, double beta)          // t in symbols, unit-energy-ish
{
    if (std::abs(t) < 1e-9) return 1.0 + beta * (4.0 / M_PI - 1.0);
    if (beta > 0 && std::abs(std::abs(t) - 1.0 / (4 * beta)) < 1e-9)
        return beta / M_SQRT2 * ((1 + 2 / M_PI) * std::sin(M_PI / (4 * beta)) + (1 - 2 / M_PI) * std::cos(M_PI / (4 * beta)));
    return (std::sin(M_PI * t * (1 - beta)) + 4 * beta * t * std::cos(M_PI * t * (1 + beta)))
         / (M_PI * t * (1 - 16 * beta * beta * t * t));
}

struct Case { int os; double frac; double ppm; bool multipath; };

struct Out { double evm_db; int ser; int n; };

static Out run(const char* scheme, const Case& c, timing::Mode tm, peq::Mode em, double snr_db, unsigned seed)
{
    const double beta = 0.25;
    std::mt19937 g(seed);
    std::uniform_int_distribution<int> bit(0, 1);
    std::normal_distribution<double> nz(0, 1);
    Modulator mod(string_to_mod_type(scheme));
    const int bps = mod.get_bits_per_symbol();
    const int Nd = 600;
    std::vector<uint8_t> bits(Nd * bps);
    for (auto& b : bits) b = bit(g);
    std::vector<cf> p0 = {{1, 0}}; bool add = false;
    auto data = mod.modulate(bits, p0, add);
    static const auto pre = generate_msequence_preamble(6);
    std::vector<cf> a(pre.begin(), pre.end());
    a.insert(a.end(), data.begin(), data.end());
    const int N = (int)a.size();

    // Multipath (symbol-spaced echoes, applied to the symbol train before shaping)
    if (c.multipath) {
        const cf h1 = std::polar(0.45f, 1.1f), h2 = std::polar(0.2f, -2.0f);
        std::vector<cf> b(a.size());
        for (int k = 0; k < N; ++k) b[k] = a[k] + (k >= 1 ? h1 * a[k - 1] : cf(0)) + (k >= 2 ? h2 * a[k - 2] : cf(0));
        a.swap(b);
    }

    // Continuous-time RRC shaping with fractional delay and clock drift
    const int os = c.os, lead = 40 * os, M = (N + 80) * os;
    const double drift = c.ppm * 1e-6;
    std::vector<cf> s(M);
    for (int m = 0; m < M; ++m) {
        const double tsym = (m - lead) * (1.0 + drift) / os - c.frac / os;   // RX sample m in TX symbol time
        const int k0 = (int)std::floor(tsym);
        std::complex<double> acc(0, 0);
        for (int k = k0 - 12; k <= k0 + 12; ++k)
            if (k >= 0 && k < N) acc += std::complex<double>(a[k]) * rrc(tsym - k, beta);
        s[m] = cf((float)acc.real(), (float)acc.imag());
    }
    // AWGN at the symbol SNR
    const double sig = 1.0 / os;   // average power per sample of the shaped unit-energy stream (approx.)
    double ps = 0; for (auto& v : s) ps += std::norm(v); ps /= M;
    const double sigma = std::sqrt(ps * std::pow(10.0, -snr_db / 10.0) * os / 2.0);
    (void)sig;
    for (auto& v : s) v += cf((float)(sigma * nz(g)), (float)(sigma * nz(g)));

    // Matched filter
    const int T = 151;
    std::vector<cf> taps(T);
    rrc_pulse(taps.data(), (T - 1) / 2, os, 1, beta);
    std::vector<cf> y(M);
    for (int m = 0; m < M; ++m) {
        cf acc(0);
        for (int i = 0; i < T; ++i) { const int j = m - i + (T - 1) / 2; if (j >= 0 && j < M) acc += taps[i] * s[j]; }
        y[m] = acc;
    }

    // Integer ACQ
    int tau = 0; double best = -1;
    for (int t = 0; t + (N - 1) * os < M; ++t) {
        const double cc = timing::preamble_corr(y, pre, os, t);
        if (cc > best) { best = cc; tau = t; }
    }
    auto r = timing::recover(y, pre, os, tau, N, tm, 0.002f, 0.707f);
    auto& z = r.syms;
    if ((int)z.size() < N) return {99, Nd, Nd};

    // Preamble LS gain + phase (what PhaseOffsetCorrector does)
    std::complex<double> acc(0, 0); double pe = 0;
    for (size_t n = 0; n < pre.size(); ++n) { acc += std::complex<double>(z[n]) * std::conj(std::complex<double>(pre[n])); pe += std::norm(pre[n]); }
    const cf h = cf((float)(acc.real() / pe), (float)(acc.imag() / pe));
    for (auto& v : z) v /= h;

    if (em != peq::Mode::None) {
        peq::Equalizer eq(em, 11, 3, 0.01f, false, mod.get_constellation());
        z = eq.run(z, pre);
    }

    // EVM and symbol errors on the data part (data symbols are the un-echoed originals)
    double e = 0; int ser = 0;
    for (int k = 0; k < Nd; ++k) {
        const cf ref = data[k], got = z[pre.size() + k];
        e += std::norm(got - ref);
        const auto& con = mod.get_constellation();
        cf best_c = con[0]; float bd = 1e30f;
        for (auto& q : con) { float d = std::norm(got - q); if (d < bd) { bd = d; best_c = q; } }
        ser += (std::abs(best_c - ref) > 1e-4f);
    }
    return {10 * std::log10(e / Nd + 1e-12), ser, Nd};
}

int main()
{
    int fails = 0;
    const timing::Mode TM[] = {timing::Mode::Integer, timing::Mode::Interp, timing::Mode::Gardner, timing::Mode::Oerder};

    printf("=== timing modes: EVM dB (symbol errors / 600), 64-QAM, SNR 35 dB, no EQ ===\n");
    printf("%-4s %-6s %-6s | %16s %16s %16s %16s\n", "os", "frac", "ppm", "integer", "interp", "gardner", "oerder");
    const Case cases[] = {{2, 0.0, 0, false}, {2, 0.5, 0, false}, {2, 0.25, 0, false},
                          {4, 0.5, 0, false}, {10, 0.5, 0, false}, {2, 0.3, 200, false}};
    for (auto& c : cases) {
        printf("%-4d %-6.2f %-6.0f |", c.os, c.frac, c.ppm);
        double ev[4];
        for (int i = 0; i < 4; ++i) {
            auto o = run("64-QAM", c, TM[i], peq::Mode::None, 35, 11);
            ev[i] = o.evm_db;
            printf("  %7.1f (%4d)", o.evm_db, o.ser);
        }
        printf("\n");
        // interp must reach the noise floor (≈ -35 dB) to within 3 dB at any offset
        // Without drift every fractional mode must reach the -35 dB noise floor
        // (within 2 dB). With an (exaggerated) 200 ppm clock drift only gardner
        // tracks; it must beat the feed-forward interp by > 5 dB.
        if (c.ppm == 0) for (int i = 1; i < 4; ++i)
            if (ev[i] > -33) { printf("   FAIL: mode %d EVM %.1f dB > -33\n", i, ev[i]); ++fails; }
        if (c.ppm > 0 && ev[2] > ev[1] - 5) { printf("   FAIL: gardner did not track drift\n"); ++fails; }
    }

    printf("\n=== equaliser modes: EVM dB (symbol errors / 600), os 4, interp timing, SNR 32 dB ===\n");
    const peq::Mode EM[] = {peq::Mode::None, peq::Mode::LS, peq::Mode::LMS, peq::Mode::DFE};
    const char* sch[] = {"QPSK", "16-QAM", "64-QAM", "256-QAM"};
    for (bool mp : {false, true}) {
        printf("channel: %s\n", mp ? "multipath 1, 0.45, 0.2 (symbol-spaced)" : "flat");
        printf("  %-8s | %16s %16s %16s %16s\n", "scheme", "none", "ls", "lms", "dfe");
        for (auto s : sch) {
            printf("  %-8s |", s);
            double ev[4];
            for (int i = 0; i < 4; ++i) {
                auto o = run(s, {4, 0.37, 0, mp}, timing::Mode::Interp, EM[i], 32, 5);
                ev[i] = o.evm_db;
                printf("  %7.1f (%4d)", o.evm_db, o.ser);
            }
            printf("\n");
            if (!mp && ev[1] > ev[0] + 1.5) { printf("   FAIL: ls costs > 1.5 dB on a flat channel\n"); ++fails; }
            if (mp && (ev[1] > -24 || ev[3] > -28)) { printf("   FAIL: ls/dfe did not equalise multipath\n"); ++fails; }
            if (mp && ev[0] < -10) { printf("   FAIL: multipath channel too mild to test\n"); ++fails; }
        }
    }
    printf(fails ? "\n%d check(s) FAILED\n" : "\nall timing/equaliser checks PASS\n", fails);
    return fails ? 1 : 0;
}
