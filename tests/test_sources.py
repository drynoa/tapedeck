import json
import zipfile

from tapedeck import core
from tapedeck.sources import kind_of, resolve, spotify, youtube


def test_youtube_urls():
    assert youtube.is_youtube("https://www.youtube.com/@someone")
    assert youtube.is_youtube("https://www.youtube.com/playlist?list=PL123")
    assert not youtube.is_youtube("https://open.spotify.com/playlist/abc")


def test_spotify_urls():
    assert spotify.is_spotify("spotify:me") and spotify.is_spotify("spotify:liked")
    assert spotify.is_spotify("https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M?si=x")
    assert spotify.PLAYLIST_URL.search("https://open.spotify.com/intl-de/playlist/AbC123").group(1) == "AbC123"
    assert not spotify.is_spotify("https://www.youtube.com/@x")


def test_kind_rules():
    cfg = {"source": {"index_only_patterns": ["^listen"]}}
    assert kind_of("Listen 2024", "p1", "auto", cfg, {}) == "unthemed"
    assert kind_of("Night drives", "p2", "auto", cfg, {}) == "themed"
    assert kind_of("Night drives", "p2", "index_only", cfg, {}) == "unthemed"
    assert kind_of("Listen 2024", "p1", "auto", cfg, {"p1": "folder"}) == "themed"
    assert kind_of("x", "p3", "folder", cfg, {"p3": "skip"}) is None


def test_csv_exportify(tmp_path):
    f = tmp_path / "Road trip.csv"
    f.write_text("Track URI,Track Name,Artist Name(s),Album Name,Duration (ms),ISRC\n"
                 "spotify:track:1,Song A,Artist One;Guest,Album,215000,USABC1234567\n"
                 "spotify:track:2,Song B,Artist Two,,180500,\n")
    [(pid, title, tracks)] = spotify.read_csv(f)
    assert title == "Road trip" and pid.startswith("csv-")
    assert tracks[0] == {"artist": "Artist One, Guest", "title": "Song A", "album": "Album",
                         "duration": 215, "isrc": "USABC1234567", "spotify": "1"}
    assert tracks[1]["duration"] == 180 and tracks[1]["isrc"] is None


def test_spotify_export_zip(tmp_path):
    z = tmp_path / "my_spotify_data.zip"
    with zipfile.ZipFile(z, "w") as zf:
        zf.writestr("Spotify Account Data/Playlist1.json", json.dumps({"playlists": [
            {"name": "Mornings", "items": [{"track": {"trackName": "T", "artistName": "A",
                                                      "albumName": "L", "trackUri": "spotify:track:9"}},
                                           {"episode": {"episodeName": "pod"}}]}]}))
        zf.writestr("Spotify Account Data/YourLibrary.json", json.dumps({"tracks": [
            {"artist": "B", "album": "M", "track": "U", "uri": "spotify:track:8"}]}))
    out = {title: tracks for _, title, tracks in spotify.read_export(z)}
    assert out["Mornings"] == [{"artist": "A", "title": "T", "album": "L", "spotify": "9"}]
    assert out["Liked Songs"][0]["title"] == "U"


def test_resolve_scoring_prefers_topic_and_length():
    t = {"artist": "Artist", "title": "Song", "duration": 200}
    topic = {"title": "Song", "channel": "Artist - Topic", "duration": 201}
    live = {"title": "Artist - Song (Live)", "channel": "Fan", "duration": 260}
    cover = {"title": "Song cover", "channel": "Someone", "duration": 200}
    assert resolve.score(t, topic, 5) > 2
    assert resolve.score(t, live, 5) < 2
    assert resolve.score(t, topic, 5) > resolve.score(t, cover, 5)


def test_resolve_keys():
    assert resolve.key_of({"isrc": "usabc1"}) == "isrc:USABC1"
    assert resolve.key_of({"spotify": "x"}) == "sp:x"
    assert resolve.key_of({"artist": "Björk", "title": "Jóga"}) == "at:bjork joga"


def test_sources_seed_from_env(monkeypatch):
    core.SOURCES.unlink(missing_ok=True)
    monkeypatch.setenv("SOURCES", "https://www.youtube.com/@a spotify:liked")
    d = core.load_sources()
    assert [s["url"] for s in d["sources"]] == ["https://www.youtube.com/@a", "spotify:liked"]
    monkeypatch.setenv("SOURCES", "https://www.youtube.com/@other")
    assert len(core.load_sources()["sources"]) == 2      # the app owns the list after the first run


def test_resolve_length_mismatch_is_a_penalty_not_a_veto():
    t = {"artist": "The Band", "title": "Song", "duration": 213}
    topic = {"title": "Song", "channel": "The Band - Topic", "duration": 275}
    fan = {"title": "The Band - Song (1979)", "channel": "someone", "duration": 263}
    assert resolve.score(t, topic, 5) > 2 > resolve.score(t, fan, 5)
