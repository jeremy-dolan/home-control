"""Headless tests for pure helpers across the system modules (no curses init)."""

import json
import stat
import threading
import xml.etree.ElementTree as ET
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

from home_control import ui
from home_control.systems import base, hue, midea, roku, sonos

# --- Hue ---------------------------------------------------------------------


def test_next_bri_steps_and_bounds():
    assert hue.next_bri(0, 1) == hue.BRI_STOPS[0]      # up from off → first stop
    assert hue.next_bri(254, 1) == 254                 # already max
    assert hue.next_bri(1, -1) is None                 # below min → signal "off"
    assert hue.next_bri(254, -1) == hue.BRI_STOPS[-2]  # down from max


def _bar_text(segs):
    return "".join(s.text for s in segs)


def test_brightness_bar_shape():
    # off → just the dim empty track (no brackets, no knob)
    off = hue.brightness_bar(0, on=False)
    assert _bar_text(off) == "─" * hue.BAR_WIDTH
    assert all(s.dim for s in off)
    # full → filled run + ◉ knob at the head, in the given accent colour
    full = hue.brightness_bar(254, on=True, color="hue_blue")
    assert _bar_text(full) == "━" * (hue.BAR_WIDTH - 1) + "◉"
    assert full[0].color == "hue_blue"
    # mid → constant width, exactly one knob
    mid = hue.brightness_bar(127, on=True, color="hue_blue")
    assert len(_bar_text(mid)) == hue.BAR_WIDTH and _bar_text(mid).count("◉") == 1


def test_hue_stays_disconnected_until_a_fetch_returns(monkeypatch):
    """phue's Bridge() does no network I/O at all once a username is cached in
    its config file, so building the handle proves nothing about reachability.

    The render thread reads `connected` while a poll is in flight, so what
    matters is the value *during* the fetch, not only after it: claiming
    CONNECTED up front badges an unreachable bridge for the whole timeout.
    """
    import phue

    ctl = hue.HueController("192.0.2.1")
    mid_poll: list[bool] = []  # what a render landing mid-fetch would show
    answered: list[str] = []
    reachable = False

    class FakeBridge:
        """Stands in for a paired bridge: constructing it costs nothing (phue
        reads the cached username off disk), every request hits the network."""

        username = "u"

        def __init__(self, ip, timeout=None, config_file_path=None, save_config=True):
            assert stat.S_IMODE(hue.HUE_CONFIG_PATH.stat().st_mode) == 0o600
            assert save_config is True
            self.config_file_path = config_file_path

        def request(self, method, path):
            mid_poll.append(ctl.connected)
            answered.append(path)
            if not reachable:
                raise OSError("GET Request to http://192.0.2.1/api/secretuser/lights/ timed out.")
            if path.endswith("/lights/"):
                return {"1": {"name": "Kitchen 1", "state": {"on": True, "bri": 254, "reachable": True}}}
            if path.endswith("/groups/"):
                return {"1": {"type": "Room", "name": "Kitchen", "lights": ["1"]}}
            return {"name": "Bridge", "modelid": "BSB002"}

    hue.HUE_CONFIG_PATH.write_text('{"192.0.2.1": {"username": "u"}}')
    hue.HUE_CONFIG_PATH.chmod(0o600)
    monkeypatch.setattr(phue, "Bridge", FakeBridge)

    ctl.poll()
    assert mid_poll == [False]  # never badged CONNECTED while the fetch hung
    assert ctl.connected is False
    assert ctl.summary == ("0 rooms/0 lights · ", "0 on")  # what the badge would have claimed
    assert ctl._bridge is None  # handle dropped, so the next poll rebuilds it

    # Now a bridge that answers — through the real _fetch_state, so the fetch
    # order (lights/groups first, best-effort /config after) is covered too.
    reachable = True
    ctl.poll()
    assert not any(mid_poll)  # still claimed nothing until a fetch came back
    assert ctl.connected is True and ctl.error == ""
    assert ctl.summary == ("1 rooms/1 lights · ", "1 on")
    assert answered[1].endswith("/lights/") and answered[-1].endswith("/config")

    # A bridge that goes away keeps its last reading for the grace window, then
    # stops being something we can claim.
    reachable = False
    ctl.poll()
    assert ctl.connected is True, "one missed beat isn't a disconnection"
    for _ in range(base.GRACE_ATTEMPTS):
        ctl.poll()
    assert ctl.connected is False


