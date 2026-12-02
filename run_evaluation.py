#!/usr/bin/env python3
"""
run_evaluation.py - reproducible evaluation for the BPEALB ensemble paper.

Every number in the paper is produced here from the raw logs in data/raw/.
Nothing is hard coded except the experiment configuration constants below.

Inputs (data/raw/, see data/README.md for provenance):
  <stack>_ue_results_50.csv   incremental 50-UE scaling logs (3 srsRAN versions)
  accum_ramp_per_ue_count.csv zero-UE baseline and 9-38 UE accumulation run (package power)
  master_accumulation.csv     measured K=1 migrations gNB1 -> gNB2 (UE 50..60)
  handover_events.csv         timeline of one cold-start migration

Outputs:
  fig_*.png, generated/results.tex (macros), generated/tab_*.tex, data/results/*.csv
"""
import json
import math
import pathlib
import time
import warnings

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.ensemble import GradientBoostingRegressor, RandomForestRegressor
from sklearn.isotonic import IsotonicRegression
from sklearn.model_selection import KFold
from sklearn.linear_model import Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import PolynomialFeatures

warnings.filterwarnings("ignore")
ROOT = pathlib.Path(__file__).resolve().parent
RAW, RES, GEN = ROOT / "data/raw", ROOT / "data/results", ROOT / "generated"
for p in (RES, GEN):
    p.mkdir(parents=True, exist_ok=True)

# ----------------------------------------------------------------------------
# Experiment configuration (design parameters, not measurements)
# ----------------------------------------------------------------------------
R_TARGET = 10.0            # Mbps, offered rate used for the SLA probe
R_SLA = 0.95 * R_TARGET    # Mbps, per cell mean / per UE SLA threshold
T_MAX = 30.0               # ms, latency normaliser of Eq. (5)
SLA_Q = 0.90               # required predicted share of UEs meeting the SLA, constraint (c3)
CPU_MAX = 80.0             # % busy, CPU headroom limit of the target cell
W_PWR = 0.5                # benefit weights of Eq. (9), w_tput = 1 - w_pwr
PAC_WIN = 5                # moving average window (UE counts) of the PAC-ORAN style thresholds
K_GRID = (5, 10, 15, 20)   # multi scale BPEALB batch sizes (plus the sizing rule)
K_3GPP = 2                 # 3GPP incremental batch
N_FOLDS = 10               # blocked cross validation folds

STACKS = {
    "v22_10": ("srsRAN v22.10", "VA", "#1f77b4"),
    "v23_11": ("srsRAN v23.11", "VB", "#2ca02c"),
    "v25_10": ("srsRAN v25.10", "VC", "#d62728"),
}
MAIN = "v25_10"
OFFERED = list(range(1, 11)) + list(range(15, 51, 5))

plt.rcParams.update({"font.size": 8, "axes.titlesize": 8.5, "axes.labelsize": 8,
                     "legend.fontsize": 7, "xtick.labelsize": 7.5,
                     "ytick.labelsize": 7.5, "axes.grid": True,
                     "grid.alpha": 0.3, "figure.dpi": 100})

MACROS = {}


_DIG = str.maketrans("0123456789", "ZABCDEFGHI")   # LaTeX macro names are letters only


def M(name, value, fmt="{:.2f}"):
    name = name.translate(_DIG)
    assert name not in MACROS, name
    MACROS[name] = fmt.format(value) if not isinstance(value, str) else value


# ----------------------------------------------------------------------------
# Raw data
# ----------------------------------------------------------------------------
class Stack:
    def __init__(self, key):
        self.key = key
        self.label, self.tag, self.color = STACKS[key]
        d = pd.read_csv(RAW / f"{key}_ue_results_50.csv")
        d = d[d.attach_ok == "OK"].sort_values("n_attached").reset_index(drop=True)
        self.df = d
        self.n = d.n_attached.to_numpy()
        self.N = int(self.n.max())
        assert np.array_equal(self.n, np.arange(1, self.N + 1)), key
        self.rate = d.dl_10m_mbps.to_numpy(float)
        self.lat = d.ping_avg_ms.to_numpy(float)
        self.pwr = d.gnb_rapl_total_w.to_numpy(float)
        self.busy = d.gnb_ts_busy_pct.to_numpy(float)
        self.snr = d.phy_dl_snr_avg.to_numpy(float)
        self.targets = {"rate": self.rate, "lat": self.lat,
                        "pwr": self.pwr, "busy": self.busy}
        self.oracle = Curves.from_isotonic(self)
        self.eps = self.rate - self.oracle.r[self.n - 1]   # per UE residual
        self.sigma = float(self.eps.std(ddof=1))
        self.oracle.sigma = self.sigma
        self.d = d
        self.pac_rule()

    def pac_rule(self, win=None, apply=True):
        """PAC-ORAN style core parking evaluated on the raw logs (see Section III-C).
        Reference state: the heaviest load that still meets the SLA (c3) and the CPU limit.
        Thresholds th1 (CPU load), th2 (IRQ rate) and th3 (IPC) are moving averages over the
        PAC_WIN UE counts up to that reference. Cores are parked until the awake cores reach
        the reference per core load, u = max(load/th1, irq/th2); IPC above th3 is the
        contention gate. Power of the consolidated cell: p_sb + u (p_ref - p_sb)."""
        d = self.d
        win = PAC_WIN if win is None else win
        n, C = self.n, self.oracle
        iso = lambda y, inc: IsotonicRegression(increasing=inc).fit(n, y).predict(n)
        irq_i = iso(d.gnb_ts_irq.to_numpy(float), True)
        ipc_i = iso(d.gnb_ts_ipc.to_numpy(float), False)
        okm = np.array([C.ok(int(m)) >= SLA_Q and C.b[m - 1] <= CPU_MAX for m in n])
        self.ref = int(n[okm].max())
        ref = int(n[okm].max())
        sl = slice(max(0, ref - win), ref)
        th1 = min(float(C.b[sl].mean()), CPU_MAX)
        th2 = float(irq_i[sl].mean())
        th3 = float(ipc_i[sl].mean())
        p_ref = float(C.p[sl].mean())

        def sav(b, q, ip, p):
            u = np.maximum(b / th1, q / th2)
            gate = (u < 1.0) & (ip >= th3)
            after = C.p_sb + np.minimum(u, 1.0) * (p_ref - C.p_sb)
            return np.where(gate, np.clip(p - after, 0.0, None), 0.0)

        curve = sav(C.b, irq_i, ipc_i, C.p)
        raw = sav(self.busy, d.gnb_ts_irq.to_numpy(float), d.gnb_ts_ipc.to_numpy(float), self.pwr)
        if not apply:
            return curve
        self.ref, self.th1, self.th2, self.th3, self.p_ref = ref, th1, th2, th3, p_ref
        C.s = curve
        self.targets["sav"] = raw
        return curve


class Curves:
    """Response of one cell as a function of the number of attached UEs m."""

    def __init__(self, r, t, p, b, sigma=0.0, s=None):
        self.r, self.t, self.p, self.b = map(np.asarray, (r, t, p, b))
        # predicted CPU saving (W) of the PAC-ORAN style mode as a function of m
        self.s = np.zeros_like(self.p, float) if s is None else np.clip(np.asarray(s, float), 0, None)
        self.sigma = sigma          # per UE spread of the delivered rate around the cell mean
        # Idle (standby) floor of a powered on host with no UE: approximated by the
        # power with one attached UE (an idle UE adds only ~0.27 W, see data/README.md)
        self.p_sb = float(self.p[0])

    @classmethod
    def from_isotonic(cls, st):
        x = st.n
        fit = lambda y, inc: IsotonicRegression(increasing=inc).fit(x, y).predict(x)
        return cls(fit(st.rate, False), fit(st.lat, True),
                   fit(st.pwr, True), fit(st.busy, True))

    def rate(self, m):
        return R_TARGET if m <= 0 else float(self.r[m - 1])

    def lat(self, m):
        return 0.0 if m <= 0 else float(self.t[m - 1])

    def pwr(self, m):
        """Host power with m UEs. An empty host that is powered on draws the idle floor."""
        return self.p_sb if m <= 0 else float(self.p[m - 1])

    def ok(self, m):
        """Predicted share of UEs at or above the SLA rate in a cell of m UEs."""
        if m <= 0:
            return 1.0
        if self.sigma <= 0:
            return 1.0 if self.rate(m) >= R_SLA else 0.0
        return 0.5 * (1 + math.erf((self.rate(m) - R_SLA) / (self.sigma * math.sqrt(2))))

    def mode_ok(self, m):
        """CPU saving mode is allowed on a cell with m UEs when the SLA headroom (c3) holds.
        The load limit is built into the saving: the rule never loads awake cores above the
        reference load (see Stack.pac_rule)."""
        return m >= 1 and self.ok(m) >= SLA_Q

    def saving(self, m):
        """Predicted CPU power saving (W) of the mode on a cell with m UEs."""
        return float(self.s[m - 1]) if self.mode_ok(m) else 0.0

    def cell_pwr(self, m, mode):
        """Host power with the CPU saving mode applied where it is allowed."""
        p = self.pwr(m)
        return p - self.saving(m) if mode else p

    def busy(self, m):
        return 0.0 if m <= 0 else float(self.b[m - 1])


