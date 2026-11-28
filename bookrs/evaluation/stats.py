"""Comparing two models reader by reader, the standard way.

Every model ranks for the same readers, so differences are paired: one
number per reader. With 20,000 readers almost any difference is
"significant", so a p-value alone says little. Reported with it:

* the mean difference and its 95% confidence interval (paired t);
* an effect size, ``d = mean difference / sd of the differences``
  (Cohen's d for paired samples): about 0.2 is small, 0.5 medium,
  0.8 large;
* how many readers get a better list, the same, or a worse one.

p-values are adjusted for the number of comparisons made in one report
(Benjamini-Hochberg).
"""

from __future__ import annotations

import numpy as np


def paired(a: np.ndarray, b: np.ndarray) -> dict:
    """Model a against model b, one value per reader in each."""
    from scipy import stats

    d = np.asarray(a, dtype=np.float64) - np.asarray(b, dtype=np.float64)
    n = len(d)
    mean = float(d.mean()) if n else float("nan")
    sd = float(d.std(ddof=1)) if n > 1 else float("nan")
    se = sd / np.sqrt(n) if n > 1 else float("nan")
    if n > 1 and sd > 0:
        half = float(stats.t.ppf(0.975, n - 1) * se)
        p = float(stats.ttest_rel(a, b).pvalue)
        effect = mean / sd
    else:
        half, p, effect = 0.0, 1.0 if n > 1 else float("nan"), 0.0
    return {
        "readers": n, "difference": mean, "ci95": half, "p": p, "d": effect,
        "better": float((d > 0).mean()) if n else float("nan"),
        "same": float((d == 0).mean()) if n else float("nan"),
        "worse": float((d < 0).mean()) if n else float("nan"),
    }


def benjamini_hochberg(p: list[float]) -> list[float]:
    """Benjamini-Hochberg adjusted p-values, in the order given."""
    p = np.asarray(p, dtype=np.float64)
    m = len(p)
    if not m:
        return []
    order = np.argsort(p)
    ranked = p[order] * m / np.arange(1, m + 1)
    ranked = np.minimum.accumulate(ranked[::-1])[::-1]
    out = np.empty(m)
    out[order] = np.minimum(ranked, 1.0)
    return out.tolist()
