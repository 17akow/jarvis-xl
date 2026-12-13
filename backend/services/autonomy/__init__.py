"""Autonomy policy and shadow-mode evaluation (COWORK_ZONE.md §3.4, §4.3, §7).

``policy.py`` decides how much a member may do unsupervised.
``shadow.py`` measures whether a peer has earned more of it.
"""

from backend.services.autonomy.policy import AutonomyPolicyService
from backend.services.autonomy.shadow import (
    AgreementReport,
    Exchange,
    ShadowEvaluator,
    score,
    summarize,
)

__all__ = [
    "AgreementReport",
    "AutonomyPolicyService",
    "Exchange",
    "ShadowEvaluator",
    "score",
    "summarize",
]
