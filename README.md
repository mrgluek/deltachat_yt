# Delta Chat YouTube Bot

A simple Delta Chat bot that downloads YouTube videos and audio via `yt-dlp`. Designed to stay within email delivery limits (50 MB) and ensure maximum compatibility across all platforms.

## Features

- **Multi-Service Support:** Downloads from YouTube, **Yandex Music, PeerTube, Rutube, Dzen, OK.ru, Coub, Pinterest, SoundCloud, Imgur, Facebook, Vimeo, VK, vkvideo.ru, Twitter, Reddit, Instagram, TikTok, Twitch, Bilibili** and more via `yt-dlp`.
- **Automatic Transport Failover:** Automatically detects message delivery failures via raw core events, switches the primary active transport to a backup relay in round-robin fashion, and schedules a resend of the message using exponential backoff (5s, 10s, 20s, 40s...) via an asynchronous timer thread (up to a maximum of 10 attempts per message) to prevent infinite retry loops and CPU spikes.
- **Yandex Preview Resolution:** Automatically resolves Yandex Video Preview links (`yandex.ru/video/preview/...`) to their underlying source video links (e.g. Rutube, YouTube, etc.) and processes them, preserving original timestamp parameters (`?t=...`).
- **Track & Chapter Slicing:** Automatically detects tracklists and chapters from video metadata or descriptions (e.g. YouTube chapter lists and inline timestamps). Proposes track slicing (Track 1, Track 2, etc.) with exact track boundaries instead of arbitrary chunks, uses `yt-dlp --download-sections` for rapid range downloads without downloading the whole stream or re-encoding, and embeds track title, album, artist, and track numbers into tags.
- **Video/Audio Trimming:** Automatically trims downloaded video and audio tracks based on start time parameters (e.g., `?t=51`, `?t=1m20s`, or `&start=80`) present in the URL, downloading and sending only the requested section.
- **Video Downloads & Automatic Chunking (`/yt`):** Downloads video in MP4 with automatic multi-resolution fallback. Videos longer than 10 minutes are automatically offered in 10-minute chunks (`/yt_ID_0_600`) or chapter tracks to guarantee delivery within 50 MB size limits; chapters longer than 10 minutes are offered as video in equal parts of at most 10 minutes. Each delivered file's caption has clickable `▶️ Next part/track/chunk` links. If a section is still over 50 MB at the lowest resolution, the bot offers its two halves or the audio.
- **Audio Downloads (`/ytm`):** Audio longer than 60 minutes (without chapters) is offered in 10-minute parts (`Part 1/N`, `/ytm_ID_0_600`) with `▶️ Next part` links, keeping the original quality. Extracts audio as high-quality Opus with embedded metadata tags (Title, Artist, Album, Track Number, Cover Art, embedded plain-text `LYRICS`) and the original video URL embedded in the file's description/comment metadata tag. Direct stream-copied without re-encoding to preserve original audio quality.
- **Subtitles & Lyrics Extraction:** Automatically downloads official or auto-generated YouTube subtitles, embeds clean plain-text lyrics into the audio file, and generates synchronized `.lrc` karaoke files.
- **Navidrome / Subsonic Integration (`/ytms`):** Admin command to save downloaded tagged audio directly into a Navidrome music directory organized by Artist/Album/Title along with synchronized `.lrc` companion files for karaoke lyrics display, and immediately trigger a Subsonic REST API library scan (`startScan.view`). Seamlessly handles sliced tracks from long DJ sets and compilations. Long recordings without chapters are saved part by part as one album (`03 - Title.opus`, track 3/10), with a link to save the next part. A track that is already in the library is kept, not overwritten.
- **Jellyfin Integration (`/yts`):** Admin command to save a whole video (up to 720p, 2 GB, 1 hour; not the 50 MB / 30 min chat limits of `/yt`) into a Jellyfin library folder as `Channel/Year/Title [id].mp4` with an `.nfo` (title, description, date, channel), a thumbnail and subtitles, then ask Jellyfin to scan. Free disk space is checked first.
- **YouTube Music Optimization:** Automatically hides the video download button (`/yt`) for `music.youtube.com` links to treat them as audio-only. Automatically retries downloads and metadata fetches in cookie-less guest mode if cookie-based attempts fail (e.g., due to PO Token blocks or expired cookies).
- **Auto-Detection:** Automatically detects links in chat and provides download options with **video thumbnails** and estimated file sizes.
- **Fast Commands:** Use `/yt_VIDEOID` or `/ytm_VIDEOID` (for YouTube) or `/yt URL` (generic) for quick downloads.
- **Download by reaction:** react to a link preview with 📼 (also 🎬 📹) for the video or 💿 (also 🎵 🎧) for the audio, the same as tapping `/yt_ID` or `/ytm_ID`: same limits, queue, rate limit and permissions (the save buttons stay admin-only and are not reactions). The bot's own reactions and a second reaction on a download that is already running are ignored. The file comes as a reply to the preview and the preview is edited: the button you used becomes "✅ 📼 480p … sent below ⬇️", the other buttons stay. Delta Chat cannot replace the attachment of a sent message (an edit changes only its text), so the video cannot take the preview's place. Settings: `REACTION_VIDEO_EMOJI`, `REACTION_AUDIO_EMOJI`, `REACTION_EDIT_PREVIEW`.
- **Visual Progress:** Uses message reactions to show status:
  - ⏳ : Downloading started.
  - ⌛ : Downloaded, sending to chat.
  - ☑️ : Sent successfully.
  - ❌ : Error occurred.
  - ℹ️ : Already sent recently (Anti-spam).
