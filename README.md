# tapedeck

Turns your playlists into a tagged, self-hosted music library with a web player.

- **Sources:** YouTube channels and playlists, your Spotify account (playlists, Liked Songs), a Spotify data export, or CSV files. Spotify is only read for the track list; audio comes from YouTube.
- **Library:** each playlist gets its own folder. Tracks are tagged from MusicBrainz with covers and first-release years. Clipped rips are flagged, and lossless copies are fetched from the Internet Archive and (optionally) Soulseek.
- **Storage:** everything lives in an S3 bucket: the audio, the index and the app's state. To move hosts, copy `.env` and run `docker compose up -d`; the new host restores itself from the bucket.
- **Self-running:** a worker syncs every hour and retries what failed. It backs off when YouTube asks it to slow down and lists problems on the Status page.

## Quick start

```sh
git clone <this repo> tapedeck && cd tapedeck
cp .env.example .env        # set WEB_* and S3_*
docker compose up -d
```

Open http://localhost:8080, log in, and add sources under **Sources**.

Optional profiles:

```sh
docker compose --profile https up -d      # HTTPS via Caddy (set DOMAIN)
docker compose --profile soulseek up -d   # FLAC upgrades (set SLSK_*, SLSKD_URL, FLAC_UPGRADES=true)
```

## Sources

| Source | How |
|---|---|
| YouTube channel | paste `https://www.youtube.com/@name` (all of its playlists) |
| YouTube playlist | paste the playlist link |
| Spotify playlists / Liked Songs | connect your account (below), then **+ Spotify** |
| Spotify playlist | paste `https://open.spotify.com/playlist/…` (needs the connected account) |
| Spotify data export | Spotify → Account → Privacy → *Download your data*; upload the `.zip` |
| CSV | upload a CSV from Exportify, TuneMyMusic, etc. |

Each playlist is either **Own folder** (downloaded) or **Index only** (kept in the index but not downloaded: music you've already heard; suggestions skip it). Set this per source or per playlist.

## Spotify account (optional)

1. Create an app at https://developer.spotify.com/dashboard (Web API). The app owner needs Premium; an app can have up to 5 users.
2. Add the redirect URI `http://127.0.0.1:8888/callback`. Nothing needs to listen there.
3. Put the Client ID in `.env` as `SPOTIFY_CLIENT_ID` and restart.
4. In **Sources**, click **Connect Spotify** and approve. Paste the address your browser ends up at back into the page.

On the command line: `docker compose run --rm worker spotify-login`. If the app is on HTTPS, you can use `https://<domain>/api/spotify/callback` as the redirect URI and skip the paste.

Without a developer app, upload your Spotify data export instead.

## Configuration

`.env` covers the usual settings (see `.env.example`). For fine-tuning, copy `config/config.example.toml` to `config/config.toml`.

| Setting | Default | |
|---|---|---|
| `S3_PREFIX` | `music` | folder in the bucket; state goes in `<prefix>/.tapedeck/` |
| `SYNC_INTERVAL_MINUTES` | `60` | how often the worker syncs |
| `NIGHTLY_HOUR` | `3` | suggestions, levels, wish list |
| `INDEX_ONLY_PATTERNS` | | playlist titles to index but not download |
| `ARCHIVE_LOOKUPS` | `true` | lossless copies from the Internet Archive |
| `FLAC_UPGRADES` | `false` | Soulseek search (needs the `soulseek` profile) |
| `YOUTUBE_API_KEY` | | faster indexing of big channels |
| `YTDLP_AUTO_UPDATE` | `1` | keep yt-dlp current |

## Commands

```sh
docker compose exec worker tapedeck status
docker compose exec worker tapedeck sync          # one full cycle now (or "Sync now" in the app)
docker compose exec worker tapedeck sources add <url> [--mode folder|index_only]
docker compose exec worker tapedeck restore       # pull state + missing audio from the bucket
```

To supply your own lossless copy, put `<video id>.flac` in `<prefix>/.tapedeck/inbox/` in the bucket. The wish list is at `<prefix>/.tapedeck/wanted.csv`.

## Notes

- Run one deployment per bucket. A second one pauses until the first stops sending heartbeats.
- Downloading from YouTube may be against its terms where you live. Use this for music you have the right to keep.

## License

GPL-3.0 (see LICENSE)
