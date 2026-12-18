// Receiver gain-normalisation check (no hardware).
// A burst [preamble | data] arrives scaled by an unknown gain and rotated by an
// unknown phase, plus a little noise. PhaseOffsetCorrector (preamble method)
// must undo both, so every QAM order demodulates error-free. Before the
// 2026-12-10 fix it undid only the phase: QAM16+ failed whenever gain != 1.
//
// Build: g++ -std=c++17 -O2 -include atomic -include cstdint -Itests/stub -Iinclude \
//            -o tests/qam_gain_test src/modulator.cpp tests/qam_gain_test.cpp
#include "modulator.hpp"
#include "modulator_extended.hpp"
#include "phase_offset.hpp"
#include "messages.hpp"
#include <cstdio>
#include <random>
#include <iostream>
#include <sstream>

int main()
{
    auto pre = generate_msequence_preamble(6);              // 63-symbol BPSK preamble
    std::mt19937 g(7);
    std::uniform_int_distribution<int> bit(0, 1);
    std::normal_distribution<float> n(0.0f, 1.0f);
    int fails = 0;
    const char* schemes[] = {"QPSK", "16-QAM", "32-QAM", "64-QAM", "128-QAM",
                             "256-QAM", "512-QAM", "1024-QAM"};
    const float gains[] = {0.3f, 1.0f, 3.0f};
    printf("%-9s %6s %10s %10s %s\n", "scheme", "gain", "est_gain", "bit_err", "result");
    for (auto s : schemes) {
        Modulator mod(string_to_mod_type(s));
        const int bps = mod.get_bits_per_symbol();
        std::vector<uint8_t> bits(400 * bps);
        for (auto& b : bits) b = bit(g);
        std::vector<std::complex<float>> p0 = {{1.f, 0.f}}; bool add = false;
        auto data = mod.modulate(bits, p0, add);
        for (float gain : gains) {
            std::vector<std::complex<float>> rx(pre.begin(), pre.end());
            rx.insert(rx.end(), data.begin(), data.end());
            const std::complex<float> h = std::polar(gain, 0.7f);   // 40 deg
            const float sigma = gain * 0.004f;                      // ~45 dB SNR
            for (auto& r : rx) r = r * h + std::complex<float>(sigma * n(g), sigma * n(g));

            PhaseOffsetCorrector pc(mod, pre, (int)pre.size(), /*tracker*/ true);
            std::streambuf* old = std::cout.rdbuf();
            std::ostringstream sink; std::cout.rdbuf(sink.rdbuf());  // silence chatter
            auto out = pc.correct(rx);
            std::cout.rdbuf(old);
            std::vector<std::complex<float>> d(out.begin() + pre.size(), out.end());
            auto rb = mod.demodulate(d);
            int e = 0;
            for (size_t i = 0; i < bits.size() && i < rb.size(); ++i) e += (rb[i] != bits[i]);
            const bool ok = (e == 0);
            printf("%-9s %6.2f %10.3f %10d %s\n", s, gain, pc.get_last_gain_estimate(), e,
                   ok ? "PASS" : "FAIL");
            if (!ok) ++fails;
        }
    }
    printf(fails ? "\n%d case(s) FAILED\n" : "\nall gain-normalisation checks PASS\n", fails);
    return fails ? 1 : 0;
}