def test_hue_cache_stays_missing_until_first_pairing_succeeds(monkeypatch, tmp_path):
    import phue
    from phue.exceptions import PhueRegistrationException

    path = tmp_path / "hue_tokens.json"
    monkeypatch.setattr(hue, "HUE_CONFIG_PATH", path)
    attempts = 0

    class FakeBridge:
        username = "new-user"

        def __init__(self, ip, timeout=None, config_file_path=None, save_config=True):
            nonlocal attempts
            assert config_file_path == str(path)
            assert save_config is False
            assert not path.exists()
            attempts += 1
            if attempts == 1:
                raise PhueRegistrationException(101, "link button not pressed")

    monkeypatch.setattr(phue, "Bridge", FakeBridge)
    ctl = hue.HueController("192.0.2.1")

    assert ctl._connect() is False
    assert not path.exists()
    assert ctl.error == "Press the bridge link button, then wait..."

    assert ctl._connect() is True
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text()) == {"192.0.2.1": {"username": "new-user"}}


def _bridge_reading_config(monkeypatch):
    import phue

    class FakeBridge:
        def __init__(self, ip, timeout=None, config_file_path=None, save_config=True):
            if not save_config:
                raise AssertionError("treated as a first pairing")
            self.username = json.loads(Path(config_file_path).read_text())[ip]["username"]

    monkeypatch.setattr(phue, "Bridge", FakeBridge)


def test_hue_copies_phues_pairing_for_its_bridge_only(monkeypatch):
    _bridge_reading_config(monkeypatch)
    phue_file = '{"192.0.2.1": {"username": "shared"}, "192.0.2.2": {"username": "other"}}'
    hue.PHUE_DEFAULT_PATH.write_text(phue_file)

    ctl = hue.HueController("192.0.2.1")
    assert ctl._connect() is True
    assert ctl._bridge.username == "shared"
    assert json.loads(hue.HUE_CONFIG_PATH.read_text()) == {"192.0.2.1": {"username": "shared"}}
    assert stat.S_IMODE(hue.HUE_CONFIG_PATH.stat().st_mode) == 0o600
    assert hue.PHUE_DEFAULT_PATH.read_text() == phue_file


def test_hue_pairs_afresh_when_phue_has_no_entry_for_its_bridge(monkeypatch):
    _bridge_reading_config(monkeypatch)
    hue.PHUE_DEFAULT_PATH.write_text('{"192.0.2.2": {"username": "other"}}')

    ctl = hue.HueController("192.0.2.1")
    assert ctl._connect() is False
    assert ctl.error == "treated as a first pairing"
    assert not hue.HUE_CONFIG_PATH.exists()


def test_roku_stops_saying_connecting_once_grace_runs_out():
    """Roku used to leave `error` empty on purpose so the panel sat on
    "Connecting..." indefinitely — patience with a box waking from standby, but
    it never ended. Grace keeps the patience and gives it a limit."""
    sysm = roku.RokuSystem()
    sysm.ctl.ip = "10.0.0.7"  # have an IP → past the discovery phase

    assert sysm._status() == "Connecting..."
    for _ in range(base.GRACE_ATTEMPTS - 1):
        sysm.ctl.reach.failed("[Errno 113] No route to host")
        assert sysm._status() == "Connecting...", "still waking, maybe"
    sysm.ctl.reach.failed("[Errno 113] No route to host")
    assert sysm._status() == "10.0.0.7: No route to host"

    # Discovery is still this panel's own phase, ahead of any of that.
    fresh = roku.RokuSystem()
    fresh.ctl.ip = None
    assert fresh._status() == "Discovering..."

    # A box we've had keeps its values through a blip, and says so.
    sysm.ctl.reach.succeeded()
    sysm.ctl.reach.failed("[Errno 113] No route to host")
    assert sysm._status() == "Reconnecting..." and sysm.ctl.connected


def test_roku_names_the_search_not_a_host_when_discovery_finds_nothing():
    """A never-configured Roku has no IP to blame -- "unreachable" alone would
    read as though a specific host had been tried and failed."""
    sysm = roku.RokuSystem()
    sysm.ctl.ip = None
    for _ in range(base.GRACE_ATTEMPTS):
        sysm.ctl.reach.failed()
    assert sysm._status() == "No Roku found on the network"