- **Smart Limits & Security:**
  - Maximum video duration: 30 minutes.
  - Maximum audio duration: 60 minutes.
  - Maximum file size: **50 MB** (safe for email delivery after Base64 encoding).
  - Rate limiting: 1 download per minute per user (admin exempt); link info (the preview sent when someone pastes a link): 5 per minute per user and 10 per minute per chat. The same link shown again in the same chat within 10 minutes is sent without the thumbnail.
  - Global queue: at most 5 `yt-dlp` runs at the same time (downloads and link previews together, `MAX_CONCURRENT_YTDLP`), at most 4 local `ffmpeg` runs, 12 link-preview threads. A timed-out run is killed together with its `ffmpeg` and `deno` children.
  - Size caps beyond the 50 MB result: audio sources over 150 MB (cut-from-recording sources over 300 MB and 4 hours) are refused, and a download whose temporary directory grows past its cap is killed even when the server never announced a size.
  - Network guard: every address the bot or `yt-dlp` connects to (thumbnails, cover art, comment lookups, and each request, redirect and segment of a download) is resolved once, checked against private, loopback, link-local, carrier-grade NAT and Docker ranges (IPv4 and IPv6, including IPv4-mapped forms), and the connection is made to the checked address. A name that does not resolve is refused; only ports 80, 443 and 1024-65535 are reachable. TLS certificates are always verified. `ffmpeg` as started by `yt-dlp` is a wrapper (`ytguard/ffmpeg`) that refuses every network input except `http(s)` (no `rtsp://`, `tcp://`, `rtmp://`, ...) and accepts only ordinary media containers from the network; a source in an exotic container fails the section download (the bot then falls back to downloading the whole file and cutting it locally). As a second line of defence outside the container, block the Docker host and your internal networks in the firewall for this container (a `DOCKER-USER` rule or an egress-filtered network) and list the host's own public addresses in `BLOCKED_NETS`.
  - Handler-specific debouncing: Prevents race conditions and duplicate sends.
  - Smart Caching: Files are kept for 24 hours (max 2 GB) using safe MD5 hashes for URLs.
  - Anti-Spam: Prevents sending the same video to the same chat more than once every 10 minutes.
  - Disk Monitoring: Blocks downloads if server disk space is below 10%; warns admin at 20%.

## Commands

