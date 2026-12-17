import pytest

from tapedeck import core, state


def test_env_overrides_config(monkeypatch):
    monkeypatch.setenv("S3_PREFIX", "lib")
    monkeypatch.setenv("SYNC_INTERVAL_MINUTES", "15")
    monkeypatch.setenv("FLAC_UPGRADES", "yes")
    cfg = core.load_config()
    assert cfg["upload"]["prefix"] == "lib"
    assert cfg["worker"]["sync_interval_minutes"] == 15
    assert cfg["upgrade"]["enabled"] is True
    assert cfg["download"]["workers"] == 2            # untouched default


def test_alerts_roundtrip():
    core.alert("x", "broken")
    assert core.read_json(core.ALERTS, {})["x"]["text"] == "broken"
    core.clear_alert("x")
    assert "x" not in core.read_json(core.ALERTS, {})


def test_group_lock_is_exclusive():
    with core.group_lock("t"):
        with pytest.raises(BlockingIOError):
            with core.group_lock("t"):
                pass
    with core.group_lock("t"):
        pass


def test_state_excludes_audio_and_secrets_stay_local():
    ex = state.EXCLUDE
    for pat in ("cache/**", "library/**", "upgrades/**", "cooldown.json", "alerts.json"):
        assert pat in ex


def test_archive_fields_can_be_lists():
    from tapedeck.upgrade import _ia_str
    assert _ia_str(["A", "B"]) == "A; B"
    assert _ia_str("A") == "A" and _ia_str(None) == ""