def test_hue_collapsed_line_names_the_bridge_only_on_failure():
    sysm = hue.HueSystem()
    sysm.ctl.ip = "192.168.1.99"

    def text():
        return "".join(s.text for s in sysm.collapsed_lines(78)[0])

    assert text() == "Connecting..."  # nothing has failed yet; the IP is just noise
    for _ in range(base.GRACE_ATTEMPTS):
        sysm.ctl.reach.failed(
            "Error -1: GET Request to http://192.168.1.99/api/sEcret/lights/ failed: [Errno 113] No route to host"
        )
    assert text() == "192.168.1.99: No route to host"


def test_hue_tracks_whether_the_bridge_ip_is_configured(monkeypatch):
    """Unlike Roku, Hue has no auto-discovery mode -- its IP is always either
    the user's config.toml value or the hardcoded BRIDGE_IP fallback. Track
    which, so the connecting line can say so honestly."""
    monkeypatch.setattr(hue.config, "get", lambda *a: (a[2] if len(a) > 2 else None))
    ctl = hue.HueController()
    assert ctl.ip == hue.BRIDGE_IP and ctl.ip_configured is False

    monkeypatch.setattr(hue.config, "get", lambda *a: "10.0.0.5")
    ctl = hue.HueController()
    assert ctl.ip == "10.0.0.5" and ctl.ip_configured is True

    # An explicit constructor arg counts as configured too.
    assert hue.HueController("10.0.0.6").ip_configured is True


def test_hue_rejected_command_leaves_cache_untouched():
    """phue2 raises PhueAPIError when the bridge answers with an error object;
    the command reports failure and the cache keeps the light's real state."""
    import phue

    class RejectingBridge:
        def set_light(self, lid, key, value=None):
            raise phue.PhueAPIError(6, "parameter, xy, not available", [])

    ctl = hue.HueController("192.0.2.1")
    ctl._bridge = RejectingBridge()
    ctl.reach.succeeded()
    ctl.lights = {1: hue.Light(id=1, name="Lamp", on=True, brightness=254, reachable=True,
                               colormode="ct", colortemp=366, xy=[0.4, 0.4])}

    xy_mode = hue.EditableField("colormode", "colormode", "xy")
    ctl.apply_light_edit(1, xy_mode, [xy_mode])
    assert ctl.lights[1].colormode == "ct"
    assert "not available" in ctl.error


def test_hue_clock_sync_pushes_host_time(monkeypatch):
    # The mock config's fixed 2026-07-21 clock is always well past
    # CLOCK_DRIFT_WARN from "now", so the drift path is live under mock.
    monkeypatch.setenv("HOME_CONTROL_MOCK", "1")
    sysm = hue.HueSystem()
    sysm._open_sysinfo()

    def row(label):
        return next((t, s) for t, s in sysm.sysinfo_lines if label in t)

    local_text, local_style = row("Local time")
    utc_text, utc_style = row("UTC time")
    # Drifted: both rows share the red alert — one names the fault, one the fix.
    assert "(out of sync?)" in local_text and local_style == "alert"
    assert "'s' to sync local host time" in utc_text and utc_style == "alert"
    # Local time is shown above UTC time.
    order = [t for t, _ in sysm.sysinfo_lines]
    assert order.index(local_text) < order.index(utc_text)

    assert sysm.handle_key(ord("s")) is True
    assert "synced" in sysm.status().lower()

    # Re-polled config reflects the push: drift and its affordances are gone.
    local_after, local_style_after = row("Local time")
    utc_after, _ = row("UTC time")
    assert "(out of sync?)" not in local_after and local_style_after == ""
    assert "push time" not in utc_after


# --- Sonos -------------------------------------------------------------------


def test_balance_pct_roundtrip():
    assert sonos._pct_to_balance(0) == (100, 100)
    assert sonos._pct_to_balance(100) == (0, 100)
    assert sonos._pct_to_balance(-100) == (100, 0)


def test_balance_to_pct_reads_tuple():
    assert sonos._balance_to_pct(SimpleNamespace(balance=(100, 100))) == 0
    assert sonos._balance_to_pct(SimpleNamespace(balance=(0, 100))) == 100
    assert sonos._balance_to_pct(SimpleNamespace(balance=(100, 0))) == -100
    assert sonos._balance_to_pct(SimpleNamespace(balance="bad")) == 0  # robust to junk


def test_int_slider_has_dot_and_centre_tick():
    # Value off-centre so the zero tick and the value dot are distinct cells.
    s = sonos._int_slider(5, -10, 10, width=15)
    assert s.startswith("[") and s.endswith("]") and len(s) == 17
    assert "●" in s and "│" in s  # value dot + zero tick when range straddles 0
    assert "│" not in sonos._int_slider(50, 0, 100)  # no tick for non-straddling range


