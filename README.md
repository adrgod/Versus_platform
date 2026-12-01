# Deploy on a NAS with Docker Compose (HTTPS)

This setup prepares the library for browser access away from home
(for example on a work device where you cannot install a VPN). The target is
UGREEN DXP4800 Plus on UGOS Pro 1.21.1.0016. Docker/Caddy are unavailable on
the development machine: image builds, gateway configuration and these NAS
instructions have not been verified end to end. Check each result as you go.

The stack has two containers. `app` (Django/Gunicorn) has **no published
port**; only `gateway` (Caddy) is reachable and terminates HTTPS. Never add a
`ports:` entry to `app`, and never forward the NAS admin UI, SSH or SMB ports.

Follow the stages in order. Do not give anyone else an account until stage 4
is finished: before that, the site has no publicly trusted HTTPS.

## 1. Prepare `.env`

On the NAS, in the project folder (`docker` CLI over SSH, or the UGOS Docker
app's project view):

```sh
cp .env.example .env
chmod 600 .env
python3 -c 'import secrets; print(secrets.token_urlsafe(50))'   # paste as DJANGO_SECRET_KEY
```

- `DJANGO_SECRET_KEY` and `MUSIC_PATH` are required; Compose refuses to start
  without them. `MUSIC_PATH` is the absolute folder path as the NAS shell sees
  it (find it with `ls` over SSH), not an SMB URL or a PC drive letter. It
  must already exist.
- `chmod 600` limits who can read `.env` on a normal Linux filesystem, but
  UGOS shared-folder permissions/ACLs may still grant access. Keep the project
  in a folder only your NAS account can open, and never commit `.env`.
- Optional: `DISCOGS_TOKEN`, `GEMINI_API_KEY`. Put secrets only in `.env`;
  they are passed at runtime and are not baked into the image.
- Check the file without printing secrets: `docker compose config --quiet`
  (no output means it is valid). Do not run plain `docker compose config` or
  share its output: it renders the secret.

## 2. Private preview on the NAS itself (loopback, test certificate)

The defaults in `.env.example` bind the gateway to `127.0.0.1` and use
`Caddyfile.local`, which issues a certificate from Caddy's own **private,
untrusted** CA (`tls internal`).

```sh
docker compose build
docker compose up -d
docker compose logs -f app        # wait for Gunicorn; Ctrl-C to stop following
docker compose exec app python manage.py createsuperuser
curl -kI https://localhost:8443/  # on the NAS only; -k is acceptable here because it is loopback
```

Startup applies migrations and collects static files every time (static
files are rebuilt in the image, not kept in a volume). The superuser is the
owner/admin account.

**Users and permissions.** Create other accounts in `/admin/` as ordinary
users: leave *Staff status* and *Superuser status* off. Add a user to the
**Library Editors** group only if they should manage the catalogue (import,
lookups, tag edits); listeners without the group can browse, play, rate and
keep history. Superusers always have editor rights.

**Editing tags (optional).** Music is mounted read-only. Edit Tags writes to
the real files, so only if you want it, change `read_only: true` to `false`
for the music mount in `compose.yaml` and give UID/GID `10001:10001`
read/write access to that folder. Back up the music first.

## 3. Private test from your own device on the LAN

1. Find the NAS LAN address in its network settings or your router's device
   list (UGOS menu names have not been verified). In `.env` set:

   ```sh
   MUSIC_HOST=192.168.1.50                 # your NAS LAN IP
   MUSIC_ORIGIN=https://192.168.1.50:8443
   GATEWAY_BIND_IP=192.168.1.50
   ```

   If `8080`/`8443` are already used on the NAS (`ss -tlnp | grep -E ':8080|:8443'`),
   change `HTTP_PORT`/`HTTPS_PORT` and the port in `MUSIC_ORIGIN`.
   Then `docker compose up -d`. In preview stages, use the full HTTPS URL
   including `:8443`; the automatic HTTP redirect assumes external port 443.
2. The certificate is from Caddy's private CA, so browsers will warn. That is
   expected and is why no real users may be invited at this stage. Copy only
   the CA's **public** certificate (never anything under `.../private/` or
   `*.key`):

   ```sh
   docker compose cp gateway:/data/caddy/pki/authorities/local/root.crt ./caddy-local-root.crt
   openssl x509 -in caddy-local-root.crt -noout -fingerprint -sha256
   curl --cacert caddy-local-root.crt -I https://192.168.1.50:8443/
   ```