# ----------------------------------------------------------------------------
# Ensemble predictor
# ----------------------------------------------------------------------------
def make_models():
    return {
        "Ridge (poly-3)": make_pipeline(PolynomialFeatures(3), Ridge(alpha=1e-3)),
        "Random Forest": RandomForestRegressor(n_estimators=200, min_samples_leaf=2,
                                               random_state=0),
        "Gradient Boosting": GradientBoostingRegressor(n_estimators=150, max_depth=2,
                                                       learning_rate=0.05, random_state=0),
    }


# Ensemble members per target. The ensemble is the plain mean of its members. The CPU saving
# is clipped at zero and gated (it is exactly zero at the lightest and the heaviest loads,
# Section III-C), which a global cubic cannot represent: its blocked-CV R^2 on this target is
# 0.07, and a mean that includes it (0.51) falls below both tree models (0.61, 0.63). Ridge
# is therefore reported for this target but is not a member of its ensemble. Non-negative
# stacking was also tried on all targets: with Ridge excluded it adds nothing for the saving
# (0.63 either way) and it changes the controller decisions, so the plain mean is kept.
RIDGE = "Ridge (poly-3)"
NOT_MEMBER = {"sav": {RIDGE}}


def fit_predict(xtr, ytr, xte, target=None):
    out = {}
    for name, mdl in make_models().items():
        mdl.fit(xtr, ytr)
        out[name] = mdl.predict(xte)
    members = [k for k in out if k not in NOT_MEMBER.get(target, ())]
    out["Ensemble"] = np.mean([out[k] for k in members], axis=0)
    out["Mean of all three"] = np.mean([out[k] for k in make_models()], axis=0)
    return out


X = lambda n: (np.asarray(n, float) / 50.0).reshape(-1, 1)
TKEYS = ["rate", "lat", "pwr", "busy", "sav"]
TNAMES = {"rate": "Rate (Mbps)", "lat": "Latency (ms)",
          "pwr": "Power (W)", "busy": "CPU busy (\\%)", "sav": "CPU saving (W)"}
MODELS = ["Ridge (poly-3)", "Random Forest", "Gradient Boosting", "Ensemble"]
MODELS_ALL = MODELS + ["Mean of all three"]     # the last one is an ablation, CSV only


def blocked_oof(st):
    """Out of fold predictions, contiguous blocks of UE counts held out."""
    folds = np.array_split(np.arange(st.N), N_FOLDS)
    oof = {t: {m: np.zeros(st.N) for m in MODELS_ALL} for t in TKEYS}
    for te in folds:
        tr = np.setdiff1d(np.arange(st.N), te)
        for t in TKEYS:
            pr = fit_predict(X(st.n[tr]), st.targets[t][tr], X(st.n[te]), t)
            for m in MODELS_ALL:
                oof[t][m][te] = pr[m]
    return oof


def loso(stacks, held):
    """Leave one stack out: train on the other srsRAN versions, predict the held out one."""
    tr = [s for s in stacks if s.key != held.key]
    xtr = np.concatenate([X(s.n) for s in tr])
    out = {}
    for t in TKEYS:
        ytr = np.concatenate([s.targets[t] for s in tr])
        out[t] = fit_predict(xtr, ytr, X(held.n), t)
    return out


def metrics(y, p):
    return (mean_absolute_error(y, p), math.sqrt(mean_squared_error(y, p)), r2_score(y, p))


# ----------------------------------------------------------------------------
# BPEALB scoring (Eq. 4-7) and candidate generation
# ----------------------------------------------------------------------------
def cv(x):
    m = x.mean()
    return x.std(ddof=1) / m if m > 0 else 1e-3


def bpealb_scores(R, T, P):
    d = np.maximum(0.0, (R_TARGET - R) / R_TARGET)
    a = np.minimum(1.0, T / T_MAX)
    p = P / P.max()
    c = np.array([cv(d), cv(a), cv(p)])
    w = c / c.sum()
    return w[0] * d + w[1] * a + w[2] * p, d, a, p, w


def rank_bpealb(st, N1):
    S, d, a, p, w = bpealb_scores(st.rate[:N1], st.lat[:N1], st.pwr[:N1])
    return np.argsort(-S, kind="stable"), S, d, a, p, w


def rank_3gpp(st, N1):
    """3GPP MLB is radio threshold driven. RSRP and CQI are constant in the
    ZeroMQ setup, so the only varying radio metric (DL SNR) ranks the UEs."""
    return np.argsort(st.snr[:N1], kind="stable")


def sizing_rule(st, C, N1, N2):
    """Constraint driven batch size.
    K0 = ceil(P2idle / s) is the energy break even (cold target only): the batch
    that would repay the cold start if power savings were s W per migrated UE.
    K_sla is the smallest K whose predicted cells satisfy (c1)-(c3)."""
    lo = max(1, N1 - 14)
    xs = np.arange(lo, N1 + 1)
    s = max(float(np.polyfit(xs, [C.pwr(int(m)) for m in xs], 1)[0]), 0.0)
    p2 = C.pwr(1) if N2 == 0 else 0.0
    k0 = math.ceil(p2 / s) if (p2 > 0 and s > 0.05) else 0
    nv = int((st.rate[:N1] < R_SLA).sum())
    cap = len(C.r)
    k_sla = 0
    for k in range(1, N1):
        if N2 + k > cap:
            break
        e = evaluate(C, N1, N2, dict(K=k))
        if e["c1"] and e["c2"] and e["c3"]:
            k_sla = k
            break
    return k_sla, k0, s, nv


def candidates(st, C, N1, N2):
    k_rule, k0, s, nv = sizing_rule(st, C, N1, N2)
    cap = len(C.r)
    ks = sorted({k for k in (*K_GRID, k_rule) if 1 <= k < N1 and k != K_3GPP
                 and N2 + k <= cap})
    order_b = rank_bpealb(st, N1)[0]
    order_3 = rank_3gpp(st, N1)
    cands = [dict(name="A0", kind="none", K=0, ue=np.array([], int))]
    # consolidation: move every UE of an active target back and switch the target off
    if N2 > 0 and N1 + N2 <= cap:
        cands.append(dict(name="Consolidate", kind="consol", K=N2, ue=np.array([], int)))
    if N1 > K_3GPP and N2 + K_3GPP <= cap:
        cands.append(dict(name="3GPP", kind="3gpp", K=K_3GPP, ue=order_3[:K_3GPP]))
    for k in ks:
        cands.append(dict(name=f"BPEALB-{k}", kind="bpealb", K=k, ue=order_b[:k]))
    return cands, dict(k_rule=k_rule, k0=k0, s=s, nv=nv)


def sys_power(C, m1, m2, standby, mode):
    """System power of source and target. An empty target draws its idle floor when it is
    on standby and nothing when it is switched off."""
    p1 = C.cell_pwr(m1, mode) if m1 > 0 else C.p_sb
    if m2 > 0:
        p2 = C.cell_pwr(m2, mode)
    else:
        p2 = C.p_sb if standby else 0.0
    return p1 + p2


def evaluate(C, N1, N2, cand, standby=True, mode=False):
    """Predicted outcome of an action using response curves C. The reference power is the
    current state without the CPU saving mode; the action may switch the CPU mode on."""
    K = cand["K"]
    m1, m2 = N1 - K, N2 + K
    if cand.get("kind") == "consol":
        m1, m2, standby_a = N1 + N2, 0, False      # target switched off after consolidation
    else:
        standby_a = standby
    cells = [m1, m2] if m2 > 0 else [m1]
    p_b = sys_power(C, N1, N2, standby, False)
    p_a = sys_power(C, m1, m2, standby_a, mode)
    tot = N1 + N2

    def mean_capped(a1, a2, r1, r2):
        return (a1 * min(r1, R_TARGET) + (a2 * min(r2, R_TARGET) if a2 > 0 else 0)) / tot

    rb = mean_capped(N1, N2, C.rate(N1), C.rate(N2))
    ra = mean_capped(m1, m2, C.rate(m1), C.rate(m2))
    ok_c1 = C.busy(m1) <= CPU_MAX and C.busy(m2) <= CPU_MAX
    ok_c2 = m1 >= 1
    # (c3) predicted share of UEs above the SLA in every active cell (normal spread sigma)
    ok_c3 = all(C.ok(m) >= SLA_Q for m in cells)
    dp, dr = p_b - p_a, ra - rb
    return dict(dP=dp, dR=dr, p_before=p_b, p_after=p_a, c1=ok_c1, c2=ok_c2, c3=ok_c3,
                dPn=dp / p_b if p_b > 0 else 0.0, dRn=dr / R_TARGET)


def select(st, C, N1, N2, w_pwr=W_PWR, standby=True, mode=True):
    cands, info = candidates(st, C, N1, N2)
    for c in cands:
        c.update(evaluate(C, N1, N2, c, standby, mode))
        c["B"] = w_pwr * c["dPn"] + (1 - w_pwr) * c["dRn"]
        c["feasible"] = c["c1"] and c["c2"] and c["c3"]
    # monitoring branch: SLA recovery when a cell mean violates the SLA, otherwise the
    # energy branch (A0 with the CPU saving mode, or consolidation of an active target)
    triggered = C.rate(N1) < R_SLA or (N2 > 0 and C.rate(N2) < R_SLA)
    info["triggered"] = triggered
    pool = [c for c in cands if (c["kind"] != "consol") == triggered or c["kind"] == "none"]
    feas = [c for c in pool if c["feasible"]]
    # abstain when no candidate satisfies the constraints
    best = max(feas, key=lambda c: (c["B"], -c["K"])) if feas else cands[0]
    if not triggered and best["kind"] == "none":
        best = cands[0]
    return best, cands, info