- `/yt <url>` - Download video from URL.
- `/yt_<video_id>` - Download video by ID.
- `/ytm <url>` - Download audio from URL.
- `/ytm_<video_id>` - Download audio by ID.
- `/ytms <url>` - Save audio to Navidrome library via Subsonic API (Admin only).
- `/ytms_<video_id>` - Save audio to Navidrome by ID (Admin only).
- `/yts <url>` - Save the video to the Jellyfin library (Admin only).
- `/yts_<video_id>` - Save the video to Jellyfin by ID (Admin only). In a link's listing the admin sees a second line with `Save to Jellyfin /yts_<id>` and `Save to Navidrome /ytms_<id>`, only in a private 1:1 chat.
- `/cookies` - Merge an attached Netscape `cookies.txt` into the bot's cookies (Admin only, private chat; put `/cookies` in the file's caption).
- `/stats` - View bot usage statistics. For the admin it also shows disk space and service status diagnostics for YouTube, Yandex Music, Navidrome and Jellyfin, and, only in a private chat with the bot, a block with the download channels (see "Channel statistics and alerts").
- `/help` - Show help message.
- `/initadmin` - Claim bot ownership (first time setup).
- `/donate` - Support the project.
- `/transports` - Show mail relays: relay used for sending, send queue, incoming status and storage (Admin only).
- `/addtransport` - Add a backup mail relay (Admin only).
- `/rmtransport <addr>` - Remove a mail relay (Admin only, private chat).

Relay selection and failover are handled by the Delta Chat core (2.61+): it keeps sending through the relay that last worked and moves to the next one only if it cannot connect, so the relay used for sending can differ from the account's main address. `/transports` shows which relay that is, the core's send queue, and per relay the incoming status, the last received message and mailbox storage. The former `/setprimary` and `/resilient` commands are deprecated and only reply with this explanation.

### Target-Specific Commands in Group Chats

In group chats where multiple bots are present, you can address this bot specifically to prevent other bots from responding. Append the `@yt` suffix to any command, for example:
- `/help@yt`
- `/stats@yt`

A plain `/help` sent in a group chat is answered in a private 1:1 chat with the sender, so several bots don't flood the group with help texts. Use `/help@yt` to show the help in the group itself.

## Deployment

### Prerequisites

- Docker and Docker Compose
- Optional: an email account for the bot (otherwise it creates its own chatmail account)

### Setup

1. Clone this repository.
2. Build the container:

   ```bash
   docker compose build
   ```

3. Configure email and admin (optional):

   Skip this step and the bot creates its account by itself at first start: the Delta Chat core (2.62+) picks the fastest chatmail relay from its built-in list and later adds further relays in the background.

   To choose the account yourself, initialize it with your email and password, or with `DCACCOUNT:server.tld` for an account on a specific chatmail relay:

   ```bash
   docker compose run --rm yt_bot python bot.py init bot-email@chatmail-example.com your_password
   docker compose run --rm yt_bot python bot.py init DCACCOUNT:server.tld
   ```

   Set the admin's cryptographic fingerprint (and, for display, the email address) on the server, or do it later in the bot chat with `/initadmin` (step 6). The admin is recognised by key only; an address alone does not make anyone admin, and `--email` is refused until a fingerprint is stored:

   ```bash
   docker compose run --rm yt_bot python set_admin.py --fingerprint 1234ABCD1234ABCD1234ABCD1234ABCD1234ABCD --email admin@yourdomain.com
   ```

4. Start the bot:

   ```bash
   docker compose up -d
   ```

5. Check the logs to get the QR code or link to add the bot (and, without step 3, the address of the account it created):

   ```bash
   docker compose logs -f
   ```

6. Add the bot in Delta Chat and send `/initadmin` in a private 1:1 chat to claim ownership.
   *(Note: For security reasons, sensitive commands such as `/initadmin`, `/addtransport` and `/rmtransport` can only be used in private 1:1 chats).*

7. Updates:
   Run `./update.sh` (e.g. from cron) to deploy the newest release: the highest `vX.Y.Z` tag, from GitHub or, when GitHub is unreachable, from the Forgejo mirror; `-f` rebuilds the container without changes. Commits on `main` that are not released yet are not deployed. In `.env.local`, `UPDATE_REF=v1.10.1` stays on that release (to roll back; remove it to follow new releases again), `UPDATE_REF=main` follows the branch, and `MONITOR_URL` pings a healthcheck on start, success and failure. Pushing a `vX.Y.Z` tag publishes the GitHub release with that version's `CHANGELOG.md` section.