3. To use a browser, do it only on a personal device you control: either
   import `caddy-local-root.crt` as a trusted authority after checking the
   fingerprint matches, or skip browser testing until stage 4. **Never**
   install this CA or click through certificate warnings on a work device.
   Remove the CA from your device when you finish testing.

## 4. Public HTTPS (needed for work devices)

**Gate: stop here unless all of these are true.**

- You have a domain or DDNS hostname (for example from your registrar or a
  DDNS service) pointing at your home public IP. Verify any NAS-provided DDNS
  option on your firmware rather than assuming it exists.
- Your router's WAN address is a real public IP. Compare the router's WAN IP
  (router status page) with the address shown by an "what is my IP" site;
  do not paste either anywhere public. If the WAN IP is in `10.0.0.0/8`,
  `172.16.0.0/12`, `192.168.0.0/16` or `100.64.0.0/10` (CGNAT), or differs
  from the public one, investigate CGNAT or double NAT before continuing.
  Double NAT may be resolved on routers you control; ISP CGNAT generally needs
  an ISP-provided public IP or a suitable gateway/tunnel. Tunnels (Cloudflare Tunnel etc.) are **not**
  supported by the current config: the app trusts exactly one proxy hop, so
  a tunnel would need an adapted and re-verified client-IP policy, and the
  tunnel provider's terms on audio streaming must be checked.
- Ports 80 and 443 are not already forwarded to something else, and the
  router can forward external `80 → NAS:8080` and external `443 → NAS:8443`
  (TCP). Port 80 is needed for certificate issuance and the HTTPS redirect.

Then:

1. In `.env`:

   ```sh
   MUSIC_HOST=music.example.com
   MUSIC_ORIGIN=https://music.example.com      # no :8443, clients use 443
   GATEWAY_BIND_IP=192.168.1.50                # NAS LAN IP
   CADDY_CONFIG=./Caddyfile
   DJANGO_HSTS_SECONDS=0
   ```
2. Add the two router forwards above, then `docker compose up -d` and
   `docker compose logs gateway` until Caddy reports the certificate was
   obtained.
3. Verify from your own phone **on mobile data** (not home Wi-Fi):
   `https://music.example.com` must load with no certificate warning, and
   `http://` must redirect to `https://`. Test login, seeking, logout, and
   listener rejection of edit actions. Only then try the work device.
   Inspect `docker compose logs gateway`: `request.remote_ip` must show the
   connecting device's public IP (LAN IP for LAN tests), not the same Docker
   gateway IP for every device. If Docker/NAS networking hides all client IPs,
   stop public rollout and fix that boundary before relying on per-IP lockouts.
   Logs contain IPs and requested paths; keep them private.
4. HSTS stays `0` on purpose until trusted HTTPS is confirmed working. After
   that, set `DJANGO_HSTS_SECONDS=3600` and `docker compose up -d`. The app
   never sends `includeSubDomains` or `preload`; do not add them.

## Playback capacity

The app uses one worker and 16 request threads. A slow audio transfer occupies
one thread, so enough concurrent slow players can still make the site unresponsive.
This is for a small trusted group, not a public streaming service. Test several
simultaneous mobile streams and seeking on the NAS before sharing it. Do not add
workers/replicas to work around this: background jobs use process-local locks.
Larger-scale service needs authenticated media offloading and load testing.

## Accounts and login protection

- There is no built-in MFA. Use a long unique password for the admin
  account, and consider not sharing the site more broadly until MFA (or an
  authenticating proxy) is added.
- Logins lock for 15 minutes after five failures from the same IP **or**
  against the same username from any IP (a stranger can therefore lock a
  known username for 15 minutes). Unlock early with:

  ```sh
  docker compose exec app python manage.py axes_reset_username USERNAME
  docker compose exec app python manage.py axes_reset_ip 203.0.113.7
  docker compose exec app python manage.py axes_reset      # everything
  ```
