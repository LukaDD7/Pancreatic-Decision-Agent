"""PDAC v3.0 Longitudinal Clinical Decision Study Engineering Package.

Strictly isolated under scripts/cohort_construction/track_b_observable/v30/
so all frozen v0.8 modules and experimental outputs remain untouched.
"""

from __future__ import annotations

V30_VERSION = "3.0.0"
DEFAULT_SEED = 20261218
DEFAULT_BOOTSTRAP_REPLICATES = 2000

__all__ = [
    "V30_VERSION",
    "DEFAULT_SEED",
    "DEFAULT_BOOTSTRAP_REPLICATES",
]