### Container user and permissions

The bot runs as an unprivileged user (uid 10001 by default), with all Linux capabilities dropped, `no-new-privileges` and a process limit. `docker-entrypoint.sh` starts as root only to give `./data` (and the account directory `./data/ytbot`) to that user once and then drops privileges; later starts change nothing. The account directory is now mounted at `/home/bot/.config/ytbot` (it was `/root/.config/ytbot`); the host path `./data/ytbot` is unchanged.

- `BOT_UID` / `BOT_GID` in `.env` choose another uid. If the bot writes into a Navidrome music folder (`/ytms`) or a Jellyfin folder (`/yts`), the bot user needs write access there: the entrypoint does not touch that folder, so either `chown` it to the bot uid or set `BOT_UID` to its owner.
- `BOT_UID=0` runs the bot as root as before (capabilities stay dropped).
- Deno is installed from a pinned release with a SHA-256 check and `yt-dlp` is pinned in `requirements.txt`; bump both on purpose (the Dockerfile comment says how).
- `.env` is not copied into the image (`.dockerignore`).

### Releasing

Merge into `main`, then tag the merge commit and push the tag:

```bash
git tag -a vX.Y.Z -m "vX.Y.Z: ..." <commit> && git push origin vX.Y.Z
```

The tag must match `VERSION` in `bot.py` and have a `## [X.Y.Z]` section in `CHANGELOG.md`. The release workflow publishes the GitHub release, then sends the ntfy notification and the Home Assistant add-on update.

## Cookies, OAuth Token & Proxy (Age-Restricted & Yandex Music Content)

Some contents (such as age-restricted/VEVO videos, or Yandex Music tracks) require authentication or a premium subscription.

> [!IMPORTANT]
> **Yandex Music API Changes:** Yandex has permanently deprecated web-based session endpoints for downloading tracks. As a result, standard browser cookies are no longer sufficient to download tracks from Yandex Music. You **must** configure a Yandex OAuth token (`YANDEX_TOKEN`) instead.

### 1. Set Up Yandex Music OAuth Token
To authenticate Yandex Music downloads:
1. Run the interactive token generator tool inside Docker:
   ```bash
   docker compose run --rm yt_bot python get_token.py
   ```
2. Open the URL printed by the script in your web browser (make sure you are logged in to Yandex with a Plus subscription).
3. Enter the code shown in the terminal.
4. Copy the generated token and save it to your `.env` file:
   ```env
   YANDEX_TOKEN=your_oauth_token_here
   ```

### 2. Set Up YouTube Cookies
Export cookies from your browser (using the **"Get cookies.txt LOCALLY"** browser extension in **Netscape** format) while logged into YouTube, to download age-restricted or VEVO videos.

**With the bot (admin only):** in the private chat with the bot, attach the exported `cookies.txt` to a message and write `/cookies` as its caption. The bot merges the file into `data/cookies.txt` instead of replacing it: uploaded cookies replace or add the stored ones with the same domain, path and name, and for every YouTube/Google domain in the upload the old cookies of that domain that are missing from it are removed. Cookies of other services in the same file (Yandex, Instagram, ...) are not touched. The bot keeps the last 3 backups (`data/cookies.txt.bak-<time>`), deletes your message with the file and answers with counts per domain and whether YouTube sees a logged-in session. It works only in a private chat, only for the admin, and the file must start with `# Netscape HTTP Cookie File` and be at most 512 KB. Sending `/cookies` alone shows the usage.

**By hand (alternative):** save the file to the bot's data directory (this replaces the whole file, so keep cookies of other services in it):
```bash
cp cookies.txt ~/deltachat_yt/data/
```
The bot loads the cookies automatically; no restart is needed.

### 3. Verify Yandex Music Status
You can verify if the bot successfully logs in and has an active Yandex Plus subscription using the included diagnostic script:
- Run on host: `python3 check_yandex.py`
- Run inside Docker: `docker compose run --rm yt_bot python check_yandex.py`

### 4. Proxy Configuration (Bypass Geoblocking)
Since Yandex Music, Rutube, VK Video, and other Russian services are often geoblocked or throttled outside Russia/CIS (or when accessed from foreign datacenter IPs), you can configure dedicated routing for Russian services while keeping international services (YouTube, Instagram, etc.) fast or routed through a residential backup.