- This limits password guessing; it does not protect against volumetric
  floods (DoS). If that happens, remove the router forwards.
- No email is configured and there is no "forgot password" page. Users can
  change their own password at `/accounts/password_change/`; an admin resets
  one with `docker compose exec app python manage.py changepassword USERNAME`.

## Backup and restore

The `app_data` volume holds the SQLite database (catalogue, users, groups,
history, login-lockout records), lookup caches and tag-write logs.
`caddy_data` holds certificates and the local CA. Music is not in a volume.
Volume names are prefixed with the project name: `versus_app_data`,
`versus_caddy_data`.

Let imports, lookups and tag writes finish, then stop the stack:

```sh
docker compose stop
mkdir -p backups
docker run --rm -v versus_app_data:/data:ro -v "$PWD/backups":/backup alpine \
  tar czf /backup/app_data-$(date +%Y%m%d).tgz -C /data .
docker run --rm -v versus_caddy_data:/data:ro -v "$PWD/backups":/backup alpine \
  tar czf /backup/caddy_data-$(date +%Y%m%d).tgz -C /data .
docker compose start
```

Keep backups private (`caddy_data` contains private keys) and off the NAS too.

Restore only after taking a fresh backup and verifying the selected archive
(`tar tzf backups/app_data-YYYYMMDD.tgz`). Replace `YYYYMMDD` below. This
explicitly empties the app volume before restoring, including newer files
and journals, so use it only when deliberately rolling back:

```sh
docker compose stop
docker run --rm -v versus_app_data:/data -v "$PWD/backups":/backup:ro alpine \
  sh -c 'tar tzf /backup/app_data-YYYYMMDD.tgz >/dev/null && find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} + && tar xzf /backup/app_data-YYYYMMDD.tgz -C /data && chown -R 10001:10001 /data'
docker compose start
```

Never run `docker compose down -v`: it deletes the volumes. `docker compose
down` (without `-v`) is safe.

To bring in an existing local catalogue instead, see the note at the end of
the next section: its stored absolute music paths must match the container's.

## Updating

```sh
docker compose stop                    # after active jobs finish; take a backup
# Update project sources using your normal transfer method (or git pull if configured).
docker compose build --pull
# Throwaway container: no production volumes, ports, proxy headers or secrets.
docker run --rm --network none -e DJANGO_DEBUG=true -e DJANGO_HTTPS=false \
  -e DJANGO_TRUST_PROXY=false -e DJANGO_SECRET_KEY=isolated-test-only \
  versus-app python manage.py test library versus_site.tests
docker compose up -d
```

The image name `versus-app` comes from project `versus` and service `app`;
confirm it with `docker compose images` if you override the project name.
The throwaway container tests application/security code. The repository's
`versus_site.test_deployment` also checks files deliberately excluded from the
image; run the full `python manage.py test` in a development checkout with
PyYAML installed to include Compose structure tests (otherwise those skip).
Dependencies are pinned in `requirements.txt`; to update them, change it,
rebuild and rerun the tests. If tests fail, do not run `up`; the old
containers keep the previous image until replaced.

# Run with Docker (standalone, this computer only)

For local use only. This exposes plain HTTP on `127.0.0.1` and must not be
port-forwarded or exposed beyond this computer; use the Compose deployment
above for anything else.

From the project directory (Docker must be installed and running):

```sh
docker build -t versus-platform .
export DJANGO_SECRET_KEY="$(python3 -c 'import secrets; print(secrets.token_urlsafe(50))')"
docker run -d --name versus-platform \
  -p 127.0.0.1:8000:8000 \
  -e DJANGO_SECRET_KEY \
  --mount type=volume,source=versus-data,target=/app/db \
  --mount type=bind,source="/absolute/path/to/music",target=/music,readonly \
  versus-platform
docker exec -it versus-platform python manage.py createsuperuser
```

Replace `/absolute/path/to/music` with your music folder, then open
<http://localhost:8000>. Keep the generated secret in a secure place and reuse it
when recreating the container. Startup applies migrations and collects static files;
Gunicorn serves the app and WhiteNoise serves CSS/JavaScript with debug disabled.
View startup errors with `docker logs versus-platform`.

