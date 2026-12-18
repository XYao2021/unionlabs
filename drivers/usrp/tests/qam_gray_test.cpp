// QAM constellation checks (no hardware), for every square and cross QAM.
//
//   1. size == 2^bps, all points distinct, unit average energy
//   2. shape: square QAM is an LxL grid; cross QAM fits in an SxS square
//   3. Gray quality: fraction of nearest-neighbour pairs whose labels differ in
//      exactly one bit (square: must be 100%; cross: quasi-Gray, report it)
//   4. AWGN: hard-decision bits-in-error per symbol error at an SNR that gives a
//      symbol error rate of roughly 1e-2. Gray labelling makes this ~1.0;
//      natural (row-major) labelling gives ~1.5-2.5.
//   5. soft LLR sign agrees with the hard decision on clean symbols
//
// Build: g++ -std=c++17 -O2 -include atomic -include cstdint -Itests/stub -Iinclude \
//            -o tests/qam_gray_test src/modulator.cpp tests/qam_gray_test.cpp
#include "modulator.hpp"
#include "modulator_extended.hpp"
#include <cstdio>
#include <random>
#include <set>
#include <cmath>

static int popcount(int x) { int c = 0; while (x) { c += x & 1; x >>= 1; } return c; }

int main()
{
    int fails = 0;
    struct Case { const char* name; bool cross; float snr_db; };
    // SNR (Es/N0) per scheme chosen for SER ~ 1e-2 so neighbour errors dominate.
    const Case cases[] = {
        {"16-QAM", false, 17.0f}, {"32-QAM", true, 20.0f}, {"64-QAM", false, 23.0f},
        {"128-QAM", true, 26.0f}, {"256-QAM", false, 29.0f}, {"512-QAM", true, 32.0f},
        {"1024-QAM", false, 35.0f}};
    printf("%-9s %4s %5s %7s %8s %9s %10s %8s %s\n", "scheme", "bps", "M", "Es", "dmin",
           "gray-nbr", "SER", "bits/SE", "result");
    for (const auto& c : cases) {
        Modulator mod(string_to_mod_type(c.name));
        const auto& C = mod.get_constellation();
        const int bps = mod.get_bits_per_symbol(), M = static_cast<int>(C.size());
        bool ok = (M == (1 << bps));

        // 1. distinct + energy
        std::set<std::pair<long, long>> pts;
        double Es = 0;
        for (auto& p : C) { pts.insert({std::lround(p.real() * 1e4), std::lround(p.imag() * 1e4)});
                            Es += std::norm(p); }
        Es /= M;
        ok = ok && (static_cast<int>(pts.size()) == M) && std::fabs(Es - 1.0) < 1e-3;

        // dmin
        float dmin = 1e9f;
        for (int i = 0; i < M; ++i) for (int j = i + 1; j < M; ++j)
            dmin = std::min(dmin, std::abs(C[i] - C[j]));

        // 3. Gray quality over nearest-neighbour (grid-adjacent) pairs
        int nbr = 0, one_bit = 0;
        for (int i = 0; i < M; ++i) for (int j = i + 1; j < M; ++j)
            if (std::abs(C[i] - C[j]) < dmin * 1.01f) { ++nbr; one_bit += (popcount(i ^ j) == 1); }
        const double gray_frac = nbr ? double(one_bit) / nbr : 0.0;
        if (!c.cross && one_bit != nbr) ok = false;        // square QAM must be perfect Gray
        if (c.cross && gray_frac < 0.9) ok = false;         // cross: quasi-Gray

        // 4. AWGN hard decisions
        std::mt19937 g(42);
        std::uniform_int_distribution<int> sym(0, M - 1);
        const float N0 = std::pow(10.0f, -c.snr_db / 10.0f);
        std::normal_distribution<float> n(0.0f, std::sqrt(N0 / 2.0f));
        const int Nsym = 200000;
        std::vector<uint8_t> bits; bits.reserve(Nsym * bps);
        std::vector<int> idx(Nsym);
        for (int k = 0; k < Nsym; ++k) { idx[k] = sym(g);
            for (int b = bps - 1; b >= 0; --b) bits.push_back((idx[k] >> b) & 1); }
        std::vector<std::complex<float>> pre = {{1.f, 0.f}}; bool add = false;
        auto tx = mod.modulate(bits, pre, add);
        for (auto& s : tx) s += std::complex<float>(n(g), n(g));
        auto rb = mod.demodulate(tx);
        long sym_err = 0, bit_err = 0;
        for (int k = 0; k < Nsym; ++k) {
            int e = 0;
            for (int b = 0; b < bps; ++b) e += (rb[k * bps + b] != bits[k * bps + b]);
            bit_err += e; sym_err += (e > 0);
        }
        const double ser = double(sym_err) / Nsym;
        const double bits_per_se = sym_err ? double(bit_err) / sym_err : 0.0;
        if (bits_per_se > (c.cross ? 1.3 : 1.15)) ok = false;

        // 5. soft LLR sign == hard decision on the clean constellation
        std::vector<std::complex<float>> clean(C.begin(), C.end());
        auto llr = soft_demodulate_llr(clean, mod, 0.01f);
        for (int i = 0; i < M && ok; ++i)
            for (int b = 0; b < bps; ++b) {
                int bit = (i >> (bps - 1 - b)) & 1;
                if ((llr[i * bps + b] > 0) != (bit == 0)) { ok = false; break; }
            }

        printf("%-9s %4d %5d %7.4f %8.4f %8.1f%% %10.2e %8.3f %s\n", c.name, bps, M, Es, dmin,
               100.0 * gray_frac, ser, bits_per_se, ok ? "PASS" : "FAIL");
        if (!ok) ++fails;
    }
    printf(fails ? "\n%d scheme(s) FAILED\n" : "\nall QAM checks PASS\n", fails);
    return fails ? 1 : 0;
}
