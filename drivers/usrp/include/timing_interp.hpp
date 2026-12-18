// timing_interp.hpp: fractional symbol-timing recovery for the single-carrier RX.
//
// ACQ (synchronization.hpp) picks the best WHOLE sample by brute-force preamble
// correlation, so the timing error is up to ±half a sample: ±T/4 at 2 samples per
// symbol. The resulting ISI caps EVM at roughly 10-15 dB, which breaks 16-QAM and
// above at the default rate. The modes below refine that to a fraction of a sample,
// and then sample the burst through a band-limited interpolator. --timing selects
// the mode:
//
//   integer : legacy. Whole-sample ACQ decision, no interpolation.
//   interp  : data-aided feed-forward. Maximise the preamble correlation over a
//             1/16-sample grid (plus a parabolic refinement), then sample every
//             symbol at that fractional instant. This is the ML timing estimate
//             for a known preamble. No loop, so it cannot drift or diverge.
//   gardner : starts from the 'interp' estimate, then a Gardner TED with a PI loop
//             (--timing_loop_bw, --timing_damping) tracks the sample-clock drift
//             between the two radios over the burst. The Gardner TED is non-data-
//             aided and insensitive to carrier phase.
//   oerder  : Oerder & Meyr square-law feed-forward estimator over the WHOLE burst
//             (preamble + data, 4 interpolated samples per symbol). Non-data-aided,
//             so it uses every symbol, not just the 63-symbol preamble. Its
//             accuracy drops for small roll-off: the spectral line weakens.
//
// The interpolator is a 16-tap Blackman-windowed sinc evaluated at the exact
// fractional position. Cubic Lagrange is too coarse at 2 samples/symbol: the
// signal reaches 0.31 cycles/sample there, and cubic interpolation alone would
// give a ~-25 dB EVM floor.
#ifndef TIMING_INTERP_HPP
#define TIMING_INTERP_HPP

#include <algorithm>
#include <cmath>
#include <complex>
#include <string>
#include <vector>