- The `versus-data` volume persists the SQLite database, lookup caches and tag-write
  logs across container replacements. Do not delete it unless you want to erase that data.
  A new volume starts with an empty catalogue; your existing local database is not copied.
- Music is mounted read-only for safe browsing/import/playback. Remove `,readonly`
  to enable **Edit Tags**, which changes the actual host files. The container runs
  as UID/GID `10001:10001`; bind-mounted files need matching read/write permissions.
  If you bind-mount `/app/db` instead of using a named volume, that directory must
  also be writable by `10001:10001`.
- `config.docker.json` is the credential-free default, restricted to `/music`.
  To customize it, copy it to a private file and add
  `--mount type=bind,source="/absolute/path/to/config.json",target=/app/config.json,readonly`
  to `docker run`. Use container paths, and set your contact in `enrichment.user_agent`
  before MusicBrainz lookups. Pass API tokens at runtime using `-e DISCOGS_TOKEN`
  or `-e GEMINI_API_KEY` after exporting them; never put secrets in `config.docker.json`.
- For Ollama on Docker Desktop, the default uses `host.docker.internal:11434`.
  On Linux, add `--add-host=host.docker.internal:host-gateway` and ensure Ollama
  accepts connections from the container, or configure a reachable `insights.ollama_url`.
- Keep one container and one Gunicorn worker: background-job state and locks live
  in one process, and SQLite is not intended here for multi-replica deployment.
  Let imports/enrichment/tag writes finish before stopping or recreating the container.
- Do not change `DJANGO_ALLOWED_HOSTS` or expose this container to reach it
  from other devices: use the Compose deployment above, which configures
  HTTPS, secure cookies and the trusted proxy.
- Existing catalogues store absolute music paths. To reuse one, stop the old app,
  back up the database, copy it into the volume as `/app/db/db.sqlite3` (owned by
  `10001:10001`), and mount music at the original absolute paths with a matching
  private config. Mounting it at `/music` instead requires a fresh import; don't
  rewrite the original database in place.

# Jira Board
https://adrianogodinho-1792274415428.atlassian.net/jira/software/projects/VSP/boards/2?filter=&groupBy=none

# Actions and their names

The same four names are used on every page, in messages and in the commands below:

