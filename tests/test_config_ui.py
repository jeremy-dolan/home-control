"""Tests for config loading and color-resolution helpers (no curses init)."""

import os
import stat
from pathlib import Path

from home_control import config, ui


def test_hex_rgb():
    assert ui._hex_rgb("#FF8C42") == (255, 140, 66)
    assert ui._hex_rgb("33AAFF") == (51, 170, 255)


def test_nearest_256_in_range():
    idx = ui._nearest_256(102, 45, 145)
    assert 16 <= idx <= 255
    # pure white and black map to cube corners
    assert ui._nearest_256(255, 255, 255) == 16 + 36 * 5 + 6 * 5 + 5
    assert ui._nearest_256(0, 0, 0) == 16


def test_pad_between():
    assert ui.pad_between("a", "b", 5) == "a   b"
    # overflow still leaves a single separating space
    assert ui.pad_between("aaa", "bbb", 4) == "aaa bbb"


def test_config_get_and_empty_as_unset(tmp_path, monkeypatch):
    cfg = tmp_path / "config.toml"
    cfg.write_text(
        '[hue]\nbridge_ip = "10.0.0.5"\n\n'
        '[roku]\nip = ""\n\n'
        '[sonos]\nspeakers = [{ ip = "192.168.1.60" }, { ip = "192.168.1.61", name = "Kitchen" }]\n'
    )
    cfg.chmod(0o600)
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    monkeypatch.setattr(config, "_cache", None)

    assert config.get("hue", "bridge_ip") == "10.0.0.5"
    assert config.get("roku", "ip", "AUTO") == "AUTO"          # empty string → default
    assert config.get("sonos", "speakers") == [
        {"ip": "192.168.1.60"}, {"ip": "192.168.1.61", "name": "Kitchen"}]
    assert config.get("midea", "missing", 42) == 42            # absent section → default


def test_config_autocreates(tmp_path, monkeypatch):
    cfg = tmp_path / "sub" / "config.toml"
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    monkeypatch.setattr(config, "_cache", None)
    old_umask = os.umask(0)
    try:
        # Reading a missing config writes the template and still parses.
        assert config.get("hue", "bridge_ip") == "192.168.1.99"
    finally:
        os.umask(old_umask)
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o600


def test_config_warns_about_existing_permissions_without_changing_them(tmp_path, monkeypatch, caplog):
    cfg = tmp_path / "config.toml"
    cfg.write_text('[hue]\nbridge_ip = "10.0.0.5"\n')
    cfg.chmod(0o666)
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    monkeypatch.setattr(config, "_cache", None)

    assert config.get("hue", "bridge_ip") == "10.0.0.5"
    assert "insecure permissions 0666" in caplog.text
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o666


def test_exposed_file_is_reported_once(tmp_path, caplog):
    path = tmp_path / "hue_tokens.json"
    path.write_text("{}")
    path.chmod(0o644)

    config.prepare_private_file(path)
    config.prepare_private_file(path)

    assert caplog.text.count("insecure permissions 0644") == 1


def test_autocreated_config_is_the_example_file(tmp_path, monkeypatch):
    """A fresh install gets exactly the config.example.toml users browse."""
    cfg = tmp_path / "config.toml"
    monkeypatch.setattr(config, "CONFIG_PATH", cfg)
    monkeypatch.setattr(config, "_cache", None)
    config.get("hue", "bridge_ip")
    example = Path(config.__file__).with_name(config.TEMPLATE_NAME)
    assert cfg.read_bytes() == example.read_bytes()


def test_xdg_dir_ignores_relative_values(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert config._xdg_dir("XDG_STATE_HOME", ".local/state") == tmp_path
    monkeypatch.setenv("XDG_STATE_HOME", "relative/state")
    assert config._xdg_dir("XDG_STATE_HOME", ".local/state") == Path.home() / ".local/state"
    monkeypatch.delenv("XDG_STATE_HOME")
    assert config._xdg_dir("XDG_STATE_HOME", ".local/state") == Path.home() / ".local/state"