def test_sonos_favorites_load_playable_items(monkeypatch):
    monkeypatch.delenv("HOME_CONTROL_MOCK", raising=False)
    fav = SimpleNamespace(
        title="Jazz", resources=[SimpleNamespace(uri="x-sonosapi://jazz")],
        resource_meta_data="<DIDL/>", description="Radio",
    )
    container = SimpleNamespace(title="Folder", resources=[])
    library = SimpleNamespace(get_sonos_favorites=lambda max_items: [fav, container])
    ctl = sonos.SonosController()
    ctl._devices = [SimpleNamespace(music_library=library)]

    ctl.load_favorites()

    assert ctl.favorites == [sonos.FavoriteItem(
        title="Jazz", uri="x-sonosapi://jazz", metadata="<DIDL/>", description="Radio",
    )]


def test_sonos_badge():
    # badge() returns a shared badge *state*; ui.badge_color maps it to a colour.
    assert sonos.badge("PLAYING") == ("▶ PLAYING", ui.BADGE_ACTIVE)
    assert sonos.badge("TRANSITIONING") == ("⟳ LOADING", ui.BADGE_ACTIVE)
    assert sonos.badge("PAUSED_PLAYBACK") == ("⏸ PAUSED", ui.BADGE_IDLE)
    assert sonos.badge("STOPPED") == ("■ STOPPED", ui.BADGE_IDLE)
    assert sonos.badge("NONSENSE") == ("■ STOPPED", ui.BADGE_IDLE)


def test_sonos_trunc():
    assert sonos.trunc("hello", 10) == "hello"       # fits, unchanged
    assert sonos.trunc("hello", 5) == "hello"         # exact fit, no marker
    assert sonos.trunc("hello world", 8) == "hello..."
    assert len(sonos.trunc("hello world", 8)) == 8
    assert sonos.trunc("hello world", 3) == "..."     # too narrow for text + marker
    assert sonos.trunc("hello world", 0) == ""
    assert sonos.trunc("hello world", -1) == ""


def test_discover_resolves_order_without_holding_lock(monkeypatch):
    """Regression: _apply_order resolves d.player_name, a live SoCo property that
    fires a SOAP request. It must run OUTSIDE self._lock — else a speaker that's
    reachable by SSDP but not on its control port (laptop on WiFi) blocks the main
    thread's snapshot() for the whole request timeout, freezing the TUI at idle."""
    import soco

    ctl = sonos.SonosController()
    ctl.mock = False
    ctl._pinned = []  # force the discovery path regardless of the ambient config
    monkeypatch.setattr(soco, "discover", lambda timeout=2: ["devA", "devB"])
    monkeypatch.setattr(ctl, "_poll_all", lambda: None)

    lock_free: dict[str, bool] = {}

    def fake_apply_order(devices: list) -> list:
        # From another thread, is the RLock takeable while _apply_order runs? It is
        # only if _discover isn't holding it across this (networked) call.
        got: list[bool] = []

        def probe() -> None:
            acquired = ctl._lock.acquire(blocking=False)
            got.append(acquired)
            if acquired:
                ctl._lock.release()

        t = threading.Thread(target=probe)
        t.start()
        t.join()
        lock_free["value"] = got[0]
        return list(devices)

    monkeypatch.setattr(ctl, "_apply_order", fake_apply_order)

    assert ctl._discover() is True
    assert ctl.discovered is True
    assert lock_free["value"] is True  # lock was NOT held during player_name resolution


def test_parse_speakers():
    parse = sonos._parse_speakers
    assert parse([]) == []
    assert parse(None) == []  # non-list → empty
    # ip-only, and name override; config order is preserved.
    assert parse([{"ip": "192.168.1.60"},
                  {"ip": "192.168.1.61", "name": "Kitchen"}]) == [
        ("192.168.1.60", None), ("192.168.1.61", "Kitchen")]
    # entries without an ip (or non-dict) are dropped; ip is stripped.
    assert parse([{"name": "no ip"}, "junk", {"ip": " 10.0.0.5 "}]) == [("10.0.0.5", None)]


def _zone(name, state="PLAYING", vol=30, grouped=False, title="", artist=""):
    track = sonos.TrackInfo(title=title, artist=artist) if title else None
    return sonos.ZoneState(name=name, transport_state=state, volume=vol, grouped=grouped, track=track,
                           reach=sonos._live())


def _row_text(line):
    return "".join(s.text for s in line)