| Action | What it does | Where |
| --- | --- | --- |
| **Import Data** | Scans the source folder and brings new music into the catalogue (reads every file's MP3 tags). | Overview |
| **Edit Tags** | Change tags by hand: album tags plus a table of every track, or an artist's name, country and formed year. Written to the MP3 files on Save. | Artist and album pages |
| **Read Local MP3 Tags** | Reads the MP3 tags (and folder/file-name details) of one artist's or album's files again. | Artist and album pages |
| **Lookup MusicBrainz** | Looks artists and albums up on MusicBrainz and fetches missing album covers from the Cover Art Archive. | Lookup & Enrich page, artist and album pages |
| **Lookup MetalArchives** | Reads metal-archives.com's public pages (it has no API; one request every 2 s, cached): country, formation year, genre, label, release year and cover. Only fills gaps: tags and MusicBrainz win, existing covers are kept. If the site answers 403 (it sits behind Cloudflare) the run stops and says so. | Lookup & Enrich page, artist and album pages |
| **Lookup Discogs** | Official Discogs API: producer, engineer, studio, artwork and composer credits, plus year and label. Needs a free personal token (discogs.com/settings/developers) in the `DISCOGS_TOKEN` environment variable or `enrichment.discogs_token` in `config.json` (don't commit it). Fills only what tags and MusicBrainz left empty. | Lookup & Enrich page, artist and album pages |
| **Enrich Data with AI** | Reads .txt/.nfo/.pdf notes and lyrics, then lets a local AI model extract facts. | Lookup & Enrich page, artist and album pages |

A batch is named after the closest `YYYYMMDD` folder above the files (e.g. "Batch 13 Oct 2026"), whatever
the layout below it. Empty tags are filled from the folders when the path is
`YYYYMMDD/LABEL/ARTIST - ALBUM/[CD1/]01 - Title.mp3` (most common; `_-_` also works) or
`YYYYMMDD/LABEL/ARTIST/ALBUM/[CD1/]01 - Title.mp3`.

When changed tags turn an album or artist into a new catalogue entry (name, year, label or artist changed),
everything the old entry had is carried over to the new one: online details, AI enrichment, liner notes,
lyrics, cover, batch and first-loaded date.

# Lookup MusicBrainz (MusicBrainz)

`python manage.py enrich_library` (or **Lookup MusicBrainz** on the **Explore → Lookup & Enrich** page, or on an artist or album page) looks artists and albums up on
[MusicBrainz](https://musicbrainz.org): free, no API key. Per artist it stores genres, country, formation
year, line-up with instruments and years, discography (studio albums/EPs with release dates) and rating. Per
album: genres, first release date, release type, rating, studios, producers, engineers, artwork credits,
album musicians and label. MP3 tags and the tag-derived columns are never changed; online data lives in
`ArtistProfile`, `AlbumProfile` and the `Facet` link tables, each link recording its source.

- Options: `--refresh` (look everything up again), `--artist NAME` (repeatable), `--no-cache`.
- Set `enrichment.user_agent` in `config.json` to include your contact (MusicBrainz asks for it).
- Rate limit: about 1 request/second, so a first run takes ~3–5 s per album. Answers are cached in `db/musicbrainz_cache/`.
- Wrong or missing matches can be fixed on the Lookup & Enrich page by pasting a MusicBrainz link.
- **Explore** (`/explore/`) filters the library by any combination of tags (OR within a group, AND across
  groups). **Decades** (`/explore/decades/`) ranks albums per decade (XXX0–XXX9) by rating.

# Enrich Data with AI (liner notes, lyrics and band history, local model)

`python manage.py enrich_notes` (or **Enrich Data with AI** on the Lookup & Enrich page, or on an artist or album page):

- Reads `.txt`, `.nfo` and `.pdf` files anywhere in each album folder (above `CD1`/`Disc 2` folders) and
  shows them on the album page. A "Release date: …" line is picked up when the tags have no year.
- Lyrics per track: the MP3 lyrics tag (USLT), else `<track>.lrc` / `<track>.txt` beside the MP3, else
  [LRCLIB](https://lrclib.net) (free, no key; `--no-online-lyrics` to skip). Shown on the album page.
- A local [Ollama](https://ollama.com) model extracts album keywords, moods, lyric themes and band history:
  members joining/leaving/dying, splits, hiatuses, reunions, with the reason (parenthood, drugs, emigration,
  war…) and hiatus length. Each history item keeps the quote it came from; keywords not found in the text
  and events without a matching quote are dropped. All of it is browsable in **Explore**.
- Configure `insights` in `config.json`: `ollama_url` (can be another machine, e.g. `http://my-mac.local:11434`)
  and `model` (default `qwen3:8b`, install with `ollama pull qwen3:8b`). Without a reachable model, notes and
  lyrics are still read; facts are extracted on a later run. Unchanged text is never sent to the model twice.
- Online alternative: set `"provider": "gemini"` under `insights` (optionally `"gemini_model"`, default
  `gemini-3.6-flash`) and put a key from [Google AI Studio](https://aistudio.google.com/apikey) in the
  `GEMINI_API_KEY` environment variable (preferred) or `insights.gemini_api_key`. Calls are spaced out for the free
  tier's rate limit. On the free tier Google may use what you send to improve its products, so notes and lyrics
  leave your machine; remove `provider` to go back to Ollama.
- Options: `--refresh`, `--artist NAME`, `--no-extract`, `--no-online-lyrics`. Needs `pypdf` (in requirements.txt).

# Steps on the Roadmap

## PHASE 1 — MUSIC LIBRARY SCANNER
- Create a Git repository for the project
- Set up a Python virtual environment
- Recursively scan the main music folder and all YYYYMMDD subfolders
- Read MP3 metadata using Mutagen
- Extract:
- Artist
- Album
- Track title
- Track number
- Year
- Genre
- Album artist
- Label (if available)
- Embedded artwork
- Store the file path and metadata
- Identify missing/incomplete tags
- Produce a report of files with missing metadata
- Never modify files automatically at first

Mutagen's EasyID3 tags:

```
dict_keys(['album', 'bpm', 'compilation', 'composer', 'copyright', 'encodedby', 'lyricist', 'length', 'media', 'mood', 'grouping', 'title', 'version', 'artist', 'albumartist', 'conductor', 'arranger', 'discnumber', 'organization', 'tracknumber', 'author', 'albumartistsort', 'albumsort', 'composersort', 'artistsort', 'titlesort', 'isrc', 'discsubtitle', 'language', 'genre', 'date', 'originaldate', 'performer:*', 'musicbrainz_trackid', 'website', 'replaygain_*_gain', 'replaygain_*_peak', 'musicbrainz_artistid', 'musicbrainz_albumid', 'musicbrainz_albumartistid', 'musicbrainz_trmid', 'musicip_puid', 'musicip_fingerprint', 'musicbrainz_albumstatus', 'musicbrainz_albumtype', 'releasecountry', 'musicbrainz_discid', 'asin', 'performer', 'barcode', 'catalognumber', 'musicbrainz_releasetrackid', 'musicbrainz_releasegroupid', 'musicbrainz_workid', 'acoustid_fingerprint', 'acoustid_id'])
````

## PHASE 2 — MUSIC DATABASE
- Use SQLite as the initial database
- Import the scanned music library
- Identify albums rather than treating every track as a separate work
- Handle LPs and EPs
- Link:
- Albums → Artists
- Albums → Labels
- Albums → Genres
- Albums → Tracks
- Keep the original file path
- Record when metadata was last scanned/enriched
- Make the import process safe to run repeatedly

## PHASE 3 — METADATA CLEAN-UP
- Decide which metadata fields are considered mandatory
- Detect duplicate albums/tracks
- Identify inconsistent artist/album names
- Identify albums with missing artwork
- Identify albums with missing year/genre/label
- Generate reports before making changes
- Eventually add optional automatic tag fixing

## PHASE 4 — EXTERNAL MUSIC DATA ENRICHMENT
- Investigate MusicBrainz as a source of structured music data
- Investigate Discogs and other useful sources
- Match albums/artists despite differences in spelling
- Enrich missing information such as:
- Release date/year
- Country
- Label
- Genre/style
- Artist information
- Band members
- Instruments
- Line-up changes
- Related releases
- Keep track of where each piece of information came from
- Record confidence/matching information
- Do not overwrite existing information blindly
- Make enrichment an optional, repeatable process

## PHASE 5 — MAGAZINE PDF ARCHIVE
- Collect the previous magazine PDFs
- Process the magazines issue by issue
- Extract text from PDFs
- Use OCR for scanned/image-only pages
- Keep the original extracted text
- Identify articles within each issue
- Classify articles:
- Album review
- Interview
- News
- Other
- Store the issue date/number and page information

## PHASE 6 — EXTRACT REVIEWS
- Detect individual album reviews
- Extract:
- Artist
- Album
- Reviewer
- Rating
- Review text
- Issue
- Publication date
- Link reviews to albums in the music database
- Link reviews to artists
- Link reviews to genres
- Link reviews to labels
- Identify reviews that could not be matched automatically
- Provide a way to manually correct matches

## PHASE 7 — AI ANALYSIS OF REVIEWS
- Use an LLM to analyse review text
- Extract keywords
- Extract themes
- Identify musical characteristics
- Identify recurring descriptions
- Analyse sentiment/opinion
- Keep the original review text alongside the AI-generated data
- Make AI analysis reproducible/re-runnable
- Don't restrict the database to only predefined AI fields

## PHASE 8 — INTERVIEW ARCHIVE
- Detect interviews in the magazine PDFs
- Extract:
- Artist
- Interviewer
- Issue
- Date
- Questions
- Answers
- Separate questions from answers
- Analyse recurring questions
- Find the most frequently asked questions
- Group similar questions even when wording differs
- Identify recurring interview themes
- Experiment with other useful LLM analysis later
- Keep this exploratory rather than over-engineering it

## PHASE 9 — EDITORIAL / HISTORICAL ANALYSIS
- Find all artists reviewed by the magazine
- Find artists that were never reviewed
- Find albums that were never reviewed
- Find artists interviewed but never reviewed
- Find labels covered by the magazine
- Find which labels have the most reviews
- Find which countries/regions are represented
- Find the most prolific reviewers
- Find reviews per year
- Find albums/reviews by genre
- Analyse how genres changed over time
- Analyse which genres were reviewed most/least
- Compare releases received vs. releases actually reviewed
- Find gaps in the archive

## PHASE 10 — THE "REDISCOVERIES" IDEA
- Find albums from previous years that were never reviewed
- Search for albums that are 5/10/15+ years old and were never reviewed
- Filter by genre, label, year, etc.
- Create a shortlist of interesting forgotten albums
- Potentially use this to inspire a recurring "Album Never Reviewed" feature
- Keep this as a feature rather than making it part of the core system

## PHASE 11 — DJ / MUSIC LIBRARY WEB INTERFACE
- Start learning Django through this project
- Create a basic Django application
- Connect Django to the SQLite database
- Create an album browser
- Display:
- Artwork
- Artist
- Album
- Year
- Genre
- Label
- Track listing
- Add search
- Add filtering
- Filter by genre/year/artist/label/reviewer/review status
- Create an artist page
- Create an album page
- Show the magazine review directly on the album page
- Show interviews associated with the artist
- Show related albums

## PHASE 12 — BUILT-IN MUSIC PLAYER
- Add MP3 playback to the Django interface
- Play an album directly from its album page
- Add play/pause/seek/volume
- Add track selection
- Add a queue
- Remember the current queue
- Keep the player simple and offline-oriented
- Do not try to recreate Spotify

## PHASE 13 — VISUALISATION / DISCOVERY
- Reviews by year
- Reviews by genre
- Reviews by writer
- Artists reviewed over time
- Labels reviewed over time
- Genre evolution over the years
- Most reviewed artists
- Most reviewed labels
- Most prolific writers
- Albums with no review
- Artists with no review
- Interactive charts where useful

## PHASE 14 — SEMANTIC SEARCH / LLM EXPLORATION
- Add semantic search over reviews and interviews
- Search by meaning rather than exact words
- Example:
"Find reviews describing dark atmospheric black metal"
- Search across reviews and interviews
- Experiment with questions that weren't anticipated when designing the database
- Consider embeddings/vector search only when ordinary database search becomes insufficient

## PHASE 15 — AUTOMATION
- Make the music scanner runnable whenever new files arrive
- Automatically detect new albums
- Automatically detect missing metadata
- Run enrichment only for new/changed albums
- Process new magazine PDFs automatically
- Detect new reviews/interviews
- Queue AI analysis for new content
- Keep everything incremental rather than rescanning hundreds of GB unnecessarily

# IMPORTANT DEVELOPMENT PRINCIPLE

- Start SMALL
- Don't build the entire system before using it
- First goal: scan the music folder and create a searchable SQLite database
- Second goal: build a very simple Django album browser
- Third goal: import one or two magazine PDFs
- Fourth goal: extract reviews and link them to albums
- Then gradually add enrichment, AI, interviews, visualisations and the player

FIRST VERSION / MVP

- Python
- Mutagen
- SQLite
- Django
- Music folder scanner
- Album database
- Basic search
- Basic album page
- Artwork
- Track listing
- Review status

Everything else can wait.

The main idea:
MUSIC FILES → METADATA → SQLITE → MAGAZINE PDFs → REVIEWS/INTERVIEWS → ENRICHMENT → DJANGO → SEARCH / ANALYSIS / PLAYER
## Per-user settings

Everything below is stored on the server against the Django login, so it follows you to any browser or PC after `manage.py migrate`:

- display settings (dark/light/system, highlight colour, grid size, corners, motion), applied on the first paint
- equalizer (5 bands) and volume
- played history (a play counts after 30 s, or half of a shorter track), listed under **History**
- star ratings (1-5) of tracks and albums on the album page and in History; click the same star again to clear

## Credits

City-to-country matching uses a trimmed list of cities from [GeoNames](https://www.geonames.org) (CC BY 4.0), kept in `library/data/cities.tsv.gz`. Cities it does not know are looked up once on OpenStreetMap Nominatim and remembered in the database.
