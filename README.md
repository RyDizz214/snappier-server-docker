# Snappier Server — Docker

A ready-to-run Docker setup for [Snappier Server](https://snappierserver.app),
the companion server for the **Snappier IPTV** app on Apple TV, iPhone and
iPad. Pre-built Linux images are published to GitHub Container Registry for
Intel/AMD (`amd64`) and ARM (`arm64`) — no building required.

> **Snappier Server is an add-on for the Snappier IPTV app, not a stand-alone
> player.** It records, gathers your channels, films and shows into one
> playlist, and supplies the TV guide. You watch everything in the Snappier
> IPTV app. Since CLI 2.0.4 the web dashboard no longer plays video in the
> browser; it is for setup and management only.

Ships Snappier Server CLI **2.0.7-15** and FFmpeg **9.0.1** on Ubuntu **26.04
LTS**. See
[CHANGELOG.md](CHANGELOG.md) for what changed and for upgrade notes.

Image versions follow upstream Snappier Server versioning: the image tag is the
version of the CLI inside it, with no numbers or suffixes added by this
project. A fix to this image alone is released under the current version, so
pulling the same tag again can bring a rebuilt image; CHANGELOG.md lists each
rebuild and its date.

---

## Install (5 minutes)

### 1. Install Docker on your Linux host

If you don't already have it: <https://docs.docker.com/engine/install/>

Docker Compose v2 is included with modern Docker installs.

### 2. Get the files

```bash
git clone https://github.com/rydizz214/snappier-server-docker.git
cd snappier-server-docker
cp example.env .env
```

### 3. Start it

```bash
docker compose pull
docker compose up -d
```

That's it. Your recordings will be saved to a new `data/` folder right next
to `docker-compose.yml`.

---

## Open the Web UI

The Web UI (dashboard) is where you set Snappier Server up and manage it:
providers, the TV guide, recordings and settings. It also walks you through
connecting the Snappier IPTV app. It does not play video; watch in the app.

On the **same machine** running Docker:

- Go to **<http://localhost:7429>** in a browser.

From a **different machine** (phone, laptop, another server):

The web UI isn't exposed to your network by default, for security. You have
two options:

- **Easy:** SSH into the Docker host and use `localhost:7429` there.
- **Better:** Put a reverse proxy (Nginx, Caddy, Cloudflare Tunnel) in front
  of the container and point it at `127.0.0.1:7429`.

---

## Find your API token

Snappier creates an API token the first time it starts. The easiest place to
see it is in the container's logs:

```bash
docker logs snappier-server | grep -i token
```

(It's also stored in `data/config.json`, and visible in the Web UI's
**Dashboard → Settings** once you can reach the UI.)

---

## What you get out of the box

Everything below is already in the image — no extra setup needed:

- **FFmpeg 9.0.1** (built from source with x264/x265/fdk-aac/vpx/opus).
  **You do NOT need to install FFmpeg on the host** — it's inside the
  container.
- **Recording optimisations:** HLS streams from H.264 sources are copied
  instead of re-encoded, catch-up (timeshift) extension, automatic retry if a
  remux fails.
- **Notifications:** a webhook that fires on every recording event. Plug in
  Pushover keys to get push notifications on your phone (see below).
- **Background helpers** that keep metadata tidy, monitor health, and cache
  provider data.
- **Comskip** for commercial detection on finished recordings, writing `.edl`
  sidecars that players use to skip breaks. Off by default — see below.

---

## Common things you'll want to set

Edit `.env` and uncomment / fill in these:

| If you want…                          | Set this in `.env`                                          |
|---------------------------------------|-------------------------------------------------------------|
| Your own timezone                     | `TZ=America/New_York` *(or any IANA zone)*                  |
| A different web port                  | `HOST_PORT=8080` *(default is 7429)*                        |
| Your IPTV provider's EPG (TV guide)   | `EPG_URLS_JSON=[{...}]` *(see comments in example.env)*     |
| Push notifications on your phone      | `PUSHOVER_USER_KEY=…` and `PUSHOVER_APP_TOKEN=…`            |
| Commercial skipping on recordings     | `ENABLE_COMSKIP=true` *(CPU-heavy; takes minutes per recording)* |
| Posters & descriptions in notifications | `TMDB_API_KEY=…` *(free key from themoviedb.org; enriches notification messages only — Snappier still records fine without it)* |

After any change to `.env`, restart:

```bash
docker compose up -d
```

---

## Add a VPN (optional)

If you want all IPTV traffic routed through a VPN, Snappier supports 40+ VPN
providers via [gluetun](https://github.com/qdm12/gluetun) (NordVPN, Mullvad,
ProtonVPN, PIA, Surfshark, AirVPN, and more).

1. Add your VPN settings to `.env`. Example for Mullvad over WireGuard:

   ```env
   VPN_SERVICE_PROVIDER=mullvad
   VPN_TYPE=wireguard
   WIREGUARD_PRIVATE_KEY=<paste-your-key>
   SERVER_COUNTRIES=Sweden
   ```

   The exact variable names for your provider are in the
   [gluetun wiki](https://github.com/qdm12/gluetun-wiki/tree/main/setup/providers).

2. Start with the VPN turned on:

   ```bash
   docker compose -f docker-compose.yml -f docker-compose.vpn.yml up -d
   ```

When gluetun is restarted or updated, Snappier keeps the old, dead network until
it is restarted too. `scripts/netns-watchdog.sh snappier-gluetun`, run on the
host as root (for example from a systemd service), does that for you.

Snappier Server 2.0.2 also has its own VPN/proxy setting (dashboard:
Settings → IPTV Provider → *Send provider traffic through a VPN or proxy*). It
is off by default. Use either that or the gluetun overlay above, not both —
turning it on under gluetun puts provider traffic through two tunnels.

---

## Where are my files?

Everything lives under `data/` beside `docker-compose.yml`:

```
data/
├── Recordings/     # Scheduled + live recordings
├── Movies/         # VOD movies
├── TVSeries/       # VOD series
├── PVR/            # Timer / PVR state
├── epg/            # Cached TV guide data
├── logs/           # All server + wrapper logs
└── config.json     # Snappier's own config (includes your API token)
```

Want them somewhere else? Set `DATA_DIR=/some/other/path` in `.env`.

---

## Basic commands cheat sheet

```bash
docker compose up -d           # start (detached)
docker compose down            # stop and remove containers
docker compose pull            # download the latest image
docker compose restart         # quick restart
docker compose logs -f         # follow the logs
docker logs -f snappier-server # just the Snappier container's logs
```

---

## Troubleshooting

<details>
<summary>I can't reach http://localhost:7429 from another device</summary>

The port is locked to `127.0.0.1` (localhost only) for security. Either:

- Use a reverse proxy (Nginx, Caddy, Cloudflare Tunnel) — recommended, gives
  you HTTPS too.
- Or edit `docker-compose.yml` and change `"127.0.0.1:${HOST_PORT:-7429}:8000"`
  to just `"${HOST_PORT:-7429}:8000"` to expose on all interfaces. **Only do
  this on a trusted network** — Snappier's built-in TLS is off by default.

</details>

<details>
<summary>Where's my API token?</summary>

Quickest:

```bash
docker logs snappier-server | grep -i token
```

Also visible in `data/config.json` and the Web UI's **Dashboard → Settings**.

</details>

<details>
<summary>Something broke — how do I reset?</summary>

```bash
docker compose down
docker compose pull
docker compose up -d
```

If you want to nuke the data too, delete the `data/` folder. **This wipes
your recordings** — don't do it unless you mean it.

</details>

---

## Advanced

<details>
<summary>Try the beta channel (pre-release)</summary>

Each upstream Snappier beta is published automatically as a pre-release image:
the same image as `latest`, with the beta Snappier CLI inside. To try it, add
this to `.env` (or use `beta-<version>` to pin one build):

```bash
SNAPPIER_IMAGE_TAG=beta
```

then run `docker compose pull && docker compose up -d`. To go back, remove the
line (or set `SNAPPIER_IMAGE_TAG=latest`) and run the same commands. Betas may
be unstable; each one's notes are on the GitHub pre-releases.

The `beta` branch holds the beta build source. Building it yourself needs the
two values in its `beta.version` file passed as `--build-arg`s.

</details>

<details>
<summary>Build the image yourself instead of pulling from GHCR</summary>

```bash
docker compose build
docker compose up -d
```

The Dockerfile handles both `amd64` and `arm64` automatically via Docker's
`TARGETARCH`. The FFmpeg build stage compiles the pinned version (9.0.1); pass
`--build-arg FFMPEG_VERSION=latest` to build the newest upstream stable
instead.

</details>

<details>
<summary>Use your host's FFmpeg instead of the built-in one</summary>

The built-in FFmpeg is fully featured and works on both Intel and ARM. Only
override it if you need hardware acceleration (NVENC, QuickSync) or a
vendor-patched FFmpeg. **x86-64 hosts only.**

```bash
docker compose -f docker-compose.yml -f docker-compose.host-ffmpeg.yml up -d
```

</details>

<details>
<summary>Turn on VPN + host FFmpeg at the same time</summary>

```env
# in .env
COMPOSE_FILE=docker-compose.yml:docker-compose.vpn.yml:docker-compose.host-ffmpeg.yml
```

Then just `docker compose up -d`.

</details>

<details>
<summary>Add extra minutes to catch-up downloads (workaround, needs nginx)</summary>

Catch-ups are cut at the programme's listed end, so a show that runs late or a
channel that is a minute behind loses its ending. Older versions of this image
could add a few minutes (`CATCHUP_BUFFER_MINUTES`). That stopped working with
CLI 2.0.7: Snappier Server now downloads through a relay of its own and FFmpeg
never sees the provider's link, so the setting has been removed.

If the Snappier app reaches your server through **nginx**, nginx can do it
instead. The app sends the catch-up link in a `POST /SaveCatchup` request, and
nginx can raise the length in that link before Snappier Server gets it.

**1.** Install nginx's Lua module. On Debian and Ubuntu:

```bash
sudo apt install libnginx-mod-http-lua
```

**2.** Save this as `/etc/nginx/lua/catchup-extend.lua`:

```lua
-- Ask the provider for a few more minutes on catch-up downloads.
-- Only the length inside the catch-up link changes. Anything unexpected is
-- passed on untouched.
local EXTRA = 5  -- minutes to add

local LINK = [[(\\?/timeshift\\?/[^/\\"]+\\?/[^/\\"]+\\?/)(\d{1,3})(\\?/)]]
          .. [[(\d{4})-(\d\d)-(\d\d)(:|%3A)(\d\d)-(\d\d)]]

-- Seconds since 1970 for a UTC date and time
local function epoch(y, mo, d, h, mi)
  y, mo = tonumber(y), tonumber(mo)
  if mo <= 2 then y, mo = y - 1, mo + 12 end
  local days = 365 * y + math.floor(y / 4) - math.floor(y / 100)
    + math.floor(y / 400) + math.floor((153 * (mo - 3) + 2) / 5) + d - 719469
  return days * 86400 + h * 3600 + mi * 60
end

local ok = pcall(function()
  if ngx.req.get_method() ~= "POST" then return end
  ngx.req.read_body()
  local body, note = ngx.req.get_body_data(), nil
  if body then
    body = ngx.re.gsub(body, LINK, function(m)
      local mins = tonumber(m[2])
      -- Never ask for time that has not aired yet
      local aired = math.floor(
        (ngx.time() - epoch(m[4], m[5], m[6], m[8], m[9])) / 60) - mins
      local add = math.max(0, math.min(EXTRA, aired))
      note = mins .. " + " .. add .. " min"
      return m[1] .. (mins + add) .. m[3] .. m[4] .. "-" .. m[5] .. "-"
        .. m[6] .. m[7] .. m[8] .. "-" .. m[9]
    end, "joi")
  end
  if note then ngx.req.set_body_data(body) end
  -- Do not log the link itself: it contains your provider login
  ngx.log(ngx.WARN, "catchup-extend: ", note or "no link found, not changed")
end)
if not ok then ngx.log(ngx.ERR, "catchup-extend: failed, not changed") end
```

**3.** In the `server` block you use for Snappier, add this next to your
existing `location /`:

```nginx
location = /SaveCatchup {
    client_body_buffer_size 256k;
    rewrite_by_lua_file /etc/nginx/lua/catchup-extend.lua;

    # Repeat the proxy_* lines of your own "location /" here, for example:
    proxy_pass http://127.0.0.1:7429;
    proxy_http_version 1.1;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
}
```

Use `https://` in `proxy_pass` if your `location /` does.

**4.** Check and reload:

```bash
sudo nginx -t && sudo systemctl reload nginx
```

Download one catch-up and look in nginx's error log. `catchup-extend: 60 + 5
min` means it worked. `no link found, not changed` means the request holds no
link of the kind below, and the download has its normal length.

Good to know:

- It handles links of the form `/timeshift/<user>/<password>/<minutes>/<date>/`,
  the usual Xtream Codes format.
- It only works when the app connects through nginx, not directly to the
  server's port.
- The start time in the link is read as UTC. If your provider's clock is ahead
  of UTC, a show that ended very recently can get fewer extra minutes.
- This is a workaround, not a feature of Snappier Server. If a later version
  adds its own catch-up padding, remove it, or you get both.

</details>

<details>
<summary>Full variable reference</summary>

See [`example.env`](example.env) — every supported variable is documented
inline.

</details>

---

## License

See upstream Snappier Server licensing at <https://snappierserver.app>. This
repository contains only the Docker packaging, wrappers, and helper scripts.
