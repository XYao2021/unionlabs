// preamble_eq.hpp: preamble-trained channel equalisers for the single-carrier RX.
//
// Runs after CFO, phase and gain correction, on the aligned burst [preamble | data]
// at 1 sample/symbol. Every mode starts from a least-squares solution trained on
// the known preamble, so nothing has to converge from zero. That is why the old
// LMS/RLS/DFE in channel_estimation.hpp diverged on hardware. --eq_type selects:
//
//   ls  : linear FIR (--eq_taps, centred), LS/MMSE-trained on the preamble, then
//         frozen. Removes the static ISI from the radios' analog filters, residual
//         timing error and short multipath. Safe for every scheme.
//   lms : ls, then decision-directed NLMS tracking over the data (--eq_mu).
//         Follows slow changes within a burst; the step must be small on dense QAM.
//   dfe : decision-feedback equaliser. LS-trained feed-forward (--eq_taps) plus
//         feedback taps (--eq_fb_taps) that subtract post-cursor ISI from past
//         decisions. This handles a deep or long channel tail better than a linear
//         FIR, at the risk of error propagation. --eq_dd true also adapts it by NLMS.
//
// Training: n runs over the preamble indices whose whole regressor lies inside
// the preamble. Solves (A^H A + lambda I) w = A^H d.
#ifndef PREAMBLE_EQ_HPP
#define PREAMBLE_EQ_HPP

#include <algorithm>
#include <complex>
#include <cmath>
#include <string>
#include <vector>

namespace peq {

using cf  = std::complex<float>;
using cd  = std::complex<double>;

enum class Mode { None, LS, LMS, DFE };

inline bool parse_mode(std::string s, Mode& m, bool* was_alias = nullptr)
{
    std::transform(s.begin(), s.end(), s.begin(), ::tolower);
    if (was_alias) *was_alias = false;
    if (s == "none" || s == "off" || s.empty()) { m = Mode::None; return true; }
    if (s == "ls"   || s == "mmse" || s == "zf") { m = Mode::LS;  return true; }
    if (s == "lms"  || s == "nlms")              { m = Mode::LMS; return true; }
    if (s == "dfe")                              { m = Mode::DFE; return true; }
    if (s == "rls") { m = Mode::LS; if (was_alias) *was_alias = true; return true; }
    return false;
}

inline const char* mode_name(Mode m)
{
    switch (m) { case Mode::None: return "none"; case Mode::LS: return "ls";
                 case Mode::LMS: return "lms"; case Mode::DFE: return "dfe"; }
    return "?";
}

// Solve (A^H A + lam I) z = A^H d by Gaussian elimination with partial pivoting.
inline std::vector<cd> solve_ls(const std::vector<std::vector<cd>>& A, const std::vector<cd>& d,
                                double lam_rel = 1e-3)
{
    const size_t M = A.empty() ? 0 : A[0].size();
    std::vector<std::vector<cd>> R(M, std::vector<cd>(M + 1, cd(0, 0)));
    for (size_t r = 0; r < A.size(); ++r)
        for (size_t i = 0; i < M; ++i) {
            const cd ai = std::conj(A[r][i]);
            for (size_t j = 0; j < M; ++j) R[i][j] += ai * A[r][j];
            R[i][M] += ai * d[r];
        }
    double tr = 0;
    for (size_t i = 0; i < M; ++i) tr += R[i][i].real();
    const double lam = lam_rel * (M ? tr / M : 0) + 1e-12;
    for (size_t i = 0; i < M; ++i) R[i][i] += lam;
    for (size_t c = 0; c < M; ++c) {
        size_t p = c;
        for (size_t r = c + 1; r < M; ++r) if (std::abs(R[r][c]) > std::abs(R[p][c])) p = r;
        std::swap(R[c], R[p]);
        if (std::abs(R[c][c]) < 1e-18) continue;
        for (size_t r = 0; r < M; ++r) {
            if (r == c) continue;
            const cd f = R[r][c] / R[c][c];
            if (f == cd(0, 0)) continue;
            for (size_t j = c; j <= M; ++j) R[r][j] -= f * R[c][j];
        }
    }
    std::vector<cd> z(M);
    for (size_t i = 0; i < M; ++i) z[i] = std::abs(R[i][i]) > 1e-18 ? R[i][M] / R[i][i] : cd(0, 0);
    return z;
}

class Equalizer {
public:
    Equalizer(Mode mode, int ff_taps, int fb_taps, float mu, bool dd,
              const std::vector<cf>& constellation)
        : mode_(mode), L_(std::max(1, ff_taps | 1)),   // odd, so there is a centre tap
          B_(mode == Mode::DFE ? std::max(0, fb_taps) : 0),
          mu_(mu), dd_(mode == Mode::LMS || (mode == Mode::DFE && dd)), con_(constellation) {}