You can configure proxies in a `.env` file in the project directory (`http://` or `socks5://` URLs). The bot starts a small filtering proxy inside the container and points `yt-dlp` and `ffmpeg` at it; it validates every destination (public addresses only) and passes allowed connections on to the proxy configured here, telling it the checked IP address instead of the name. So the name is resolved by the bot, not by your proxy.
```env
# Global proxy for all downloads (YouTube, SoundCloud, etc.)
PROXY=socks5://user:password@ip:port

# Dedicated proxy for Russian services (VKontakte, VK Video, Rutube, Yandex, Dzen, OK.ru, Mail.ru)
RU_PROXY=http://user:password@ru_proxy_ip:port

# Yandex-specific proxy override (Optional; takes precedence over RU_PROXY for Yandex Music if specified)
YANDEX_PROXY=http://user:password@yandex_proxy_ip:port

# Backup proxy (Used as a fallback for YouTube/other downloads if primary connection/cookies fail, e.g. home router)
BACKUP_PROXY=http://user:password@backup_proxy_ip:port
```

**Order of download attempts (`DOWNLOAD_CONFIG_ORDER`).** By default the bot tries, in this order: the default proxy with cookies, the default proxy without cookies, the backup proxy without cookies, the backup proxy with cookies. Set `DOWNLOAD_CONFIG_ORDER` to a comma list to choose the attempts and their order:

| Name | Proxy used |
| --- | --- |
| `default+cookies`, `default` | `PROXY` (`RU_PROXY` / `YANDEX_PROXY` for Russian services; no proxy if none is set) |
| `direct+cookies`, `direct` | no proxy at all, even when `PROXY` is set |
| `ru+cookies`, `ru` | `RU_PROXY` (skipped when not set) |
| `backup+cookies`, `backup` | `BACKUP_PROXY` (skipped when not set) |

A name without `+cookies` sends no cookies. Names that are not in the list are ignored with a warning in the log; `+cookies` names are skipped when `data/cookies.txt` is missing; an empty or unset value keeps the default order. Example: `DOWNLOAD_CONFIG_ORDER=direct+cookies,ru+cookies` tries a direct connection with cookies, then the RU proxy with cookies, and never sends a cookie-less request. The YouTube line of `/status` checks the session through the first of these attempts that uses cookies.

**Per-channel switches (`DOWNLOAD_STREAM_RETRY`, `DOWNLOAD_SKIP_HLS`, `DOWNLOAD_SECTION_LOCAL`).** Three fixes for the RU proxy route, each set per channel with the names of `DOWNLOAD_CONFIG_ORDER` (`ru` and `ru+cookies` are two channels; unknown names are ignored with a warning). Unset or empty means the defaults: on for `ru` and `ru+cookies`, off for every other channel (`direct`, `backup`, ... behave as before); `none` turns a switch off everywhere.
- `DOWNLOAD_STREAM_RETRY=ru:1,ru+cookies:1`: when a video or audio download fails with a stream error (read timeout, "Got error", "Giving up", a stalled stream), the whole download is repeated once (up to 2) on the same channel with new page data, before the next channel is tried. Errors about the video itself, sign-in demands, 403, size limits and the 5-minute limit are never repeated. The failed first run is stored with the outcome `retried`, which `/stats` and the alerts do not count as a failure of the channel; the repeat stores the real outcome, so a request never has two failure rows for one stream error.
- `DOWNLOAD_SKIP_HLS=ru,ru+cookies`: yt-dlp runs with `--extractor-args youtube:skip=hls` (YouTube links), which saves the ten seconds the HLS manifest handshake wastes through the RU proxy. A live stream may lose its HLS formats on these channels.
- `DOWNLOAD_SECTION_LOCAL=ru,ru+cookies`: a video section (a time range or a chapter of `/yt_...`) on these channels is the normal download cut locally with ffmpeg, as the bot already did after a failed section; ffmpeg's own `--download-sections` is not run (it failed 12 of 12 times through the RU proxy). Audio sections were always cut locally and are not affected. The full download counts against the size limits as before.

