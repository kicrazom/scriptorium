"""The interim engine computes one design; any other request is an error (no R needed)."""
import pytest

from scripts.core import interim_boundaries


@pytest.mark.parametrize("extra", [{"sfu": "Pocock"}, {"test_type": "two_sided"}, {"k": 1}])
def test_unsupported_design_is_refused(extra):
    with pytest.raises(ValueError):
        interim_boundaries.compute({"k": 2, "alpha": 0.025, **extra})