def test_sonos_waiting_message_matches_what_it_is_doing():
    """Pinned speakers skip SSDP, so the panel mustn't call that discovery — and
    the collapsed and expanded views must not disagree about which it is."""
    sysm = sonos.SonosSystem()

    sysm.ctl._pinned = sonos._parse_speakers([{"ip": "1.1.1.1"}])
    sysm.ctl.zones = []  # ignore ambient config's own placeholder seeding
    assert sysm._waiting_message() == "Connecting..."
    assert _row_text(sysm.collapsed_lines(78)[0]) == "Connecting..."

    sysm.ctl._pinned = []
    sysm.ctl.zones = []
    assert sysm._waiting_message() == "Discovering speakers..."
    assert _row_text(sysm.collapsed_lines(78)[0]) == "Discovering speakers..."

    # A real failure outranks both.
    sysm.ctl.error = "no Sonos devices found"
    assert sysm._waiting_message() == "no Sonos devices found"


def test_sonos_unread_speaker_claims_no_state():
    """A speaker we couldn't read defaults to STOPPED at volume 0 — real-looking
    values we never fetched. Both rows must say so instead of rendering them."""
    sysm = sonos.SonosSystem()
    zone = sonos.ZoneState(name="Living Room")  # never contacted
    collapsed = _row_text(sysm._independent_row(zone, 78))
    assert collapsed.startswith("● ????")
    assert "Living Room (connecting...)" in collapsed
    assert "STOPPED" not in collapsed and "vol" not in collapsed
    expanded = _row_text(sysm._zone_row(zone, False, 78))
    assert "Living Room" in expanded and "● ????" in expanded
    assert "(connecting...)" in expanded and "%" not in expanded
    # Nothing on either row is bright: none of it is a reading.
    assert all(s.dim for s in sysm._independent_row(zone, 78))

    # Once we've read it and lost it past grace, the wording changes — those
    # dimmed values would be real last-known state, not defaults.
    dropped = sonos.ZoneState(name="Living Room", reach=sonos._live())
    for _ in range(base.GRACE_ATTEMPTS):
        dropped.reach.failed("No route to host")
    assert "(unreachable — No route to host)" in _row_text(sysm._independent_row(dropped, 78))

    # A live speaker is untouched.
    live = _zone("Kitchen", state="PLAYING", vol=25)
    assert "PLAYING" in _row_text(sysm._independent_row(live, 78))


def test_sonos_speakers_get_their_own_grace():
    """Speakers fail independently, so each carries its own reachability — and it
    has to survive across polls, or the grace counter resets every tick and the
    verdict never arrives."""
    ctl = sonos.SonosController()

    class FakeSpeaker:
        ip_address = "10.0.0.3"
        answering = True
        volume, mute = 31, False
        group = None  # ungrouped: _coordinator falls back to the device itself

        def get_current_transport_info(self):
            if not self.answering:
                raise OSError("No route to host")
            return {"current_transport_state": "PLAYING"}

        def get_current_track_info(self):
            return {"title": "Work Song", "artist": "Nat Adderley"}

        def get_queue(self):
            return []

    dev = FakeSpeaker()
    ctl._devices = [dev]
    ctl._poll_all()
    assert ctl.zones[0].transport_state == "PLAYING" and ctl.zones[0].online

    dev.answering = False
    ctl._poll_all()
    zone = ctl.zones[0]
    assert zone.online, "one missed read keeps the speaker's last state"
    assert zone.transport_state == "PLAYING", "and keeps the values themselves"

    for _ in range(base.GRACE_ATTEMPTS):
        ctl._poll_all()
    zone = ctl.zones[0]
    assert not zone.online
    assert sonos.offline_status(zone) == "unreachable — No route to host"

    # The same object accumulated the failures, rather than a fresh one per poll.
    assert ctl._reach["10.0.0.3"] is zone.reach


def test_sonos_a_persistently_failing_volume_read_still_gives_up():
    """volume/mute are live SoCo calls too, made after everything else in the
    read succeeds. Regression: `reach.succeeded()` used to run before them, so
    a speaker that always answers transport/track/queue but never volume kept
    resetting its own grace counter every poll and stayed "online" forever."""
    ctl = sonos.SonosController()

    class FlakyVolumeSpeaker:
        ip_address = "10.0.0.4"
        mute = False
        group = None

        def get_current_transport_info(self):
            return {"current_transport_state": "PLAYING"}

        def get_current_track_info(self):
            return {}

        def get_queue(self):
            return []

        @property
        def volume(self):
            raise OSError("No route to host")

    dev = FlakyVolumeSpeaker()
    ctl._devices = [dev]
    for _ in range(base.GRACE_ATTEMPTS):
        ctl._poll_all()
    zone = ctl.zones[0]
    assert not zone.online
    assert sonos.offline_status(zone) == "no route to host"