### 5. PO Tokens (when YouTube says "Sign in to confirm you're not a bot")

Set `POT_PROVIDER=1` in `.env` and rebuild once (`docker compose up -d --build`). yt-dlp then gets Proof-of-Origin tokens from the bgutil provider built into the image (a Deno script that goes through the bot's filtering proxy; no extra container or port). It applies to every channel (direct, `PROXY`, `RU_PROXY`, backup) and works together with cookies, not instead of them. Empty or `0` turns it off (default). Check it with `docker compose exec -u bot yt_bot yt-dlp -v --extractor-args youtubepot-bgutilscript:server_home=/opt/bgutil/server --extractor-args youtube:player_client=web --simulate https://www.youtube.com/watch?v=jNQXAC9IVRw` (look for "Retrieved a gvs PO Token").

## Channel statistics and alerts

Every yt-dlp run (link info, video, audio, section) writes one row to the bot's SQLite database: time, channel (the names of `DOWNLOAD_CONFIG_ORDER`: `default+cookies`, `direct`, `ru+cookies`, `backup`, ...), kind, outcome, duration and the YouTube video id. No URL, chat, user, proxy address or cookie is stored. Rows are kept 30 days (one `DELETE` a day). Outcomes: `ok`, `signin` (YouTube's bot check), `stall`, `timeout`, `forbidden` (403), `ratelimit`, `geo`, `other`, and failures of the video itself (`private`, `unavailable`, `unsupported`, `live`, `members`, `copyright`, `size`), which are not counted in a channel's success rate, and `retried` (a stream error that was repeated on the same channel, see `DOWNLOAD_STREAM_RETRY`), which is not a failure either.

- **`/stats`**, from the admin in a private chat with the bot, ends with a monospace block per window (24 hours, 7 days): per channel the attempts, success %, median duration of successful attempts and the two most frequent failure classes, then how many requests failed on all channels. Other users, and the admin in a group, get `/stats` without it.
- **All routes failed:** when a request fails on every channel, the admin gets a message in their private chat (`ALERT_ADMIN_ON_ALL_FAILED`, default on). At most one per `ALERT_INTERVAL_MIN` (default 30 minutes); the next one says how many requests failed since the previous message and lists the reasons per channel. The verdict is made from all attempts of the request: if any channel says the video itself is the problem (private, unavailable, members only, live, unsupported, size limit), it is not a channel failure and nobody is alerted. Only YouTube requests count, and a file served from the cache never alerts. An address limit (`ratelimit`, "try again later") or a geo block (`geo`) is a channel failure, not a video failure.
- **Low success rate (off by default):** with `ALERT_CHANNEL_SUCCESS_MIN` set (for example `50`), a channel with at least 5 attempts in the last hour and a success rate below it is reported the same way, at most once per interval per channel. It has no memory of "already reported, still bad", so it is off until it reports state changes. It is checked at most every 5 minutes, only after a failed attempt.

## Navidrome / Subsonic Integration (`/ytms`)

The bot can save downloaded audio tracks (with all embedded tags and cover art) directly into your Navidrome music library and automatically trigger an instant library scan via the Subsonic REST API.

### 1. Configuration (`.env`)

Add your Navidrome connection details to `.env`. You can use either your plain password **or** a precomputed Subsonic MD5 token and salt (so your actual password is never stored):

**Option A: Using password**
```env
# Navidrome / Subsonic Server URL
NAVIDROME_URL=https://music.example.com

# Navidrome User & Password
NAVIDROME_USER=admin
NAVIDROME_PASSWORD=your_navidrome_password

# Target Music Folder inside the container (default: /music)
NAVIDROME_MUSIC_DIR=/music
```

**Option B: Using precomputed token + salt (no plaintext password)**
```env
# Navidrome / Subsonic Server URL
NAVIDROME_URL=https://music.example.com

# Navidrome User & Token
NAVIDROME_USER=admin
NAVIDROME_TOKEN=your_precomputed_md5_token
NAVIDROME_SALT=your_custom_salt

# Target Music Folder inside the container (default: /music)
NAVIDROME_MUSIC_DIR=/music
```