    cf slice(cf y) const
    {
        cf best = y; float bd = 1e30f;
        for (const auto& c : con_) { const float d = std::norm(y - c); if (d < bd) { bd = d; best = c; } }
        return best;
    }

    // Equalise the whole burst; burst[0..P-1] is the known preamble `pre`.
    std::vector<cf> run(const std::vector<cf>& x, const std::vector<cf>& pre)
    {
        const int P = static_cast<int>(std::min(pre.size(), x.size()));
        auto xin = [&](long i) -> cd { return (i >= 0 && i < (long)x.size()) ? cd(x[i]) : cd(0, 0); };

        // ---- train on the preamble, for every decision delay D; keep the best ----
        // y[n] = sum_i w_i x[n+D-i] - sum_j b_j p[n-j]. A centred D suits a
        // symmetric channel; a minimum-phase multipath channel wants a small D
        // (more taps on past samples). Trying all L delays costs L small solves.
        double best_mse = 1e300; std::vector<cd> best_z; int best_D = (L_ - 1) / 2, best_rows = 0;
        for (int D = 0; D < L_; ++D) {
            std::vector<std::vector<cd>> A; std::vector<cd> d;
            for (int n = std::max(L_ - 1 - D, B_); n <= P - 1 - D; ++n) {
                std::vector<cd> row; row.reserve(L_ + B_);
                for (int i = 0; i < L_; ++i) row.push_back(xin((long)n + D - i));
                for (int j = 1; j <= B_; ++j) row.push_back(-cd(pre[n - j]));
                A.push_back(std::move(row)); d.push_back(cd(pre[n]));
            }
            if ((int)A.size() < 2 * (L_ + B_)) continue;     // too few equations
            auto z = solve_ls(A, d);
            double mse = 0;
            for (size_t r = 0; r < A.size(); ++r) {
                cd y(0, 0);
                for (size_t i = 0; i < z.size(); ++i) y += z[i] * A[r][i];
                mse += std::norm(y - d[r]);
            }
            mse /= A.size();
            if (mse < best_mse) { best_mse = mse; best_z = z; best_D = D; best_rows = (int)A.size(); }
        }
        trained_rows_ = best_rows;
        if (best_z.empty()) {                    // too little training: pass through
            w_.assign(L_, cd(0, 0)); w_[(L_ - 1) / 2] = 1; b_.assign(B_, cd(0, 0));
            return x;
        }
        const int D = best_D;
        delay_ = D;
        w_.assign(best_z.begin(), best_z.begin() + L_);
        b_.assign(best_z.begin() + L_, best_z.end());
        train_mse_ = best_mse;

        // ---- apply ----
        std::vector<cf> out(x.size());
        std::vector<cd> past(B_, cd(0, 0));          // past decisions, newest first
        for (long n = 0; n < (long)x.size(); ++n) {
            cd y(0, 0); double nx = 0;
            for (int i = 0; i < L_; ++i) { const cd v = xin(n + D - i); y += w_[i] * v; nx += std::norm(v); }
            for (int j = 0; j < B_; ++j) { y -= b_[j] * past[j]; nx += std::norm(past[j]); }
            const bool known = n < P;
            const cd dec = known ? cd(pre[n]) : cd(slice(cf((float)y.real(), (float)y.imag())));
            if (dd_ && !known && mu_ > 0) {             // NLMS on the decision error
                const cd e = dec - y;
                const double g = mu_ / (nx + 1e-9);
                for (int i = 0; i < L_; ++i) w_[i] += g * e * std::conj(xin(n + D - i));
                for (int j = 0; j < B_; ++j) b_[j] -= g * e * std::conj(past[j]);
            }
            if (B_ > 0) { for (int j = B_ - 1; j > 0; --j) past[j] = past[j - 1]; past[0] = dec; }
            out[n] = cf((float)y.real(), (float)y.imag());
        }
        return out;
    }

    double train_mse() const { return train_mse_; }
    int    trained_rows() const { return trained_rows_; }
    const std::vector<cd>& ff() const { return w_; }
    const std::vector<cd>& fb() const { return b_; }
    int delay() const { return delay_; }
    int ff_taps() const { return L_; }
    int fb_taps() const { return B_; }

private:
    Mode mode_;
    int  L_, B_;
    float mu_;
    bool dd_;
    std::vector<cf> con_;
    std::vector<cd> w_, b_;
    double train_mse_ = 0;
    int trained_rows_ = 0;
    int delay_ = 0;
};

}  // namespace peq

#endif
