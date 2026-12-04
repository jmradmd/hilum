"""Hilum integration for unsigned tumor board work."""

from hilum_core.tumor_board.common import ArsenalToolRegistry, compute_deadline_at

__all__ = ["ArsenalToolRegistry", "clinical_grounding_gate", "compute_deadline_at"]


def clinical_grounding_gate(private_jwk, kid, **options):
    """Explicitly wire the Hilum verifier and signing gate for v1.2 drafts."""
    from hilum.agents.runner import ClinicalGroundingGate

    return ClinicalGroundingGate(private_jwk, kid, verbatim_mode=True, contract_version="1.2.0", **options)