> [!TIP]
> **Generate Token & Salt:**
> To calculate `NAVIDROME_TOKEN` from your password without saving the password:
> ```bash
> python3 -c "import hashlib, secrets; salt = secrets.token_hex(8); pwd = input('Enter Navidrome password: '); token = hashlib.md5((pwd + salt).encode()).hexdigest(); print(f'NAVIDROME_SALT={salt}\nNAVIDROME_TOKEN={token}')"
> ```

### 2. Music Directory Mount (`docker-compose.override.yml`)

To mount your host's Navidrome music directory into the bot container without editing the tracked `docker-compose.yml`, copy the example override file:

```bash
cp docker-compose.override.yml.example docker-compose.override.yml
```

Edit `docker-compose.override.yml` to specify your music path:

```yaml
services:
  yt_bot:
    volumes:
      - /path/to/navidrome/music:/music
```

Then restart the container:

```bash
docker compose up -d
```

## Jellyfin Integration (`/yts`)

`/yts <url>` (admin only) downloads the best video up to 720p plus the best audio, merged to mp4, and saves it where Jellyfin can read it:

```
<JELLYFIN_MEDIA_DIR>/<Channel>/<Year>/<Title> [<video id>].mp4
                                      <Title> [<video id>].nfo          title, description, date, channel, YouTube id
                                      <Title> [<video id>]-thumb.jpg    thumbnail
                                      <Title> [<video id>].en.srt       subtitles, when the video has them (en, ru)
```

All names are cleaned (no `/`, no `..`), files are written under a temporary name and renamed, folders get mode 0755 and files 0644 so Jellyfin (another uid) can read them. A video that is already saved (same id) is skipped, never overwritten, and the reply says so. A time range in the link is ignored: the whole video is saved. Limits: 720p, 2 GB, 1 hour, no live streams, and the bot refuses to start when the Jellyfin folder has less than 10 GB free (all settable, see the table above). `/stats` and `/help` show whether Jellyfin answers and how much space is left.

### Bot side

1. Mount the folder in `docker-compose.override.yml` (see `docker-compose.override.yml.example`): `/path/to/jellyfin/media/yt:/jellyfin`.
2. Permissions: the bot user (uid 10001 by default, or `BOT_UID`) must be able to **write** that folder. The entrypoint does not touch it (same as `/music`): `chown` it to the bot uid, or set `BOT_UID` to its owner. Jellyfin only needs to read it: files come out 0644 and folders 0755 whatever the bot's umask.
3. Set `JELLYFIN_URL` (an address the bot container can reach, e.g. `http://jellyfin:8096` on a shared Docker network) and `JELLYFIN_API_KEY` in `.env`; `JELLYFIN_MEDIA_DIR` stays `/jellyfin` unless you mount elsewhere. Without URL and key the video is still saved; the reply then says the scan was not started.

### Jellyfin side

1. Mount the same folder into Jellyfin, read-only is enough (e.g. `/path/to/jellyfin/media/yt:/media/yt:ro`).
2. Dashboard > Libraries > Add library: type **Shows** or **Home videos & photos**, folder `/media/yt`. Enable "Enable real-time monitoring" (the fallback when the API scan fails) and, for Shows, the NFO metadata reader.
3. Dashboard > API keys > add a key for the bot and put it in `JELLYFIN_API_KEY`. The bot sends it only in the `X-Emby-Token` header of `POST /Library/Refresh` and never logs it.

If the scan call fails, the file is still saved and the reply says so; real-time monitoring or a manual scan then picks it up.

## Configuration & Environment Variables