def test_midea_offline_unit_row_matches_the_card():
    """The collapsed row and the expanded card header say the same thing about a
    unit we can't see — the card's version was the honest one."""
    sysm = midea.MideaSystem()
    u = midea.MideaUnit(id=1, ip="10.0.0.9", name="Living Room")  # never reached
    collapsed = _row_text(sysm._unit_row(u, 78))
    assert collapsed == "● ????  Living Room (connecting...)"
    assert _row_text(sysm._header_row(u, False, 78)) == "  " + collapsed  # + cursor gutter
    assert all(s.dim for s in sysm._unit_row(u, 78))

    # Grace spent without ever reaching it: the row stops saying "connecting"
    # and names the reason instead.
    for _ in range(base.GRACE_ATTEMPTS):
        u.reach.failed("No Midea units responded on the LAN")
    assert "(no Midea units responded on the LAN)" in _row_text(sysm._unit_row(u, 78))

    # Contacted once, then lost: dimmed values are stale, not absent.
    seen = midea.MideaUnit(id=1, ip="10.0.0.9", name="Living Room", reach=midea._lost())
    assert "(unreachable)" in _row_text(sysm._unit_row(seen, 78))


def test_fully_grouped():
    assert sonos._fully_grouped([_zone("A", grouped=True), _zone("B", grouped=True)])
    assert not sonos._fully_grouped([_zone("A", grouped=True), _zone("B", grouped=False)])
    assert not sonos._fully_grouped([_zone("A", grouped=True)])  # single speaker isn't "grouped"
    assert not sonos._fully_grouped([])


def test_collapsed_height_dynamic():
    s = sonos.SonosSystem()
    s.ctl._pinned = []  # ignore any ambient config so the no-pins case is deterministic
    s.ctl.zones = []    # ...including the placeholders that config would have seeded
    # No state yet: 1 row while discovering, one row per pinned speaker otherwise.
    assert s.collapsed_height == 1
    s.ctl._pinned = sonos._parse_speakers([{"ip": "1.1.1.1"}, {"ip": "1.1.1.2"}])
    assert s.collapsed_height == 2
    # Ungrouped → one row per speaker; fully grouped → the 2-line summary.
    s.ctl.zones = [_zone("A"), _zone("B"), _zone("C")]
    assert s.collapsed_height == 3
    s.ctl.zones = [_zone("A", grouped=True), _zone("B", grouped=True)]
    assert s.collapsed_height == 2


def _row_text(line):
    return "".join(seg.text for seg in line)


def test_independent_row_layout_and_dimming():
    s = sonos.SonosSystem()
    s._name_w = len("Living Room")
    playing = s._independent_row(
        _zone("Living Room", "PLAYING", 35, title="Shake It Off", artist="Taylor Swift"), width=70)
    text = _row_text(playing)
    # Badge padded to the widest label, name padded to the column, song + right vol present.
    assert text.startswith("▶ PLAYING".ljust(sonos.BADGE_W) + "  Living Room  ")
    assert "Shake It Off ─ Taylor Swift" in text
    assert text.rstrip().endswith("vol 35")
    # Playing → song + volume are NOT dimmed.
    assert not any(seg.dim for seg in playing if "Shake" in seg.text or seg.text == "vol 35")
    # Paused → song + volume dim; the badge still carries its own colour.
    paused = s._independent_row(_zone("Kitchen", "PAUSED_PLAYBACK", 20, title="Damaged Goods"), width=70)
    dimmed = {seg.text: seg.dim for seg in paused}
    assert dimmed["vol 20"] is True
    assert any(seg.dim and "Damaged Goods" in seg.text for seg in paused)


def test_pending_popup_lists_unpinned():
    s = sonos.SonosSystem()
    assert s.pending_popup() is None
    s.ctl._new_devices = ["Bedroom", "Office"]
    popup = s.pending_popup()
    assert popup is not None
    body = "\n".join(popup.lines)
    assert "Bedroom" in body and "Office" in body
    # Dismissal acknowledges (clears) the alert.
    s.dismiss_popup()
    assert s.pending_popup() is None


# --- Roku --------------------------------------------------------------------


