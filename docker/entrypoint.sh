#!/bin/sh
# web | worker | any tapedeck command (e.g. `spotify-login`, `status`, `sync`)
set -e
case "$1" in
  web)
    exec uvicorn tapedeck.web.app:app --host 0.0.0.0 --port 8080 \
      --proxy-headers --forwarded-allow-ips='*' --no-server-header ;;
  worker)
    # YouTube changes often; a stale yt-dlp is the most common reason downloads stop working
    if [ "${YTDLP_AUTO_UPDATE:-1}" = "1" ]; then
      pip install -q --no-cache-dir -U "yt-dlp[default]" bgutil-ytdlp-pot-provider >/dev/null 2>&1 \
        && echo "yt-dlp $(yt-dlp --version)" || echo "yt-dlp update skipped (offline?)"
    fi
    exec tapedeck worker ;;
  *)
    exec tapedeck "$@" ;;
esac