| Variable | Description | Default |
| --- | --- | --- |
| `DISPLAY_NAME` | Custom display name for the Delta Chat bot profile. | `YT Bot` |
| `STATUS_TEXT` | Custom bio/status description for the Delta Chat bot profile. | `I download YouTube videos and audio. Send /help for commands.` |
| `PROXY` | HTTP/SOCKS proxy for media downloads. | *(empty)* |
| `RU_PROXY` | Proxy for Russian platforms (VK, Rutube, Yandex, etc.). | *(empty)* |
| `YANDEX_PROXY` | Proxy for Yandex Music (takes precedence over `RU_PROXY`). | *(empty)* |
| `BACKUP_PROXY` | Fallback proxy if the primary connection or cookies fail. | *(empty)* |
| `DOWNLOAD_CONFIG_ORDER` | Comma list of download attempts and their order, e.g. `direct+cookies,ru+cookies` (see the proxy section). | *(empty = default order)* |
| `DOWNLOAD_STREAM_RETRY` | Per channel: one repeat of a download on the same channel after a stream error, `name:count` list (count 0-2), e.g. `ru:1,direct:0`. `none` = off everywhere (see the proxy section). | *(empty = `ru:1,ru+cookies:1`)* |
| `DOWNLOAD_SKIP_HLS` | Channels that run yt-dlp with `--extractor-args youtube:skip=hls`, comma list of names. | *(empty = `ru,ru+cookies`)* |
| `DOWNLOAD_SECTION_LOCAL` | Channels where a section is the normal download cut locally instead of ffmpeg's `--download-sections`, comma list of names. | *(empty = `ru,ru+cookies`)* |
| `YANDEX_TOKEN` | Token for high-quality Yandex Music tracks. | *(empty)* |
| `MAX_CONCURRENT_YTDLP` | `yt-dlp` runs at the same time (downloads and link previews). | `5` |
| `REACTION_VIDEO_EMOJI` / `REACTION_AUDIO_EMOJI` | Emoji (comma-separated) that start the video / audio download when someone reacts to a link preview. Empty turns that reaction off. | `📼,🎬,📹` / `💿,🎵,🎧` |
| `REACTION_EDIT_PREVIEW` | `1`: a reaction-started download is sent as a reply to the preview and the preview is edited. `0`: a plain separate message, preview untouched. `/yt_ID` always sends a separate message. | `1` |
| `BOT_UID` / `BOT_GID` | User the container runs the bot as (see "Container user and permissions"). | `10001` / same as uid |
| `BLOCKED_NETS` | Extra addresses or networks the bot must never connect to: the host's own public IPs, other services reachable from the container (comma-separated). Private, loopback, link-local, CGNAT and Docker ranges are always blocked. | *(empty)* |
| `JELLYFIN_URL` / `JELLYFIN_API_KEY` | Jellyfin address and API key for the library scan after `/yts` (optional). | *(empty)* |
| `JELLYFIN_MEDIA_DIR` | Jellyfin library folder inside the container. | `/jellyfin` |
| `YTS_MAX_HEIGHT` / `YTS_MAX_BYTES` / `YTS_MAX_SECONDS` | Limits of `/yts`: video height, file size in bytes, duration in seconds. | `720` / `2147483648` / `3600` |
| `YTS_MIN_FREE_GB` | `/yts` refuses to start with less free space than this on the Jellyfin folder. | `10` |
| `YTS_TIMEOUT_SECONDS` | Time limit of one `/yts` download. | `3600` |
| `ALERT_ADMIN_ON_ALL_FAILED` | `1`: message the admin when a download fails on all channels (see "Channel statistics and alerts"). `0`: off. | `1` |
| `ALERT_INTERVAL_MIN` | At most one alert of each kind per this many minutes; the next one counts the failures in between. | `30` |
| `ALERT_CHANNEL_SUCCESS_MIN` | Soft alert when a channel's success rate in the last hour is below this percent (with at least 5 attempts). `0`: off. Off by default: a channel that is weak all day would repeat it every interval. | `0` |
| `DENO_PATH` | Path of the `deno` binary for `yt-dlp` challenges. | `/usr/local/bin/deno` |

`.env.example` lists every setting; `docker-compose.yml` passes exactly the variables in its `environment:` list, so a new setting must be added there too (a test checks this).

## Admin Management

You can also manage the administrator via the CLI:

```bash
docker compose exec yt_bot python set_admin.py --fingerprint YOUR_40_HEX_FINGERPRINT --email your@email.com
```

## Support

If you find this bot useful, consider supporting the developer:

- [Ko-fi](https://ko-fi.com/gluek)
- [Tribute](https://web.tribute.tg/d/IWb)

## License

MIT, see [LICENSE](LICENSE).