namespace timing {

using cf = std::complex<float>;

enum class Mode { Integer, Interp, Gardner, Oerder };

inline bool parse_mode(std::string s, Mode& m)
{
    std::transform(s.begin(), s.end(), s.begin(), ::tolower);
    if (s == "integer" || s == "int" || s == "none" || s == "off") { m = Mode::Integer; return true; }
    if (s == "interp"  || s == "preamble" || s == "ff")             { m = Mode::Interp;  return true; }
    if (s == "gardner")                                             { m = Mode::Gardner; return true; }
    if (s == "oerder"  || s == "oerder-meyr" || s == "om")          { m = Mode::Oerder;  return true; }
    return false;
}

inline const char* mode_name(Mode m)
{
    switch (m) {
        case Mode::Integer: return "integer";
        case Mode::Interp:  return "interp";
        case Mode::Gardner: return "gardner";
        case Mode::Oerder:  return "oerder";
    }
    return "?";
}

// Band-limited value of x at real-valued sample index t (zero outside the buffer).
inline cf interp(const std::vector<cf>& x, double t)
{
    constexpr int H = 8;                       // 16 taps: t-7 .. t+8
    const double fl = std::floor(t);
    const double mu = t - fl;
    const long   i0 = static_cast<long>(fl);
    if (mu < 1e-9) {                           // exactly on a sample
        return (i0 >= 0 && i0 < (long)x.size()) ? x[i0] : cf(0, 0);
    }
    std::complex<double> acc(0, 0);
    double wsum = 0;
    for (int k = -H + 1; k <= H; ++k) {
        const long   idx = i0 + k;
        const double d   = k - mu;             // distance from t, in samples
        const double s   = std::sin(M_PI * d) / (M_PI * d);
        const double u   = (d + H) / (2.0 * H);   // 0..1 across the window
        const double w   = 0.42 - 0.5 * std::cos(2 * M_PI * u) + 0.08 * std::cos(4 * M_PI * u);
        const double h   = s * w;
        wsum += h;
        if (idx >= 0 && idx < (long)x.size())
            acc += std::complex<double>(x[idx]) * h;
    }
    if (std::abs(wsum) > 1e-9) acc /= wsum;    // unit DC gain
    return cf(static_cast<float>(acc.real()), static_cast<float>(acc.imag()));
}

// |Σ conj(p_n) x(t + n*os)|: preamble correlation at a fractional start time.
inline double preamble_corr(const std::vector<cf>& x, const std::vector<cf>& pre, int os, double t)
{
    std::complex<double> acc(0, 0);
    for (size_t n = 0; n < pre.size(); ++n)
        acc += std::complex<double>(std::conj(pre[n]) * interp(x, t + double(n) * os));
    return std::abs(acc);
}

// Fractional preamble start near the integer ACQ peak tau.
inline double refine_start(const std::vector<cf>& x, const std::vector<cf>& pre, int os, int tau)
{
    constexpr int G = 16;                       // grid: 1/16 sample, ±1 sample
    double best = -1, bt = tau;
    std::vector<double> c(2 * G + 1);
    for (int g = -G; g <= G; ++g) {
        const double t = tau + double(g) / G;
        c[g + G] = preamble_corr(x, pre, os, t);
        if (c[g + G] > best) { best = c[g + G]; bt = t; }
    }
    const int gi = static_cast<int>(std::lround((bt - tau) * G)) + G;
    if (gi > 0 && gi < 2 * G) {                 // parabolic refinement of the peak
        const double a = c[gi - 1], b = c[gi], d = c[gi + 1];
        const double den = a - 2 * b + d;
        if (std::abs(den) > 1e-12) {
            const double off = 0.5 * (a - d) / den;
            if (std::abs(off) <= 1.0) bt += off / G;
        }
    }
    return bt;
}

// Oerder & Meyr: timing offset (in samples, within ±os/2) of the optimum
// sampling instant relative to integer start tau, using N symbols.
inline double oerder_meyr_offset(const std::vector<cf>& x, int os, int tau, int N)
{
    std::complex<double> X(0, 0);
    const double step = os / 4.0;
    for (int m = 0; m < 4 * N; ++m) {
        const double r = std::norm(interp(x, tau + m * step));
        X += r * std::polar(1.0, -M_PI / 2.0 * (m % 4));
    }
    const double eps = -std::arg(X) / (2.0 * M_PI);   // symbols, in [-0.5, 0.5)
    return eps * os;
}

struct Result {
    std::vector<cf> syms;     // N symbols at 1 sample/symbol, preamble first
    double t0 = 0;            // fractional start used (samples)
    double drift = 0;         // Gardner only: total timing correction over the burst (samples)
};

// Sample N symbols starting at t0 with fixed spacing os.
inline std::vector<cf> sample_fixed(const std::vector<cf>& x, double t0, int os, int N)
{
    std::vector<cf> y; y.reserve(N);
    for (int k = 0; k < N; ++k) {
        const double t = t0 + double(k) * os;
        if (t > double(x.size()) - 1) break;
        y.push_back(interp(x, t));
    }
    return y;
}

// Gardner TED + PI loop. bw = loop noise bandwidth BnT, zeta = damping.
inline std::vector<cf> sample_gardner(const std::vector<cf>& x, double t0, int os, int N,
                                      float bw, float zeta, double* drift_out = nullptr,
                                      int npre = 0)
{
    // Normalise the TED by the signal power so the loop gain is level independent.
    double P = 0; int cnt = 0;
    for (int k = 0; k < std::max(8, npre); ++k) {
        const double t = t0 + double(k) * os;
        if (t > double(x.size()) - 1) break;
        P += std::norm(interp(x, t)); ++cnt;
    }
    P = cnt ? P / cnt : 1.0;
    if (P < 1e-20) P = 1.0;

    // Standard 2nd-order loop gains (Rice, Digital Communications, App. C).
    // Kd = TED slope measured on a raised-cosine pulse after power normalisation;
    // tests/timing_eq_test.cpp checks lock and drift tracking for os = 2..10.
    const double theta = bw / (zeta + 0.25 / zeta);
    const double den   = 1 + 2 * zeta * theta + theta * theta;
    const double Kd    = 0.7;                   // TED slope, per symbol of error
    const double Kp    = (4 * zeta * theta / den) / Kd;
    const double Ki    = (4 * theta * theta / den) / Kd;

    std::vector<cf> y; y.reserve(N);
    double t = t0, integ = 0, total = 0;
    cf prev(0, 0);
    for (int k = 0; k < N; ++k) {
        if (t > double(x.size()) - 1) break;
        const cf cur = interp(x, t);
        if (k > 0) {
            const cf mid = interp(x, t - os / 2.0);
            // Gardner: e = Re{ y(k-1/2)* [y(k) - y(k-1)] }. Measured S-curve
            // (power-normalised): e > 0 when sampling LATE, slope ~0.7 per symbol
            // of error, so move t back by the loop output.
            const double e = std::real(std::conj(mid) * (cur - prev)) / P;
            integ += Ki * e;
            double v = Kp * e + integ;              // in symbols
            v = std::max(-0.1, std::min(0.1, v));
            t     -= v * os;
            total -= v * os;
        }
        y.push_back(cur);
        prev = cur;
        t += os;
    }
    if (drift_out) *drift_out = total;
    return y;
}

// Full recovery from the integer ACQ start tau. N = preamble + data symbols.
inline Result recover(const std::vector<cf>& x, const std::vector<cf>& pre, int os, int tau,
                      int N, Mode mode, float bw = 0.005f, float zeta = 0.707f)
{
    Result r;
    switch (mode) {
    case Mode::Integer:
        r.t0 = tau;
        r.syms = sample_fixed(x, tau, os, N);
        break;
    case Mode::Interp:
        r.t0 = refine_start(x, pre, os, tau);
        r.syms = sample_fixed(x, r.t0, os, N);
        break;
    case Mode::Gardner:
        r.t0 = refine_start(x, pre, os, tau);
        r.syms = sample_gardner(x, r.t0, os, N, bw, zeta, &r.drift, (int)pre.size());
        break;
    case Mode::Oerder: {
        double off = oerder_meyr_offset(x, os, tau, N);
        // The square-law estimate is ambiguous by whole symbols; ACQ already put
        // us within half a sample, so keep the candidate nearest tau.
        r.t0 = tau + off;
        r.syms = sample_fixed(x, r.t0, os, N);
        break;
    }
    }
    return r;
}

}  // namespace timing

#endif