def outcome(st, N1, N2, cand, standby=True, mode=False):
    """mode: apply the CPU saving mode where it is allowed."""
    C = st.oracle
    K = cand["K"]
    if cand.get("kind") == "consol":
        tot = N1 + N2
        rates = C.rate(tot) + st.eps[np.arange(tot) % st.N]
        return dict(rate=rates.mean(), sla=(rates >= R_SLA).mean() * 100,
                    lat=C.lat(tot), p=sys_power(C, tot, 0, False, mode))
    mig = set(cand["ue"].tolist())
    stay = [j for j in range(N1) if j not in mig]
    rates = [C.rate(N1 - K) + st.eps[j] for j in stay]
    rates += [C.rate(N2 + K) + st.eps[j] for j in mig]
    rates += [C.rate(N2 + K if K else N2)] * N2
    rates = np.array(rates)
    lat = [C.lat(N1 - K)] * len(stay) + [C.lat(N2 + K)] * (K + N2)
    return dict(rate=rates.mean(), sla=(rates >= R_SLA).mean() * 100,
                lat=float(np.mean(lat)), p=sys_power(C, N1 - K, N2 + K, standby, mode))


# ----------------------------------------------------------------------------
# Main
# ----------------------------------------------------------------------------
def main():
    S = {k: Stack(k) for k in STACKS}
    stacks = list(S.values())
    main_st = S[MAIN]

    # ---- 1. measured scaling facts ----------------------------------------
    rows = []
    for st in stacks:
        t = st.tag
        d = st.df
        offered_mean = {r: d[f"dl_{r}m_mbps"].mean() for r in OFFERED}
        knee = max([r for r in OFFERED if offered_mean[r] >= 0.95 * r] or [0])
        plateau = np.mean([offered_mean[r] for r in OFFERED if r >= 30])
        M(f"nUE{t}", st.N, "{:d}")
        M(f"kneeRate{t}", knee, "{:d}")
        M(f"plateau{t}", plateau, "{:.1f}")
        for r in (1, 5, 10, 15, 20, 50):
            M(f"meanDl{r}{t}", offered_mean[r], "{:.2f}")
        M(f"rateTen{t}", st.rate.mean(), "{:.2f}")
        M(f"rateAtN{t}", st.rate[-1], "{:.2f}")
        M(f"violRows{t}", int((st.rate < R_SLA).sum()), "{:d}")
        first = int(st.n[st.rate < R_SLA][0]) if (st.rate < R_SLA).any() else 0
        M(f"firstViol{t}", first, "{:d}")
        late = int(((st.rate < R_SLA) & (st.n > 35)).sum())
        M(f"lateViol{t}", late, "{:d}")
        M(f"pOne{t}", st.pwr[0], "{:.1f}")
        M(f"pFourteen{t}", st.pwr[13], "{:.1f}")
        M(f"pN{t}", st.pwr[-1], "{:.1f}")
        M(f"slopeLo{t}", np.polyfit(st.n[:14], st.pwr[:14], 1)[0], "{:.2f}")
        M(f"slopeHi{t}", np.polyfit(st.n[14:], st.pwr[14:], 1)[0], "{:.2f}")
        M(f"latLo{t}", st.lat[:14].mean(), "{:.1f}")
        M(f"latMid{t}", st.lat[14:30].mean(), "{:.1f}")
        M(f"latHi{t}", st.lat[30:].mean(), "{:.1f}")
        M(f"busyN{t}", st.busy[-1], "{:.0f}")
        M(f"busyHalf{t}", st.oracle.busy(25), "{:.0f}")
        M(f"snrSd{t}", st.snr.std(), "{:.2f}")
        rows.append(dict(stack=st.label, N=st.N, rate_mean=st.rate.mean(),
                         rate_at_N=st.rate[-1], viol=int((st.rate < R_SLA).sum()),
                         p1=st.pwr[0], pN=st.pwr[-1], knee=knee, plateau=plateau))
    pd.DataFrame(rows).to_csv(RES / "scaling_summary.csv", index=False)
    M("rsrpConst", float(main_st.df.phy_rsrp_avg.iloc[0]), "{:.0f}")
    M("cqiConst", float(main_st.df.ran_cqi.max()), "{:.0f}")
    M("prbSrsZero", float(main_st.df.ran_dl_prb.abs().max()), "{:.0f}")

    # ---- 2. measured K=1 migration experiments ----------------------------
    ma = pd.read_csv(RAW / "master_accumulation.csv")
    ev = {}
    for ue, g in ma.groupby("ue_id"):
        g = g.set_index("event_type")
        ev[ue] = dict(
            p1_before=g.loc["attach_gnb1", "gnb_total_watts"],
            p1_after=g.loc["post_lb_gnb1", "gnb_total_watts"],
            p2=g.loc["attach_gnb2", "gnb_total_watts"],
            detach_s=g.loc["post_lb_gnb1", "ho_total_ms"] / 1e3,
            reattach_s=g.loc["attach_gnb2", "ho_total_ms"] / 1e3)
    E = pd.DataFrame(ev).T
    E["saving"] = E.p1_before - E.p1_after
    E["net"] = E.p1_after + E.p2 - E.p1_before
    E.to_csv(RES / "k1_migrations.csv")
    M("kOneCount", len(E), "{:d}")
    M("kOneP1", E.p1_before.mean(), "{:.1f}")
    M("kOneSave", E.saving.mean(), "{:.2f}")
    M("kOneSaveSd", E.saving.std(), "{:.2f}")
    M("kOneTwoPwr", E.p2.mean(), "{:.2f}")
    M("kOneTwoSd", E.p2.std(), "{:.2f}")
    M("kOneNet", E.net.mean(), "{:.1f}")
    M("kOneNetMin", E.net.min(), "{:.1f}")
    M("kOneNetMax", E.net.max(), "{:.1f}")
    M("kOneDetach", E.detach_s.mean(), "{:.1f}")
    M("kOneReattach", E.reattach_s.mean(), "{:.0f}")
    M("kOneReattachSd", E.reattach_s.std(), "{:.1f}")
    M("kOneTotal", (E.detach_s + E.reattach_s).mean(), "{:.0f}")
    k0_lb = math.ceil(E.p2.mean() / E.saving.mean())
    M("kZeroLB", k0_lb, "{:d}")
    he = pd.read_csv(RAW / "handover_events.csv")
    M("coldTotalS", he.delta_ms.max() / 1e3, "{:.0f}")
    M("coldTwoPwr", he[he.gnb == "gnb2"].gnb_total_watts.iloc[0], "{:.1f}")
    # zero UE baseline (package power only) from the accumulation run
    ac = pd.read_csv(RAW / "accum_ramp_per_ue_count.csv")
    base0 = float(ac[ac.source == "measured_baseline"].rapl_pkg0_w_mean.iloc[0])
    loaded = ac[(ac.source == "measured") & (ac.ue_count >= 15)].rapl_pkg0_w_mean.mean()
    low = ac[(ac.source == "measured") & (ac.ue_count <= 12)]
    M("accZeroW", base0, "{:.1f}")
    M("accLoadW", loaded, "{:.1f}")
    M("accIdleShare", 100 * base0 / loaded, "{:.0f}")
    M("accUeW", float((low.rapl_pkg0_w_mean.mean() - base0) / low.ue_count.mean()), "{:.1f}")

    mk1 = main_st.oracle.pwr(49) + main_st.oracle.pwr(1) - main_st.oracle.pwr(50)
    M("modelKOneNet", mk1, "{:.1f}")
    M("modelTwoOne", main_st.oracle.pwr(1), "{:.1f}")

    # ---- 3. predictors: blocked CV and leave one stack out -----------------
    oof = {st.key: blocked_oof(st) for st in stacks}
    lo = {st.key: loso(stacks, st) for st in stacks}
    acc = []
    for t in TKEYS:
        ys = np.concatenate([st.targets[t] for st in stacks])
        for m in MODELS_ALL:
            ps = np.concatenate([oof[st.key][t][m] for st in stacks])
            mae, rmse, _ = metrics(ys, ps)
            r2 = np.mean([r2_score(st.targets[t], oof[st.key][t][m]) for st in stacks])
            r2_lo = np.mean([r2_score(st.targets[t], lo[st.key][t][m]) for st in stacks])
            acc.append(dict(target=t, model=m, mae=mae, rmse=rmse, r2=r2, r2_loso=r2_lo,
                            mae_pct_mean=100 * mae / ys.mean(),
                            mae_pct_range=100 * mae / (ys.max() - ys.min())))
    A = pd.DataFrame(acc)
    A.to_csv(RES / "predictor_accuracy.csv", index=False)
    tt_ = {"rate": "Rate", "lat": "Lat", "pwr": "Pwr", "busy": "Busy", "sav": "Sav"}
    for t in TKEYS:
        e = A[(A.target == t) & (A.model == "Ensemble")].iloc[0]
        tt = tt_[t]
        M(f"ensR{tt}", e.r2, "{:.3f}")
        M(f"ensMae{tt}", e.mae, "{:.2f}")
        M(f"ensMaePct{tt}", e.mae_pct_mean, "{:.1f}")
        M(f"ensMaeRng{tt}", e.mae_pct_range, "{:.1f}")
        M(f"tgtMean{tt}", np.mean(np.concatenate([st.targets[t] for st in stacks])), "{:.1f}")
        M(f"ensLoso{tt}", e.r2_loso, "{:.2f}")
    # Diagnostics for "LOSO above blocked CV": (i) share of the blocked-CV squared error that
    # falls in the first held out block (UE counts 1 to 5, where power and saving jump from the
    # idle floor), (ii) the same ensemble under shuffled folds, which interpolate, and (iii) how
    # closely the raw curve of one version predicts another version at the same UE count.
    blocks = np.array_split(np.arange(stacks[0].N), N_FOLDS)
    first, last3 = blocks[0], np.concatenate(blocks[-3:])      # UE 1 to 5 and UE 36 to 50
    diag = []
    for t in TKEYS:
        sh, sl, rr, xv = [], [], [], []
        for st in stacks:
            e2 = (st.targets[t] - oof[st.key][t]["Ensemble"]) ** 2
            sh.append(e2[first].sum() / e2.sum())
            sl.append(e2[last3].sum() / e2.sum())
            p = np.zeros(st.N)
            for tr, te in KFold(N_FOLDS, shuffle=True, random_state=0).split(st.n):
                p[te] = fit_predict(X(st.n[tr]), st.targets[t][tr], X(st.n[te]), t)["Ensemble"]
            rr.append(r2_score(st.targets[t], p))
            xv += [r2_score(st.targets[t], o.targets[t]) for o in stacks if o is not st]
        rest = np.arange(len(first), stacks[0].N)       # UE 6 to 50: every UE count has training data below it
        ex = {m: np.mean([r2_score(st.targets[t][rest], oof[st.key][t][m][rest]) for st in stacks])
              for m in ("Ensemble", RIDGE)}
        diag.append(dict(target=t, first_block_err_share=np.mean(sh), last3_blocks_err_share=np.mean(sl),
                         r2_shuffled_cv=np.mean(rr), r2_cross_version_raw=np.mean(xv),
                         r2_excl_first_block_ensemble=ex["Ensemble"], r2_excl_first_block_ridge=ex[RIDGE]))
        M(f"exclEns{tt_[t]}", ex["Ensemble"], "{:.2f}")
        M(f"exclRidge{tt_[t]}", ex[RIDGE], "{:.2f}")
        M(f"firstErr{tt_[t]}", 100 * np.mean(sh), "{:.0f}")
        M(f"lastErr{tt_[t]}", 100 * np.mean(sl), "{:.0f}")
        M(f"shufR{tt_[t]}", np.mean(rr), "{:.2f}")
        M(f"xverR{tt_[t]}", np.mean(xv), "{:.2f}")
    pd.DataFrame(diag).to_csv(RES / "cv_diagnostics.csv", index=False)
    # noise ceiling of the rate: in-sample R^2 of the isotonic curve against the raw per UE rate
    M("rateNoiseCeil", np.mean([r2_score(st.rate, st.oracle.r[st.n - 1]) for st in stacks]), "{:.2f}")
    M("rateSd", np.mean([st.rate.std(ddof=1) for st in stacks]), "{:.2f}")
    # inference time of one decision cycle (all candidates, both cells, 4 targets)
    fitted = {t: {n: m.fit(X(main_st.n), main_st.targets[t]) for n, m in make_models().items()
                  if n not in NOT_MEMBER.get(t, ())} for t in TKEYS}
    xq = X(np.arange(1, 15))
    reps = 200
    t0 = time.perf_counter()
    for _ in range(reps):
        for t in TKEYS:
            np.mean([fitted[t][n].predict(xq) for n in fitted[t]], axis=0)
    inf_ms = (time.perf_counter() - t0) / reps * 1e3
    M("inferMs", inf_ms, "{:.1f}")
    t0 = time.perf_counter()
    for t in TKEYS:
        for mdl in make_models().values():
            mdl.fit(X(main_st.n), main_st.targets[t])
    M("trainMs", (time.perf_counter() - t0) * 1e3, "{:.0f}")

    # ML curves used by the controller (out of fold, no leakage)
    ml = {st.key: Curves(*[oof[st.key][t]["Ensemble"] for t in TKEYS[:4]], sigma=st.sigma,
                         s=oof[st.key]["sav"]["Ensemble"])
          for st in stacks}

    # ---- 4. BPEALB weights and per UE scores (main stack, N = 50) ---------
    order, Sc, d, a, p, w = rank_bpealb(main_st, main_st.N)
    M("wR", w[0], "{:.2f}")
    M("wT", w[1], "{:.2f}")
    M("wP", w[2], "{:.2f}")
    for st in stacks:
        ww = rank_bpealb(st, st.N)[5]
        M(f"wR{st.tag}", ww[0], "{:.2f}")
        M(f"wT{st.tag}", ww[1], "{:.2f}")
        M(f"wP{st.tag}", ww[2], "{:.2f}")

    # ---- 5. cold target, N UEs on gNB1: K sweep for every stack -----------
    sweep = []
    summary = []
    sel_main = None
    for st in stacks:
        N = st.N
        ordb = rank_bpealb(st, N)[0]
        o3 = rank_3gpp(st, N)
        base = outcome(st, N, 0, dict(K=0, ue=np.array([], int)))
        for K in range(0, N):
            cand = dict(K=K, ue=ordb[:K])
            ev_ = evaluate(st.oracle, N, 0, cand, standby=True, mode=False)
            ev_off = evaluate(st.oracle, N, 0, cand, standby=False, mode=False)
            ev_md = evaluate(st.oracle, N, 0, cand, standby=True, mode=True)
            oc = outcome(st, N, 0, cand)
            sweep.append(dict(stack=st.key, K=K, sla=oc["sla"], rate=oc["rate"],
                              lat=oc["lat"], p=oc["p"], dP=ev_["dP"], dP_off=ev_off["dP"],
                              dP_mode=ev_md["dP"], c3=ev_["c3"], c1=ev_["c1"]))
        best, cands, info = select(st, ml[st.key], N, 0)
        best_o, _, info_o = select(st, st.oracle, N, 0)
        res = {}
        for c in cands:
            oc = outcome(st, N, 0, c)
            res[c["name"]] = {**oc, "K": c["K"],
                              "dP": evaluate(st.oracle, N, 0, c, True, False)["dP"],
                              "dP_off": evaluate(st.oracle, N, 0, c, False, False)["dP"],
                              "dP_mode": evaluate(st.oracle, N, 0, c, True, True)["dP"]}
        t = st.tag
        M(f"unSla{t}", base["sla"], "{:.0f}")
        M(f"unRate{t}", base["rate"], "{:.2f}")
        M(f"gppSla{t}", res["3GPP"]["sla"], "{:.0f}")
        M(f"gppRate{t}", res["3GPP"]["rate"], "{:.2f}")
        M(f"gppDP{t}", -res["3GPP"]["dP"], "{:.1f}")
        M(f"gppDPOff{t}", -res["3GPP"]["dP_off"], "{:.1f}")
        M(f"kRule{t}", info["k_rule"], "{:d}")
        M(f"kZero{t}", info_o["k0"], "{:d}")
        M(f"kRuleOr{t}", info_o["k_rule"], "{:d}")
        M(f"pTwoIdle{t}", st.oracle.pwr(1), "{:.1f}")
        M(f"kBreak{t}", "yes" if 0 < info["k0"] < N else "no", "{}")
        M(f"sMarg{t}", info_o["s"], "{:.2f}")
        M(f"nViol{t}", info["nv"], "{:d}")
        sel = best["name"]
        M(f"selK{t}", best["K"], "{:d}")
        M(f"selName{t}", sel, "{}")
        sr = res[sel]
        M(f"selSla{t}", sr["sla"], "{:.0f}")
        M(f"selRate{t}", sr["rate"], "{:.2f}")
        M(f"selDP{t}", -sr["dP"], "{:.1f}")
        M(f"selDPOff{t}", -sr["dP_off"], "{:.1f}")
        M(f"selDPMode{t}", -sr["dP_mode"], "{:.1f}")
        M(f"gppDPMode{t}", -res["3GPP"]["dP_mode"], "{:.1f}")
        M(f"pBase{t}", base["p"], "{:.1f}")
        M(f"pSb{t}", st.oracle.p_sb, "{:.1f}")
        M(f"selOracleK{t}", best_o["K"], "{:d}")
        sw = pd.DataFrame([r for r in sweep if r["stack"] == st.key])
        ok = sw[(sw.K >= 1) & (sw.sla >= 90)]
        M(f"kMin90{t}", int(ok.K.min()) if len(ok) else 0, "{:d}")
        ok = sw[(sw.K >= 1) & sw.c3 & sw.c1]
        M(f"kMinFeas{t}", int(ok.K.min()) if len(ok) else 0, "{:d}")
        M(f"dPAtMin90{t}", -float(sw[sw.K == int(ok.K.min())].dP.iloc[0]) if len(ok) else 0.0,
          "{:.1f}")
        summary.append(dict(stack=st.label, un_sla=base["sla"], gpp_sla=res["3GPP"]["sla"],
                            sel=sel, sel_sla=sr["sla"], sel_dP=-sr["dP"],
                            sel_rate=sr["rate"], un_rate=base["rate"]))

        if st.key == MAIN:
            sel_main = (best, cands, info, res, base)
    pd.DataFrame(sweep).to_csv(RES / "k_sweep.csv", index=False)
    pd.DataFrame(summary).to_csv(RES / "stack_summary.csv", index=False)

    # ---- 6. decision agreement: ML ensemble vs measured-curve reference ----
    states = []
    for N1 in range(10, 51):
        states.append((N1, 0))
    for N1 in range(20, 46, 2):
        for N2 in (5, 10, 20):
            if N1 + N2 <= 50:
                states.append((N1, N2))
    agree = same_cat = tot = 0
    abst_tp = abst_all = 0
    regret = []
    for st in stacks:
        for N1, N2 in states:
            if N1 > st.N:
                continue
            bm, _, _ = select(st, ml[st.key], N1, N2)
            bo, _, _ = select(st, st.oracle, N1, N2)
            tot += 1
            agree += (bm["name"] == bo["name"])
            same_cat += (bm["kind"] == bo["kind"])
            om = outcome(st, N1, N2, bm)
            oo = outcome(st, N1, N2, bo)
            regret.append(oo["sla"] - om["sla"])
    kinds = [select(st, st.oracle, N1, N2)[0]["kind"] for st in stacks
             for N1, N2 in states if N1 <= st.N]
    for kd in ("none", "3gpp", "bpealb", "consol"):
        M("share" + {"none": "None", "3gpp": "Gpp", "bpealb": "Bpealb", "consol": "Consol"}[kd],
          100 * kinds.count(kd) / len(kinds), "{:.0f}")
    big = [N1 for st in stacks for N1, N2 in states if N1 <= st.N and
           outcome(st, N1, N2, select(st, st.oracle, N1, N2)[0])["sla"]
           - outcome(st, N1, N2, select(st, ml[st.key], N1, N2)[0])["sla"] > 20]
    M("decBigN", len(big), "{:d}")
    M("decBigLo", min(big) if big else 0, "{:d}")
    M("decBigHi", max(big) if big else 0, "{:d}")
    M("decAgree", 100 * agree / tot, "{:.1f}")
    M("decCat", 100 * same_cat / tot, "{:.1f}")
    M("decN", tot, "{:d}")
    M("decRegret", float(np.mean(regret)), "{:.1f}")
    M("decRegretMax", float(np.max(regret)), "{:.0f}")

    # ---- 7. scenarios (main stack) ----------------------------------------
    scen = [("I", "Idle target, saturated source", MAIN, 50, 0),
            ("II", "Warm target, moderate imbalance", MAIN, 40, 10),
            ("IIIa", "Nominal load, CPU saving mode", MAIN, 20, 0),
            ("IIIb", "Low load, warm target: consolidate", MAIN, 15, 10)]
    srows = []
    for tag, desc, key, N1, N2 in scen:
        sx = S[key]
        bm, cands, info = select(sx, ml[key], N1, N2)
        bo, _, _ = select(sx, sx.oracle, N1, N2)
        un = outcome(sx, N1, N2, dict(K=0, ue=np.array([], int)))
        oc = outcome(sx, N1, N2, bm)
        ev_ = evaluate(sx.oracle, N1, N2, bm, True, True)
        ev_0 = evaluate(sx.oracle, N1, N2, bm, True, False)
        g = [c for c in cands if c["kind"] == "3gpp"]
        g_ev = evaluate(sx.oracle, N1, N2, g[0], True, False) if g else None
        eco = ev_["dP"] - ev_0["dP"] > 1e-9
        srows.append(dict(tag=tag, desc=desc, stack=sx.label, N1=N1, N2=N2, sel=bm["name"],
                          oracle=bo["name"], dP=-ev_["dP"], dP_nomode=-ev_0["dP"], eco=eco,
                          sla_un=un["sla"], sla_sel=oc["sla"],
                          g_dP=-g_ev["dP"] if g_ev else np.nan))
        M(f"scn{tag}Sel", bm["name"], "{}")
        M(f"scn{tag}SelK", bm["K"], "{:d}")
        M(f"scn{tag}DP", -ev_["dP"], "{:.1f}")
        M(f"scn{tag}DPNo", -ev_0["dP"], "{:.1f}")
        M(f"scn{tag}Save", ev_["dP"], "{:.1f}")
        M(f"scn{tag}SlaUn", un["sla"], "{:.0f}")
        M(f"scn{tag}SlaSel", oc["sla"], "{:.0f}")
        M(f"scn{tag}GppDP", -g_ev["dP"] if g_ev else 0.0, "{:.1f}")
        M(f"scn{tag}PBase", ev_["p_before"], "{:.1f}")
        if bm["kind"] == "consol":
            c1_, c2_ = sx.oracle.saving(N1 + N2), 0.0
        else:
            c1_, c2_ = sx.oracle.saving(N1 - bm["K"]), sx.oracle.saving(N2 + bm["K"])
        M(f"scn{tag}SaveOne", c1_, "{:.1f}")
        M(f"scn{tag}SaveTwo", c2_, "{:.1f}")
    pd.DataFrame(srows).to_csv(RES / "scenarios.csv", index=False)

    # ---- 7b. PAC-ORAN style CPU saving mode: thresholds and predicted saving ------
    st_ = main_st
    C_ = st_.oracle
    allowed = [m for m in range(1, 51) if C_.saving(m) > 0.5]
    M("modeMaxUE", max(allowed) if allowed else 0, "{:d}")
    M("modeRef", st_.ref, "{:d}")
    M("modeThBusy", st_.th1, "{:.0f}")
    M("modeThIrq", st_.th2 / 1e6, "{:.2f}")
    M("modeThIpc", st_.th3, "{:.2f}")
    for m_ in (5, 10, 20, 30):
        M(f"modeW{m_}", C_.saving(m_), "{:.1f}")
        M(f"modePct{m_}", 100 * C_.saving(m_) / C_.pwr(m_), "{:.0f}")
    for st in stacks:
        M(f"modeRef{st.tag}", st.ref, "{:d}")
        M(f"modeW20{st.tag}", st.oracle.saving(20), "{:.1f}")
        M(f"modeMax{st.tag}", max([m for m in range(1, 51) if st.oracle.saving(m) > 0.5] or [0]),
          "{:d}")
    # sensitivity of the predicted saving at 20 UEs to the moving average window
    for w_, nm in ((3, "A"), (5, "B"), (10, "C")):
        cv_ = st_.pac_rule(win=w_, apply=False)
        M(f"winN{nm}", w_, "{:d}")
        M(f"winSave{nm}", float(cv_[19]), "{:.1f}")

    # ---- 8. benefit weight sensitivity ------------------------------------
    sens = []
    for st in stacks:
        for w_ in np.linspace(0.0, 1.0, 21):
            b, _, _ = select(st, ml[st.key], st.N, 0, w_pwr=w_)
            sens.append(dict(stack=st.key, w_pwr=w_, sel=b["name"]))
    sens = pd.DataFrame(sens)
    sens.to_csv(RES / "weight_sensitivity.csv", index=False)
    for st in stacks:
        s_ = sens[sens["stack"] == st.key]
        act = s_[s_.sel != "A0"].w_pwr
        M(f"sensMax{st.tag}", act.max() if len(act) else -1.0, "{:.2f}")
        M(f"sensKinds{st.tag}", len(set(s_.sel)), "{:d}")
        ref = s_[np.isclose(s_.w_pwr, W_PWR)].sel.iloc[0]
        same = s_.sel.to_numpy() == ref
        grid = s_.w_pwr.to_numpy()
        i0 = int(np.argmin(np.abs(grid - W_PWR)))
        lo_i = i0
        while lo_i > 0 and same[lo_i - 1]:
            lo_i -= 1
        hi_i = i0
        while hi_i < len(grid) - 1 and same[hi_i + 1]:
            hi_i += 1
        M(f"sensLo{st.tag}", grid[lo_i], "{:.2f}")
        M(f"sensHi{st.tag}", grid[hi_i], "{:.2f}")

    # ======================= FIGURES ========================================
    # Fig: offered rate sweep + rate vs attached UEs
    fig, ax = plt.subplots(1, 2, figsize=(7.0, 2.7))
    for st in stacks:
        mu = np.array([st.df[f"dl_{r}m_mbps"].mean() for r in OFFERED])
        sd = np.array([st.df[f"dl_{r}m_mbps"].std() for r in OFFERED])
        ax[0].plot(OFFERED, mu, "o-", ms=3, lw=1.2, color=st.color, label=st.label)
        ax[0].fill_between(OFFERED, mu - sd, mu + sd, color=st.color, alpha=0.12)
        ax[1].plot(st.n, st.rate, ".", ms=3, color=st.color, alpha=0.55)
        ax[1].plot(st.n, st.oracle.r, "-", lw=1.4, color=st.color, label=st.label)
    ax[0].plot([0, 50], [0, 50], "k--", lw=0.8, label="Ideal")
    ax[0].set(xlabel="Offered rate (Mbps)", ylabel="Delivered rate (Mbps)",
              title="(a) Mean over all UEs (band: $\\pm$1 s.d.)", xlim=(0, 51), ylim=(0, 52))
    ax[0].legend(loc="upper left", ncol=1)
    ax[1].axhline(R_SLA, color="k", ls="--", lw=0.8, label=f"SLA {R_SLA:.1f} Mbps")
    ax[1].set(xlabel="UEs attached when measured", ylabel="Delivered at 10 Mbps offered (Mbps)",
              title="(b) Per UE measurement and monotone fit", ylim=(2, 11))
    ax[1].legend(loc="lower left")
    fig.tight_layout()
    fig.savefig(ROOT / "fig_offered_rate_sweep_50ue.png", dpi=220)
    plt.close(fig)

    # Fig: resource scaling (column width, 2x2)
    fig, axs = plt.subplots(2, 2, figsize=(3.45, 3.3))
    ax = axs.ravel()
    for st in stacks:
        for a_, (y, o) in zip(ax, ((st.pwr, st.oracle.p), (st.lat, st.oracle.t),
                                   (st.busy, st.oracle.b))):
            a_.plot(st.n, y, ".", ms=2, color=st.color, alpha=0.45)
            a_.plot(st.n, o, "-", lw=1.2, color=st.color, label=st.label)
    ax[0].set(ylabel="Host power (W)", title="(a) Power")
    ax[1].set(ylabel="Ping RTT (ms)", title="(b) Latency")
    ax[2].set(xlabel="UEs attached", ylabel="CPU busy (%)", title="(c) CPU load")
    for st in stacks:
        ax[3].plot(st.n, st.targets["sav"], ".", ms=2, color=st.color, alpha=0.45)
        ax[3].plot(st.n, st.oracle.s, "-", lw=1.2, color=st.color)
    ax[3].set(xlabel="UEs attached", ylabel="CPU saving (W)", title="(d) Predicted saving")
    h, l = ax[2].get_legend_handles_labels()
    ax[0].legend(h, l, loc="upper left", fontsize=5.8, frameon=False, labelspacing=0.2)
    fig.tight_layout(pad=0.4)
    fig.savefig(ROOT / "fig_scaling_resources.png", dpi=300)
    plt.close(fig)

    # Fig: candidate selection (column width, stacked)
    best, cands, info, res, base = sel_main
    kb = best["K"] if best["kind"] == "bpealb" else info["k_rule"]
    b_set = set(order[:kb].tolist())
    g_set = set(rank_3gpp(main_st, main_st.N)[:K_3GPP].tolist())
    idx = np.arange(1, main_st.N + 1)
    fig, ax = plt.subplots(3, 1, figsize=(3.45, 4.1), sharex=True)
    col = ["#d62728" if i in b_set else "#9aa5b1" for i in range(main_st.N)]
    ax[0].bar(idx, main_st.rate, color=col, width=0.8)
    ax[0].axhline(R_SLA, color="k", ls="--", lw=0.8)
    ax[0].set(ylabel="Rate (Mbps)", ylim=(0, 11))
    ax[0].set_title("(a) Delivered rate $R_i$", pad=2)
    ax[1].bar(idx, main_st.lat, color=col, width=0.8)
    ax[1].axhline(T_MAX, color="k", ls="--", lw=0.8)
    ax[1].set(ylabel="RTT (ms)")
    ax[1].set_title("(b) Ping RTT $T_i$", pad=2)
    ax[2].bar(idx, Sc, color=col, width=0.8)
    for g in g_set:
        ax[2].plot(g + 1, Sc[g], "v", color="#1f77b4", ms=5, mec="k", mew=0.4)
    ax[2].set(xlabel="UE index", ylabel="Score $S_i$")
    ax[2].set_title("(c) BPEALB score $S_i$", pad=2)
    from matplotlib.patches import Patch
    from matplotlib.lines import Line2D
    ax[2].legend(handles=[Patch(color="#d62728", label=f"BPEALB top-{kb}"),
                          Line2D([], [], marker="v", ls="", color="#1f77b4", mec="k", mew=0.4,
                                 label=f"3GPP ($K$={K_3GPP})")],
                 loc="upper left", fontsize=6.5)
    fig.tight_layout(pad=0.4)
    fig.savefig(ROOT / "fig_candidate_selection_50ue.png", dpi=300)
    plt.close(fig)
    M("figKb", kb, "{:d}")
    viol = set(np.where(main_st.rate < R_SLA)[0].tolist())
    M("coverBp", 100 * len(viol & b_set) / max(1, len(viol)), "{:.0f}")
    M("coverGpp", 100 * len(viol & g_set) / max(1, len(viol)), "{:.0f}")
    M("gppPickRate", float(np.mean([main_st.rate[g] for g in g_set])), "{:.2f}")
    M("bpPickRate", float(np.mean([main_st.rate[g] for g in b_set])), "{:.2f}")
    M("bpMinIdx", min(b_set) + 1, "{:d}")

    # Fig: strategy comparison K sweep (all K = 1..N-1, i.e. up to 49 of 50 UEs; the source
    # must keep at least one UE, Constraint c2). Regions are shaded using the v25.10 sweep.
    sw = pd.DataFrame(sweep)
    mn = sw[(sw["stack"] == MAIN) & (sw.K >= 1)]
    k_lo = int(mn[mn.sla >= 90].K.min())          # first K that recovers the SLA
    k_hi = int(mn[mn.sla >= 90].K.max())          # last K before the target saturates
    fig, ax = plt.subplots(2, 1, figsize=(3.45, 4.3), sharex=True)
    for a_ in ax:
        a_.axvspan(0.5, k_lo - 0.5, color="#f4c7c3", alpha=0.35, lw=0)
        a_.axvspan(k_lo - 0.5, k_hi + 0.5, color="#c9e7c9", alpha=0.35, lw=0)
        a_.axvspan(k_hi + 0.5, 49.5, color="#f4c7c3", alpha=0.35, lw=0)
    ax[0].text((k_lo + 0.5) / 2, 62, "too few\nmigrated", ha="center", va="center", fontsize=5.8)
    ax[0].text((k_lo + k_hi) / 2, 55, "SLA recovered\n(K = %d to %d)" % (k_lo, k_hi),
               ha="center", va="center", fontsize=5.8)
    ax[0].text((k_hi + 50) / 2, 62, "target\nsaturated", ha="center", va="center", fontsize=5.8)
    for st in stacks:
        s_ = sw[(sw["stack"] == st.key) & (sw.K >= 1)]
        ax[0].plot(s_.K, s_.sla, "-", lw=1.3, color=st.color, label=st.label)
        ax[1].plot(s_.K, -s_.dP, "-", lw=1.3, color=st.color, label=st.label)
        if st.key == MAIN:
            ax[1].plot(s_.K, -s_.dP_off, "--", lw=1.0, color="k", label="Target off before")
            ax[1].plot(s_.K, -s_.dP_mode, ":", lw=1.2, color="k", label="CPU mode on")
        g = s_[s_.K == K_3GPP].iloc[0]
        ax[0].plot(K_3GPP, g.sla, "v", color=st.color, ms=6, mec="k")
        ax[1].plot(K_3GPP, -g.dP, "v", color=st.color, ms=6, mec="k")
        b, _, _ = select(st, ml[st.key], st.N, 0)
        if b["K"] > 0:
            r = s_[s_.K == b["K"]].iloc[0]
            ax[0].plot(b["K"], r.sla, "*", color=st.color, ms=11, mec="k")
            ax[1].plot(b["K"], -r.dP, "*", color=st.color, ms=11, mec="k")
    ax[0].plot([], [], "kv", ms=6, label="3GPP $K{=}2$")
    ax[0].plot([], [], "k*", ms=9, label="Ensemble selection")
    ax[0].set(ylabel="UEs meeting SLA (%)", ylim=(-3, 103))
    ax[0].set_title("(a) SLA recovery", pad=2)
    hh, ll = ax[0].get_legend_handles_labels()
    ax[1].axhline(0, color="k", lw=0.8)
    ax[1].set(xlabel="Migrated UEs $K$ (of 50 UEs on the source)", ylabel="Power increase (W)",
              ylim=(-5, 125), xlim=(0, 50))
    ax[1].set_xticks([0, 10, 20, 30, 40, 50])
    ax[1].set_yticks([0, 20, 40, 60, 80, 100])
    h2, l2 = ax[1].get_legend_handles_labels()
    keep_ = [(h, l) for h, l in zip(h2, l2) if l in ("Target off before", "CPU mode on")]
    ax[1].legend(hh + [k[0] for k in keep_], ll + [k[1] for k in keep_],
                 loc="upper left", ncol=2, fontsize=5.6, frameon=False,
                 columnspacing=0.8, handletextpad=0.4, labelspacing=0.25)
    ax[1].set_title("(b) Energy cost of migration", pad=2)
    fig.tight_layout(pad=0.4)
    fig.savefig(ROOT / "fig_lb_strategy_comparison_50ue.png", dpi=300)
    plt.close(fig)
    # ======================= SEPARATE PLOTS (one file per panel) =============
    # Stand-alone, larger versions of every panel of Figs. 4-7 for slides and review.
    # They only write to figures/ and do not touch the paper figures above.
    from matplotlib.patches import Patch
    from matplotlib.lines import Line2D
    FIGS = ROOT / "figures"
    FIGS.mkdir(exist_ok=True)
    GREY = "#6b7280"
    ev_pt = Line2D([], [], marker="o", ls="", color=GREY, ms=4, alpha=0.7, label="Measurement (points)")
    ev_ln = Line2D([], [], ls="-", color=GREY, lw=1.8, label="Isotonic fit (line)")
    stack_h = [Line2D([], [], color=s_.color, lw=2.2, label=s_.label) for s_ in stacks]

    def finish(fig, ax, name, title, xlabel, ylabel, handles, loc="best", ncol=1, fs=8.8,
               legend=True, nb=8):
        # Y axis: tick labels span the whole visible axis and the top limit is a
        # labelled tick at or above the largest data value.
        from matplotlib.ticker import MaxNLocator
        lo, hi = ax.get_ylim()
        tv = MaxNLocator(nbins=nb, steps=[1, 2, 2.5, 5, 10]).tick_values(lo, hi)
        top = tv[tv >= hi - 1e-9][0]
        ax.set_ylim(lo, top)
        ax.set_yticks([t for t in tv if lo - 1e-9 <= t <= top + 1e-9])
        ax.set_xlabel(xlabel, fontsize=10.5)
        ax.set_ylabel(ylabel, fontsize=10.5)
        ax.tick_params(labelsize=9.5)
        ax.grid(True, alpha=0.3)
        if legend:
            ax.legend(handles=handles, loc=loc, ncol=ncol, fontsize=fs, frameon=True,
                      framealpha=0.92, edgecolor="#cccccc", borderpad=0.5, labelspacing=0.35,
                      columnspacing=1.1)
        fig.tight_layout()
        fig.savefig(FIGS / f"{name}.png", dpi=300)
        fig.savefig(FIGS / f"{name}.pdf")
        plt.close(fig)

    SZ = (5.6, 3.9)
    # Fig. 4(a): mean delivered rate against offered rate
    fig, ax = plt.subplots(figsize=SZ)
    for i_, st in enumerate(stacks):
        mu = np.array([st.df[f"dl_{r}m_mbps"].mean() for r in OFFERED])
        # v22.10 and v23.11 nearly coincide: draw the first stack wider and
        # underneath, and the later ones thinner on top, so every line stays visible.
        ax.plot(OFFERED, mu, "o-", ms=9 - 2.5 * i_, lw=5.0 - 1.6 * i_,
                color=st.color, zorder=2 + i_)
    ax.plot([0, 50], [0, 50], "k--", lw=1.0)
    ax.set(xlim=(0, 51), ylim=(0, 52))
    finish(fig, ax, "fig4a_delivered_vs_offered_rate",
           "Delivered rate against offered rate (all 50 UEs)",
           "Offered downlink rate (Mbps)", "Mean delivered rate (Mbps)",
           stack_h + [Line2D([], [], color="k", ls="--", lw=1.2, label="Ideal (delivered = offered)")],
           loc="upper left")

    # Fig. 4(b): rate at 10 Mbps offered against UEs attached when measured
    fig, ax = plt.subplots(figsize=SZ)
    for st in stacks:
        ax.plot(st.n, st.rate, ".", ms=5, color=st.color, alpha=0.55)
        ax.plot(st.n, st.oracle.r, "-", lw=2.0, color=st.color)
    ax.axhline(R_SLA, color="k", ls="--", lw=1.1)
    ax.set(xlim=(0, 51), ylim=(2, 11))
    finish(fig, ax, "fig4b_rate_vs_attached_ues",
           "Delivered rate at 10 Mbps offered, per UE",
           "Number of UEs attached when the UE was measured",
           "Delivered rate at 10 Mbps offered (Mbps)",
           stack_h + [Line2D([], [], color="k", ls="--", lw=1.2, label=f"SLA rate ({R_SLA:.1f} Mbps)")],
           loc="lower left", nb=10)

    # Fig. 5(a)-(d): resources against attached UEs
    panels = [("fig5a_host_power", "Host power against attached UEs", "Host RAPL power (W)",
               lambda s_: (s_.pwr, s_.oracle.p), "lower right"),
              ("fig5b_ping_rtt", "Ping RTT against attached UEs", "Ping RTT (ms)",
               lambda s_: (s_.lat, s_.oracle.t), "upper left"),
              ("fig5c_cpu_load", "CPU load against attached UEs", "CPU busy time (%)",
               lambda s_: (s_.busy, s_.oracle.b), "upper left"),
              ("fig5d_predicted_cpu_saving", "Predicted CPU saving against attached UEs",
               "Predicted CPU saving (W)",
               lambda s_: (s_.targets["sav"], s_.oracle.s), "upper right")]
    for name, ttl, yl, get, loc in panels:
        fig, ax = plt.subplots(figsize=SZ)
        for st in stacks:
            y, o = get(st)
            ax.plot(st.n, y, ".", ms=5, color=st.color, alpha=0.45)
            ax.plot(st.n, o, "-", lw=2.0, color=st.color)
        ax.set(xlim=(0, 51))
        ax.set_xticks([0, 10, 20, 30, 40, 50])
        finish(fig, ax, name, ttl, "Number of UEs attached (1 to 50)", yl,
               stack_h, loc=loc)

    # Fig. 6(a)-(c): candidate selection, one bar per UE (v25.10, 50 UEs)
    col6 = ["#d62728" if i in b_set else "#9aa5b1" for i in range(main_st.N)]
    hb = Patch(color="#d62728", label=f"BPEALB selected set (top-{kb} UEs)")
    ho = Patch(color="#9aa5b1", label="Other UEs")
    g3 = Line2D([], [], marker="v", ls="", color="#1f77b4", mec="k", mew=0.5, ms=8,
                label=f"3GPP picks ($K$={K_3GPP}, lowest SNR)")
    ticks6 = [1] + list(range(5, 51, 5))
    for name, ttl, yl, vals, ylim, hline, hl_label in (
            ("fig6a_delivered_rate_per_ue", "Delivered rate of each UE (srsRAN v25.10, 50 UEs)",
             "Delivered rate (Mbps)", main_st.rate, (0, 14), R_SLA, f"SLA rate ({R_SLA:.1f} Mbps)"),
            ("fig6b_ping_rtt_per_ue", "Ping RTT of each UE (srsRAN v25.10, 50 UEs)",
             "Ping RTT (ms)", main_st.lat, (0, 135), T_MAX, f"Latency limit $T_{{max}}$ ({T_MAX:.0f} ms)"),
            ("fig6c_bpealb_score_per_ue", "BPEALB score of each UE (srsRAN v25.10, 50 UEs)",
             "BPEALB score $S_i$ (higher = migrate first)", Sc, (0, 0.52), None, None)):
        fig, ax = plt.subplots(figsize=(6.4, 3.9))
        ax.bar(idx, vals, color=col6, width=0.8)
        hs = [hb, ho]
        if hline is not None:
            ax.axhline(hline, color="k", ls="--", lw=1.1)
            hs.append(Line2D([], [], color="k", ls="--", lw=1.2, label=hl_label))
        else:
            for g in g_set:
                ax.plot(g + 1, Sc[g], "v", color="#1f77b4", ms=8, mec="k", mew=0.6)
            hs.append(g3)
        ax.set(xlim=(0, 51), ylim=ylim)
        ax.set_xticks(ticks6)
        finish(fig, ax, name, ttl, "UE index (1 to 50)", yl, hs, loc="upper left", ncol=2)

    # Fig. 7(a), (b): migration sweep for K = 1..49
    for name, ttl, yl, kind in (("fig7a_sla_recovery_vs_k", "SLA recovery against number of migrated UEs", "UEs meeting the SLA rate (%)", "sla"),
                                ("fig7b_power_increase_vs_k", "Power increase against number of migrated UEs", "System power increase (W)", "pwr")):
        fig, ax = plt.subplots(figsize=(6.8, 4.6))
        for st in stacks:
            s_ = sw[(sw["stack"] == st.key) & (sw.K >= 1)]
            y_ = s_.sla if kind == "sla" else -s_.dP
            ax.plot(s_.K, y_, "-", lw=2.0, color=st.color)
            if kind == "pwr" and st.key == MAIN:
                ax.plot(s_.K, -s_.dP_off, "--", lw=1.4, color="k")
                ax.plot(s_.K, -s_.dP_mode, ":", lw=1.8, color="k")
            g = s_[s_.K == K_3GPP].iloc[0]
            ax.plot(K_3GPP, g.sla if kind == "sla" else -g.dP, "v", color=st.color, ms=9, mec="k")
            b, _, _ = select(st, ml[st.key], st.N, 0)
            if b["K"] > 0:
                r = s_[s_.K == b["K"]].iloc[0]
                ax.plot(b["K"], r.sla if kind == "sla" else -r.dP, "*", color=st.color, ms=15, mec="k")
        if kind == "pwr":
            ax.axhline(0, color="k", lw=0.8)
            ax.set(ylim=(-5, 140))
        else:
            ax.set(ylim=(-3, 105))
        ax.set(xlim=(0, 50))
        ax.set_xticks([0, 10, 20, 30, 40, 50])
        finish(fig, ax, name, ttl, "Number of migrated UEs $K$ (of 50 UEs on the source)", yl,
               None, legend=False)
        # Separate legends: curve colour = srsRAN version; marker shapes are neutral
        # (white fill) because on the plot each marker takes its version's colour.
        kw = dict(fontsize=7.6, title_fontsize=7.8, frameon=True, framealpha=0.92,
                  edgecolor="#cccccc", borderpad=0.5, labelspacing=0.35)
        mk = [Line2D([], [], marker="v", ls="", mfc="white", mec="k", ms=8, label="3GPP, $K$=2"),
              Line2D([], [], marker="*", ls="", mfc="white", mec="k", ms=12, label="Ensemble selection")]
        if kind == "pwr":
            # headroom band above the curves holds three small legends
            l1 = ax.legend(handles=stack_h, title="Curve colour: srsRAN version",
                           loc="upper left", **kw)
            ax.add_artist(l1)
            l2 = ax.legend(handles=mk, title="Markers (version colour)",
                           loc="upper center", **kw)
            ax.add_artist(l2)
            ax.legend(handles=[Line2D([], [], color="k", ls="--", lw=1.4, label="Target off before"),
                               Line2D([], [], color="k", ls=":", lw=1.8, label="CPU mode on")],
                      title="srsRAN v25.10 only", loc="upper right", **kw)
        else:
            # empty area under the plateau holds the two legends
            l1 = ax.legend(handles=stack_h, title="Curve colour: srsRAN version",
                           loc="center", bbox_to_anchor=(0.5, 0.66), **kw)
            ax.add_artist(l1)
            ax.legend(handles=mk, title="Markers (version colour)",
                      loc="center", bbox_to_anchor=(0.5, 0.36), **kw)
        fig.savefig(FIGS / f"{name}.png", dpi=300)
        fig.savefig(FIGS / f"{name}.pdf")
        plt.close(fig)


    # Combined overview: ensemble accuracy and the four tested scenarios (one figure, three panels)
    fig, axs = plt.subplots(1, 3, figsize=(15.0, 4.6), gridspec_kw=dict(width_ratios=[1.25, 1, 1]))
    kw_ = dict(fontsize=8.6, frameon=True, framealpha=0.92, edgecolor="#cccccc")
    # (a) blocked-CV R^2 of every predictor, per target
    ax = axs[0]
    tnames = {"rate": "Rate", "lat": "Latency", "pwr": "Power", "busy": "CPU busy", "sav": "CPU saving"}
    mcol = {"Ridge (poly-3)": "#c7cdd4", "Random Forest": "#9aa5b1",
            "Gradient Boosting": "#6b7280", "Ensemble": "#d62728"}
    wd = 0.2
    for j, m in enumerate(MODELS):
        vals = [float(A[(A.target == t) & (A.model == m)].r2.iloc[0]) for t in TKEYS]
        ax.bar(np.arange(len(TKEYS)) + (j - 1.5) * wd, vals, width=wd, color=mcol[m],
               label=m, edgecolor="white", linewidth=0.5)
    ax.set_xticks(range(len(TKEYS)))
    ax.set_xticklabels([tnames[t] for t in TKEYS], fontsize=9)
    ax.set_ylim(0, 1.3)
    ax.set_yticks([0, 0.2, 0.4, 0.6, 0.8, 1.0])
    ax.set_xlabel("Predicted quantity", fontsize=10.5)
    ax.set_ylabel("Blocked cross-validation $R^2$", fontsize=10.5)
    ax.legend(loc="upper center", ncol=2, **kw_)
    # (b) SLA share before and after the selected action
    sc_lab = [f"{r['tag'].replace('III', 'III-')}\n({r['N1']}, {r['N2']})" for r in srows]
    xs = np.arange(len(srows))
    ax = axs[1]
    ax.bar(xs - 0.2, [r["sla_un"] for r in srows], width=0.4, color="#9aa5b1", label="No action")
    ax.bar(xs + 0.2, [r["sla_sel"] for r in srows], width=0.4, color="#d62728", label="Ensemble selection")
    for x_, r in zip(xs, srows):
        ax.text(x_ - 0.2, r["sla_un"] + 1.5, f"{r['sla_un']:.0f}", ha="center", fontsize=8.5)
        ax.text(x_ + 0.2, r["sla_sel"] + 1.5, f"{r['sla_sel']:.0f}", ha="center", fontsize=8.5)
    ax.set_xticks(xs)
    ax.set_xticklabels(sc_lab, fontsize=9)
    ax.set_ylim(0, 135)
    ax.set_yticks([0, 20, 40, 60, 80, 100])
    ax.set_xlabel("Scenario $(N_1, N_2)$: UEs on source and target", fontsize=10.5)
    ax.set_ylabel("UEs meeting the SLA rate (%)", fontsize=10.5)
    ax.legend(loc="upper center", ncol=2, **kw_)
    # (c) system power change of the selected action
    ax = axs[2]
    dps = [r["dP"] for r in srows]
    ax.bar(xs, dps, width=0.55, color=["#d62728" if v > 0 else "#2ca02c" for v in dps])
    for x_, v in zip(xs, dps):
        ax.text(x_, v + (3 if v > 0 else -3), f"{v:+.1f}", ha="center",
                va="bottom" if v > 0 else "top", fontsize=8.8)
    ax.axhline(0, color="k", lw=0.8)
    ax.set_xticks(xs)
    ax.set_xticklabels(sc_lab, fontsize=9)
    ax.set_ylim(-100, 60)
    ax.set_yticks(np.arange(-100, 61, 20))
    ax.set_xlabel("Scenario $(N_1, N_2)$: UEs on source and target", fontsize=10.5)
    ax.set_ylabel("System power change $\\Delta P$ (W)", fontsize=10.5)
    ax.legend(handles=[Patch(color="#d62728", label="Power increase"),
                       Patch(color="#2ca02c", label="Power saving")],
              loc="lower left", **kw_)
    for a_, tag_ in zip(axs, "abc"):
        a_.grid(True, axis="y", alpha=0.3)
        a_.set_axisbelow(True)
        a_.tick_params(axis="y", labelsize=9.5)
        a_.text(0.02, 1.02, f"({tag_})", transform=a_.transAxes, fontsize=10.5, fontweight="bold")
    fig.tight_layout()
    fig.savefig(FIGS / "fig8_ensemble_and_scenarios.png", dpi=300)
    fig.savefig(FIGS / "fig8_ensemble_and_scenarios.pdf")
    plt.close(fig)



    # ======================= TABLES =========================================
    sv = pd.DataFrame(sweep)
    sv = sv[(sv["stack"] == MAIN) & (sv.K >= 1)]
    hi = sv[sv.sla >= 90]
    M("slaLoK", int(hi.K.min()), "{:d}")
    M("slaHiK", int(hi.K.max()), "{:d}")
    M("dPmax", float((-sv.dP).max()), "{:.0f}")
    M("dPrec", float((-sv[sv.K == int(hi.K.min())].dP).iloc[0]), "{:.0f}")
    M("modelGap", abs(MACROS["modelKOneNet".translate(_DIG)] and float(MACROS["modelKOneNet"]) - E.net.mean()), "{:.1f}")

    # Table: predictor accuracy (compact)
    L = []
    units = {"rate": "Rate (Mbps)", "lat": "Latency (ms)", "pwr": "Power (W)", "busy": "CPU busy (\\%)",
             "sav": "CPU saving (W)"}
    for t in TKEYS:
        sub = A[A.target == t].set_index("model")
        e = sub.loc["Ensemble"]
        ridge = f"{sub.loc['Ridge (poly-3)'].r2:.2f}" + ("$^{\\dagger}$" if t in NOT_MEMBER else "")
        L.append(f"{units[t]} & {ridge} & {sub.loc['Random Forest'].r2:.2f} & "
                 f"{sub.loc['Gradient Boosting'].r2:.2f} & \\textbf{{{e.r2:.2f}}} & {e.mae:.2f} & "
                 f"{e.mae_pct_mean:.1f} & {e.r2_loso:.2f} \\\\")
    (GEN / "tab_accuracy.tex").write_text("\n".join(L) + "\n\\bottomrule\n")

    # Table: main stack strategy comparison
    best, cands, info, res, base = sel_main
    T = [f"Unmanaged & 0 & {base['rate']:.2f} & {base['sla']:.0f} & +0.0 & +0.0 & +0.0 \\\\"]
    names = ["3GPP"] + [c["name"] for c in cands if c["kind"] == "bpealb"]
    for n_ in names:
        r = res[n_]
        lab = "3GPP" if n_ == "3GPP" else "BPEALB"
        cells = [lab, str(r["K"]), f"{r['rate']:.2f}", f"{r['sla']:.0f}",
                 f"{-r['dP_off']:+.1f}", f"{-r['dP']:+.1f}", f"{-r['dP_mode']:+.1f}"]
        if n_ == best["name"]:
            cells = ["\\textbf{" + c + "}" for c in cells]
        T.append(" & ".join(cells) + " \\\\")
    (GEN / "tab_strategies.tex").write_text("\n".join(T) + "\n\\bottomrule\n")

    # Table: scenarios
    T = []
    for r in srows:
        T.append(f"{r['tag'].replace('III', 'III-')} & "
                 f"({r['N1']}, {r['N2']}) & {r['sel']}{' + CPU mode' if r['eco'] else ''} & "
                 f"{r['sla_un']:.0f} & {r['sla_sel']:.0f} & {r['dP']:+.1f} \\\\")
    (GEN / "tab_scenarios.tex").write_text("\n".join(T) + "\n\\bottomrule\n")

    # macros file
    lines = ["% Auto generated by run_evaluation.py - do not edit"]
    for k, v in MACROS.items():
        assert k.isalpha(), k
        lines.append(f"\\newcommand{{\\{k}}}{{{v}}}")
    (GEN / "results.tex").write_text("\n".join(lines) + "\n")
    (RES / "macros.json").write_text(json.dumps(MACROS, indent=1))
    print(f"wrote {len(MACROS)} macros; inference {inf_ms:.2f} ms")


if __name__ == "__main__":
    main()
