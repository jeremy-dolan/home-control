import pytest

from home_control.systems import hue, midea


@pytest.fixture(autouse=True)
def _no_real_credentials(tmp_path_factory, monkeypatch):
    """Point the Hue and Midea credential paths, phue's default included, into
    a scratch dir, so no test reads or writes the user's real files."""
    state = tmp_path_factory.mktemp("state")
    monkeypatch.setattr(hue, "HUE_CONFIG_PATH", state / "hue_tokens.json")
    monkeypatch.setattr(hue, "PHUE_DEFAULT_PATH", state / ".python_hue")
    monkeypatch.setattr(midea, "TOKEN_CACHE_PATH", state / "midea_tokens.json")
