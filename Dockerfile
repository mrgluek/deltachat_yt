FROM python:3.11-slim
WORKDIR /app
RUN apt-get update && apt-get install -y git ffmpeg curl unzip ca-certificates && rm -rf /var/lib/apt/lists/*

# Deno runs yt-dlp's JavaScript challenges. Pinned by version and checked against the release's
# SHA-256 (it used to be whatever the installer script served at build time). To update: change the
# version and both checksums (shasum -a 256 of deno-<arch>-unknown-linux-gnu.zip from the release page).
ARG DENO_VERSION=2.9.8
ARG DENO_SHA256_AMD64=e890975bc2549807bbcc0b584ffafda72cc7c93349dd99c80483dd784f6c4609
ARG DENO_SHA256_ARM64=d49596c20b9788cf8f5d8ddf644103d4bde56ed239753f0bdb92ba9361d51905
RUN set -eux; \
    case "$(dpkg --print-architecture)" in \
        amd64) target=x86_64; sha="$DENO_SHA256_AMD64" ;; \
        arm64) target=aarch64; sha="$DENO_SHA256_ARM64" ;; \
        *) echo "unsupported architecture" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/deno.zip "https://github.com/denoland/deno/releases/download/v${DENO_VERSION}/deno-${target}-unknown-linux-gnu.zip"; \
    echo "${sha}  /tmp/deno.zip" | sha256sum -c -; \
    unzip -q /tmp/deno.zip -d /usr/local/bin; \
    chmod 755 /usr/local/bin/deno; \
    rm /tmp/deno.zip; \
    deno --version

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

# PO tokens for yt-dlp (off unless POT_PROVIDER=1 in .env): the bgutil-ytdlp-pot-provider plugin (pip, in
# requirements.txt) calls this script, which runs YouTube's BotGuard under Deno. Script mode keeps it in this
# image, with no second container and no port: the script goes through the bot's filtering proxy like yt-dlp.
# The plugin and the script must be the same version. To update: change BGUTIL_VERSION and BGUTIL_COMMIT
# (git rev-parse of the tag) here and the plugin pin in requirements.txt.
ARG BGUTIL_VERSION=2.0.2
ARG BGUTIL_COMMIT=26475e9d3665b972c4aeb83b4dbaafcf64b88438
RUN set -eux; \
    git clone --quiet --single-branch --branch "${BGUTIL_VERSION}" https://github.com/Brainicism/bgutil-ytdlp-pot-provider.git /tmp/bgutil; \
    [ "$(git -C /tmp/bgutil rev-parse HEAD)" = "${BGUTIL_COMMIT}" ]; \
    mkdir -p /opt/bgutil; \
    cp -r /tmp/bgutil/server /opt/bgutil/server; \
    rm -rf /tmp/bgutil; \
    cd /opt/bgutil/server; \
    deno install --allow-scripts=npm:canvas --frozen; \
    chmod -R a+rX /opt/bgutil

# The bot runs as an unprivileged user. docker-entrypoint.sh starts as root only to give /app/data and
# the Delta Chat account directory to BOT_UID once, then drops privileges (BOT_UID=0 keeps root).
RUN useradd --uid 10001 --user-group --home-dir /home/bot --create-home --shell /usr/sbin/nologin bot \
    && chmod 1777 /home/bot \
    && mkdir -p /home/bot/.config/ytbot /app/data

COPY . .
# ytguard/ffmpeg is the ffmpeg that yt-dlp uses (--ffmpeg-location): it refuses non-http network inputs
RUN chmod 755 /app/docker-entrypoint.sh /app/ytguard/ffmpeg && ln -sf /usr/bin/ffprobe /app/ytguard/ffprobe

ENV HOME=/home/bot
ENV DENO_DIR=/tmp/deno
ENV PYTHONDONTWRITEBYTECODE=1
ENV DC_DB_DIR=/app/data
ENV DB_PATH=/app/data/ytbot.db
VOLUME /app/data
ENTRYPOINT ["/app/docker-entrypoint.sh"]
CMD ["python", "-u", "bot.py", "serve"]