def test_fmt_ms():
    assert roku._fmt_ms("83000 ms") == "1:23"
    assert roku._fmt_ms("") == ""
    assert roku._fmt_ms("garbage") == ""
    assert roku._fmt_ms("0 ms") == "0:00"


def test_roku_badge():
    assert roku.badge("play") == ("▶ PLAYING", ui.BADGE_ACTIVE)
    assert roku.badge("pause") == ("⏸ PAUSED", ui.BADGE_IDLE)
    assert roku.badge("close") == ("■ IDLE", ui.BADGE_IDLE)


def test_roku_badge_standby_outranks_media_state():
    # A suspended Roku still reports a foreground app and a media state; the
    # power mode has to win, or the panel calls a sleeping box idle-on-the-menu.
    assert roku.badge("close", True) == ("● ASLEEP", ui.BADGE_IDLE)
    assert roku.badge("play", True) == ("● ASLEEP", ui.BADGE_IDLE)
    # Every label pads to the same width, so the detail column never shifts.
    assert len({len(f"{roku.badge(s, a)[0]:<{roku.BADGE_W}}")
                for s, a in [("play", False), ("pause", False), ("close", False), ("close", True)]}) == 1


def test_roku_device_asleep_modes():
    assert roku.RokuDevice(power_mode="Suspend").asleep
    assert roku.RokuDevice(power_mode="Ready").asleep
    assert not roku.RokuDevice(power_mode="PowerOn").asleep
    # DisplayOff is a TV playing with the screen off — active, not asleep.
    assert not roku.RokuDevice(power_mode="DisplayOff").asleep
    assert not roku.RokuDevice().asleep  # unknown/unfetched never reads as asleep


def test_roku_collapsed_line_asleep_shows_badge_only(monkeypatch):
    rk = _mock_roku(monkeypatch)
    rk.ctl.device = replace(rk.ctl.device, power_mode="Suspend")
    (line,) = rk.collapsed_lines(76)
    assert line[0].text.startswith("● ASLEEP")
    # The foreground app it still reports is a phantom — show nothing after the badge.
    assert "".join(seg.text for seg in line).strip() == "● ASLEEP"


def test_roku_power_refresh_is_throttled(monkeypatch):
    ctl = roku.RokuController(ip="192.0.2.1")
    ctl.mock = False
    fetched: list[str] = []

    def fake_get(endpoint, timeout=roku.HTTP_TIMEOUT):
        fetched.append(endpoint)
        return ET.fromstring("<device-info><power-mode>Suspend</power-mode></device-info>")

    monkeypatch.setattr(ctl, "_get_xml", fake_get)
    now = [1000.0]
    monkeypatch.setattr(roku.time, "monotonic", lambda: now[0])

    ctl._refresh_power()                       # first read goes through
    ctl._refresh_power()                       # immediately again: throttled
    assert fetched == ["device-info"]
    assert ctl.device.power_mode == "Suspend"

    now[0] += roku.POWER_POLL_INTERVAL + 0.1   # past the throttle window
    ctl._refresh_power()
    assert fetched == ["device-info", "device-info"]


def _mock_roku(monkeypatch):
    monkeypatch.setenv("HOME_CONTROL_MOCK", "1")
    system = roku.RokuSystem()
    system.poll(True)  # load fixture device/apps
    return system


def test_digit_apps_skip_lettered_shortcuts(monkeypatch):
    rk = _mock_roku(monkeypatch)
    digits = rk.digit_apps()
    # Mock fixture order, minus the lettered shortcut apps.
    assert [(d, name) for d, _, name in digits] == [
        ("1", "HBO Max"), ("2", "Spotify"),
    ]


def test_send_text_url_encodes_lit_keypress(monkeypatch):
    ctl = roku.RokuController(ip="192.0.2.1")
    ctl.mock = False
    posts: list[str] = []
    monkeypatch.setattr(ctl, "_post", lambda path: (posts.append(path), True)[1])
    ctl.send_text("a")
    ctl.send_text(" ")
    ctl.send_text("&")
    assert posts == ["keypress/Lit_a", "keypress/Lit_%20", "keypress/Lit_%26"]


def test_keyboard_mode_forwards_and_swallows_keys(monkeypatch):
    import curses

    rk = _mock_roku(monkeypatch)
    sent: list[str] = []
    monkeypatch.setattr(rk.ctl, "send_text", lambda ch: sent.append(ch))
    monkeypatch.setattr(rk.ctl, "key", lambda name: sent.append(f"<{name}>"))

    assert rk.handle_key(ord("\\")) and rk.mode == "keyboard"
    for ch in "hi":
        assert rk.handle_key(ord(ch))
    assert rk.typed == "hi" and sent == ["h", "i"]
    assert rk.handle_key(curses.KEY_BACKSPACE)
    assert rk.typed == "h" and sent[-1] == "<Backspace>"
    # 'q' must not fall through to shell globals (quit) — it's literal text now.
    assert rk.handle_key(ord("q")) and sent[-1] == "q"
    assert rk.handle_key(curses.KEY_UP) and sent[-1] == "<Up>"  # arrows still navigate
    assert rk.handle_key(27) and rk.mode == "remote"            # ESC exits, sends nothing
    assert sent[-1] == "<Up>"


def test_search_mode_buffers_locally_and_sends_once(monkeypatch):
    import curses

    rk = _mock_roku(monkeypatch)
    searches: list[str] = []
    sent: list[str] = []
    monkeypatch.setattr(rk.ctl, "search", lambda kw: searches.append(kw))
    monkeypatch.setattr(rk.ctl, "key", lambda name: sent.append(name))
    monkeypatch.setattr(rk.ctl, "send_text", lambda ch: sent.append(ch))

    rk.typed = "stale"
    assert rk.handle_key(ord("/")) and rk.mode == "search" and rk.typed == ""
    for ch in "the matrix":
        assert rk.handle_key(ord(ch))
    assert rk.handle_key(curses.KEY_BACKSPACE) and rk.typed == "the matri"
    assert sent == [] and searches == []      # nothing hits the device while typing
    assert rk.handle_key(ord("\n"))           # ⏎ fires exactly one search/browse
    assert searches == ["the matri"] and rk.mode == "remote"

    # ESC cancels without sending anything.
    rk.handle_key(ord("/"))
    rk.handle_key(ord("x"))
    assert rk.handle_key(27) and rk.mode == "remote" and searches == ["the matri"]

    # ⏎ on an empty/whitespace buffer sends nothing and stays in search mode.
    rk.handle_key(ord("/"))
    rk.handle_key(ord(" "))
    assert rk.handle_key(ord("\n"))
    assert rk.mode == "search" and searches == ["the matri"]


def test_captures_text_only_in_typing_modes(monkeypatch):
    rk = _mock_roku(monkeypatch)
    sent: list[str] = []
    monkeypatch.setattr(rk.ctl, "send_text", lambda ch: sent.append(ch))
    assert not rk.captures_text()          # remote mode: SPACE stays push-to-talk
    rk.handle_key(ord("a"))
    assert not rk.captures_text()          # apps mode too
    rk.handle_key(27)
    rk.handle_key(ord("\\"))
    assert rk.captures_text()              # keyboard mode: SPACE is a character
    rk.handle_key(ord(" "))
    assert sent == [" "] and rk.typed == " "
    rk.handle_key(27)
    rk.handle_key(ord("/"))
    assert rk.captures_text()              # search mode: SPACE is a character
    rk.handle_key(ord(" "))
    assert rk.typed == " " and sent == [" "]  # buffered locally, not sent


def test_controller_search_navigates_types_and_focuses_results(monkeypatch):
    ctl = roku.RokuController(ip="192.0.2.1")
    ctl.mock = False
    posts: list[str] = []
    monkeypatch.setattr(ctl, "_post", lambda path: (posts.append(path), True)[1])
    monkeypatch.setattr(roku.time, "sleep", lambda s: None)
    ctl._search_sync("a &b")
    # Keypress-driven: home rail → Search → type → focus results.
    # (ECP search/browse only reaches the app store on modern Roku OS.)
    assert posts == [
        "keypress/Home", "keypress/Left",
        *["keypress/Up"] * roku.SEARCH_RAIL_UPS,
        *["keypress/Down"] * roku.SEARCH_RAIL_DOWNS,
        "keypress/Select",
        "keypress/Lit_a", "keypress/Lit_%20", "keypress/Lit_%26", "keypress/Lit_b",
        *["keypress/Right"] * roku.SEARCH_RESULT_RIGHTS,
    ]


def test_clamp_scroll_keeps_cursor_visible():
    # cursor below window → scroll to show it at the bottom
    assert sonos._clamp_scroll(cursor=10, scroll=0, visible=5) == 6
    # cursor above window → scroll up to it
    assert sonos._clamp_scroll(cursor=2, scroll=5, visible=5) == 2
    # already visible → unchanged
    assert sonos._clamp_scroll(cursor=3, scroll=2, visible=5) == 2
