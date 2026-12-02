# Deploy on a NAS with Docker Compose (HTTPS)

This setup prepares the library for browser access away from home
(for example on a work device where you cannot install a VPN). The target is
UGREEN DXP4800 Plus on UGOS Pro 1.21.1.0016. Local Docker Desktop testing on
Apple Silicon verified the image build, 294 containerized application tests,
and an isolated Compose stack with local-CA HTTPS, login, static files,
listener permission checks and database/session persistence after app restart.
The test used an empty music folder and a fresh database, not the real library.
Both Caddyfiles also validate and their routes were tested locally with Caddy
2.11.9 over plain HTTP against a fake app (`deployment/test_gateway.py`).
NAS mounts, real music playback, public HTTPS certificates and NAS SSH/sudo
updates remain unverified end to end. Check each result as you go.

The stack has two containers. `app` (Django/Gunicorn) has **no published
port**; only `gateway` (Caddy) is reachable and terminates HTTPS. Never add a
`ports:` entry to `app`, and never forward the NAS admin UI, SSH or SMB ports.
The optional [admin-triggered update](#admin-triggered-updates-optional-off-by-default)
adds no service: it uses the existing NAS SSH and a one-shot root helper.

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

## Updating (ordinary manual setup)

Use this only while `VERSUS_APP_IMAGE` in `.env` is empty, i.e. the
admin-triggered update below has never deployed a release. Once it has, these
commands would rebuild an old checkout under the pinned image tag; follow
[Operating a managed install](#operating-a-managed-install) instead.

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

## Admin-triggered updates (optional, off by default)

A superuser can open **Update application** (Django admin, `/admin/update/`,
or the admin link in the app menu), pick a published GitHub release, confirm
with their password, and the NAS replaces the app container, runs migrations
and returns the site. Staff and Library Editors cannot see or use it.

What it is and is not:

- **No new service.** The stack stays two containers. The app connects over
  the NAS's *existing* SSH service with a dedicated key whose forced command
  runs one root-owned helper (`deployment/host.py`) that detaches a one-shot
  job and exits when done. Nothing polls GitHub or runs on a schedule: the
  release list is fetched only when a superuser opens the page.
- **Only stable releases**: published, not draft or prerelease, tag exactly
  `vN.N.N` or `N.N.N`, from `adrgod/Versus_platform` only (the repository is
  fixed in `deployment/protocol.py`). Only the most recent 30 releases are
  listed. The tag is pinned to its commit and re-checked on the NAS; a tag
  moved after selection is rejected.
- **The first release containing this feature must be installed manually**
  (steps below). Later *compatible* releases can use the button.
- **It never kills work.** Running Import Data, lookups, enrichment or Edit
  Tags hold the app's admission lock; if they have not drained 30 s
  (`admission_timeout_seconds`) after the gate goes up, the update fails with
  `app_busy` and the old app keeps running. Retry when they finish.
- **The NAS must be awake** and its SSH service and the gateway running.
  Nothing wakes the NAS; disk hibernation may delay or time out a step. Neither
  has been verified on the DXP4800 Plus.
- **Not verified end to end.** Docker, UGOS SSH/sudo behaviour and these
  commands were not available on the development machine; Caddy routes were
  tested only locally (see Checks below). Every command below
  is a template: run the verification step after each one and stop if it
  differs. Menu names in UGOS are not documented here because they were not
  verified.
- **Supply-chain boundary.** Whoever can publish a release in the repository
  can run code on the NAS as the app and as root during the image build. Keep
  release publishing restricted (protected tags, 2FA) and review releases
  before deploying them.

### Requirements to check on the NAS

Check these first and stop if any is missing; do not substitute guesses.

```sh
command -v sudo visudo python3 git docker
/usr/bin/python3 -c 'import sys; print(sys.version)'   # needs Python 3.7 or later
docker compose version
docker compose up --help | grep -- '--pull'             # helper uses `up --pull never`
git --version
ssh -V                                                  # OpenSSH >= 7.2 for `restrict`
readlink -f "$(command -v docker)" "$(command -v git)"
sudo grep -E '^[@#]includedir' /etc/sudoers             # must include /etc/sudoers.d
```

- Python 3.7 is the minimum inferred from the code (f-strings, zero-width
  `re.split`); the helper uses only the standard library. It has only been
  tested locally with Python 3.14. The wrapper below hard-codes
  `/usr/bin/python3`; if that path differs, change it in the wrapper.
- The `docker` and `git` paths you put in the helper configuration must be the
  `readlink -f` results: the helper rejects any symlink in a trusted path.
  The interpreter is the one exception: `/usr/bin/python3` is commonly a
  symlink (e.g. to `python3.11`), so `--check` allows exactly one symlink hop
  there and verifies the dereferenced target instead (see step 2).
- If UGOS only lets administrator accounts use SSH, the dedicated account
  would be an administrator and the forced command on its key becomes the only
  restriction. Decide whether you accept that before continuing.

### Trusted layout (example names)

The helper runs as root and trusts only root-owned paths: **every** component
from `/` down to each configured file or directory must be owned by root, not
group/other-writable, and not a symlink. `--check` enforces this. The layout
below is a suggestion, not a known UGOS location; confirm the filesystem
survives reboots and firmware updates and has enough space before using it
(`df -h /opt`), or choose other root-owned paths and substitute them
everywhere.

| Path | Owner / mode | Purpose |
| --- | --- | --- |
| `/opt/versus-deploy` | root 0755 | Trusted project checkout (`compose.yaml`, Caddyfiles, `config.docker.json`); never `git pull`ed by the helper |
| `/opt/versus-deploy/.env` | root 0600 | Runtime secrets and the managed `VERSUS_APP_IMAGE` |
| `/usr/local/lib/versus-update/deployment/` | root 0755, files 0644 | Installed `host.py`, `protocol.py`, `__init__.py` |
| `/usr/local/sbin/versus-update` | root 0755 | Fixed wrapper |
| `/etc/versus-update.json` | root 0600 | Helper configuration (fixed path in `host.py`) |
| `/opt/versus-update/state` | root 0755 | Host state: `status.json`, `maintenance`, `admission.lock`, `target.json`; mounted **read-only** into app and gateway |
| `/opt/versus-update/private` | root 0700 | Operation records, logs, backups, staging. **Never mount it into any container, especially not Caddy** |
| `/opt/versus-update/public` | root 0755, files 0644 | Copy of `deployment/public` served by Caddy during updates |
| `/opt/versus-update/app-credentials` | root 0755 | App SSH key (10001, 0400), `known_hosts` (root, 0444), optional app GitHub token (10001, 0400) |
| `/etc/versus-update-github-token` | root 0600 | Optional host GitHub token; a different file from the app's |

Status is kept in `state`, separate from `private`: the app and Caddy can read
the public status and gate, never the logs, backups or tokens.

### 1. Manual first install of the feature release

Do this from an account with sudo on the NAS. Pick the release tag that first
contains this feature and check its commit on GitHub yourself.

```sh
sudo install -d -o root -g root -m 0755 /opt/versus-deploy
sudo git clone --depth 1 --branch vX.Y.Z https://github.com/adrgod/Versus_platform.git /opt/versus-deploy
sudo git -C /opt/versus-deploy rev-parse HEAD        # compare with the release commit on GitHub
sudo chown -R root:root /opt/versus-deploy
sudo chmod -R go-w /opt/versus-deploy
```

For a private repository, clone with a credential you type at the prompt;
never put a token in the URL or on the command line (it lands in shell
history and the process list). If you transferred the files another way,
verify them against the release before continuing.

Move your existing `.env` (stage 1) into the trusted checkout and make it
root-only. The helper rewrites one line of it and requires simple
`KEY=VALUE` lines: no `export`, no multiline quoted values, and at most one
`VERSUS_APP_IMAGE=` line written without spaces. Leave the update variables
at their `.env.example` defaults for now (feature off).

```sh
sudo install -o root -g root -m 0600 /path/to/existing/.env /opt/versus-deploy/.env
cd /opt/versus-deploy
sudo docker compose config --quiet                   # no output = valid; never run it without --quiet
```

From now on every `docker compose` command for this install runs from
`/opt/versus-deploy` with `sudo`, because `.env` is readable only by root.
If your existing data lives in another Compose project directory, keep the
project name `versus` so the `versus_app_data` volume is reused; verify with
`sudo docker volume ls`. Build and start this release manually, as in
[Updating](#updating-ordinary-manual-setup), recording the commit:

```sh
sudo env APP_COMMIT="$(sudo git -C /opt/versus-deploy rev-parse HEAD)" docker compose build
sudo docker compose up -d
```

### 2. Install the host helper

Copy exactly three files from the verified checkout. The helper is never
updated by the button; see [Release compatibility](#release-compatibility-and-manual-helper-upgrades).

```sh
sudo install -d -o root -g root -m 0755 /usr/local/lib/versus-update /usr/local/lib/versus-update/deployment
sudo install -o root -g root -m 0644 /opt/versus-deploy/deployment/__init__.py \
  /opt/versus-deploy/deployment/protocol.py /opt/versus-deploy/deployment/host.py \
  /usr/local/lib/versus-update/deployment/
sudo install -d -o root -g root -m 0755 /opt/versus-update /opt/versus-update/state \
  /opt/versus-update/public /opt/versus-update/app-credentials
sudo install -d -o root -g root -m 0700 /opt/versus-update/private
sudo install -o root -g root -m 0644 /opt/versus-deploy/deployment/public/maintenance.html \
  /opt/versus-deploy/deployment/public/maintenance.css /opt/versus-deploy/deployment/public/maintenance.js \
  /opt/versus-update/public/
```

Create the wrapper with `sudoedit /usr/local/sbin/versus-update` (or another
root editor), containing exactly:

```sh
#!/bin/sh
exec /usr/bin/python3 -I -B /usr/local/lib/versus-update/deployment/host.py "$@"
```

```sh
sudo chown root:root /usr/local/sbin/versus-update
sudo chmod 0755 /usr/local/sbin/versus-update
```

Do not run `python3` on the installed files any other way, and keep the
install directory free of `__pycache__`. `--check` verifies, and only
verifies, this code chain:

- the running `host.py` and the loaded `deployment/__init__.py` and
  `protocol.py` are exactly the files in `/usr/local/lib/versus-update/deployment/`
  (their real `__file__` paths, never the current directory), and every path
  component from `/` is root-owned, not group/other-writable and not a
  symlink (a symlinked install fails; it is not resolved);
- `/usr/local/sbin/versus-update` passes the same check, is executable and
  contains exactly the two lines above;
- the wrapper's interpreter and the running `sys.executable` are the same
  file: their directories pass the same check, at most one symlink hop is
  followed and its target must be a root-owned regular executable file.

It does not verify the Python standard library, shared libraries, `/bin/sh`,
sudo or sshd; those are trusted as part of the OS. A `--check` run from a
development checkout always fails, because those fixed paths are not the
running code.

The wrapper forwards arguments so that **root** can run `--initialize`,
`--check` and `--recover`. The SSH path cannot pass any: the sudo rule below
allows the wrapper only with no arguments, and the helper also refuses
operator modes unless it is already root.

### 3. Helper configuration

Write `/etc/versus-update.json` (root, 0600; any group/other permission is
rejected). The repository's
`deployment/versus-update.example.json` shows the shape, but its `/volume1/...`
paths are placeholders, not known NAS paths. With the layout above:

```json
{
  "repository": "adrgod/Versus_platform",
  "docker": "<readlink -f result for docker>",
  "git": "<readlink -f result for git>",
  "compose_file": "/opt/versus-deploy/compose.yaml",
  "env_file": "/opt/versus-deploy/.env",
  "project_dir": "/opt/versus-deploy",
  "project_name": "versus",
  "app_service": "app",
  "app_volume": "versus_app_data",
  "state_dir": "/opt/versus-update/state",
  "private_dir": "/opt/versus-update/private",
  "github_token_file": null,
  "backup_retention": 5
}
```

- `app_volume` must be the volume Compose actually uses
  (`sudo docker volume ls`); the helper refuses a volume not labelled with
  project `versus`.
- Other keys (timeouts, `test_labels`, `restart_policy`, `volume_mount`,
  `db_filename`) are optional; see `CONFIG_SCHEMA` in `deployment/host.py`.
  Unknown keys are rejected.
- **Private repository only:** create a fine-grained GitHub token limited to
  this repository with read-only repository contents (and metadata) and no
  other permission, store it in `/etc/versus-update-github-token` (root, 0600,
  token only), and set `"github_token_file"` to that path. The helper never
  puts it in argv or logs. The app needs its own read-only token to list
  releases (below); use a separate token file so either can be revoked alone.

```sh
sudo chown root:root /etc/versus-update.json && sudo chmod 0600 /etc/versus-update.json
sudo /usr/local/sbin/versus-update --initialize      # creates private dirs and state/admission.lock
sudo /usr/local/sbin/versus-update --check           # must print: config ok
```

`--check` is read-only and prints the first failing path (owner, mode,
symlink, missing file, bad `.env` line) without printing file contents. Fix and
repeat until it prints `config ok`.

### 4. Restricted SSH account, sudo rule and key

Use a dedicated NAS account (example name `versusupd`) that is **not** in the
`docker` group and has no other sudo rights. How to create accounts on UGOS was
not verified; use the supported UGOS method. Never forward SSH on the router.

Sudo rule, in a separate file edited only through `visudo`:

```sh
sudo visudo -f /etc/sudoers.d/versus-update
```

```text
Defaults!/usr/local/sbin/versus-update env_keep += "SSH_ORIGINAL_COMMAND"
Defaults!/usr/local/sbin/versus-update !requiretty
versusupd ALL=(root) NOPASSWD: /usr/local/sbin/versus-update ""
```

The `""` means "no arguments allowed"; do not use a wildcard. `env_keep` is
scoped to this command only and is needed because the helper verifies that
the SSH client asked for exactly `versus-update`.

```sh
sudo chmod 0440 /etc/sudoers.d/versus-update
sudo visudo -c
sudo -l -U versusupd                     # must list only the rule above
```

App key, generated on the NAS into the root-owned credentials directory (no
passphrase: the app connects non-interactively):

```sh
sudo ssh-keygen -t ed25519 -N '' -C versus-app-update -f /opt/versus-update/app-credentials/id_ed25519
sudo chown 10001:10001 /opt/versus-update/app-credentials/id_ed25519
sudo chmod 0400 /opt/versus-update/app-credentials/id_ed25519
sudo cat /opt/versus-update/app-credentials/id_ed25519.pub
```

Add that public key as **one** line to `versusupd`'s `~/.ssh/authorized_keys`
(the directory 0700 and the file 0600, owned by `versusupd`):

```text
restrict,command="sudo -n /usr/local/sbin/versus-update" ssh-ed25519 AAAA...your-key... versus-app-update
```

- If `ssh -V` is older than 7.2, replace `restrict` with
  `no-port-forwarding,no-X11-forwarding,no-agent-forwarding,no-pty,no-user-rc`.
- Optionally prefix `from="<address>",` with the source address sshd sees for
  the app container. That address depends on Docker networking on the NAS and
  is not known here: read it from the SSH log after a first test, do not guess.

Pinned host key. Read the NAS's own host public key **on the NAS** (that is
the out-of-band check; do not trust `ssh-keyscan` over the network). The usual
OpenSSH path is shown; confirm it exists on UGOS. Write the host exactly as it
will be in `VERSUS_UPDATE_SSH_HOST`; for a port other than 22, write
`[host]:port`.

```sh
ssh-keygen -lf /etc/ssh/ssh_host_ed25519_key.pub     # note the SHA256 fingerprint
printf '%s %s\n' '<NAS_ADDRESS>' "$(cut -d' ' -f1,2 /etc/ssh/ssh_host_ed25519_key.pub)" \
  | sudo tee /opt/versus-update/app-credentials/known_hosts >/dev/null
sudo chmod 0444 /opt/versus-update/app-credentials/known_hosts
```

Optional app GitHub token (private repository): store a *different*
read-only token in `/opt/versus-update/app-credentials/github_token` owned by
`10001:10001`, mode 0400. Never put the host's `/etc/versus-update-github-token`
or anything from `private` in this directory.

### 5. Connect the app and verify before enabling

Edit `/opt/versus-deploy/.env` (`sudoedit`), keeping simple `KEY=VALUE`
lines. `<NAS_ADDRESS>` must be reachable from inside the app container; which
address works under Docker on UGOS is not verified.

```sh
VERSUS_UPDATE_HOST_STATE_DIR=/opt/versus-update/state
VERSUS_UPDATE_ASSETS_DIR=/opt/versus-update/public
VERSUS_UPDATE_SECRETS_DIR=/opt/versus-update/app-credentials
VERSUS_UPDATE_SSH_HOST=<NAS_ADDRESS>
VERSUS_UPDATE_SSH_PORT=22
VERSUS_UPDATE_SSH_USER=versusupd
VERSUS_UPDATE_GITHUB_TOKEN_FILE=                     # or /run/versus-update-ssh/github_token
VERSUS_UPDATE_STATE_DIR=
VERSUS_UPDATE_ENABLED=false
```

```sh
cd /opt/versus-deploy
sudo docker compose config --quiet
sudo docker compose up -d --no-build
```

Test the SSH chain without starting anything. An empty request must be
rejected with `invalid_request`; asking for any other command must be
rejected with `invalid_command`:

```sh
SSHOPTS='-F /dev/null -T -o BatchMode=yes -o StrictHostKeyChecking=yes -o GlobalKnownHostsFile=/dev/null -o UserKnownHostsFile=/run/versus-update-ssh/known_hosts -o IdentitiesOnly=yes -o IdentityFile=/run/versus-update-ssh/id_ed25519'
sudo docker compose exec -T app sh -c "ssh $SSHOPTS -p 22 -l versusupd -- '<NAS_ADDRESS>' versus-update" </dev/null
sudo docker compose exec -T app sh -c "ssh $SSHOPTS -p 22 -l versusupd -- '<NAS_ADDRESS>' 'versus-update --recover'" </dev/null
```

A host-key error means `known_hosts` does not match: fix it, never disable
checking. A password prompt, shell or `sudo: a password is required` means the
forced command or sudo rule is wrong: stop.

Only after `--check` prints `config ok` (it requires `admission.lock`), set in
`.env`:

```sh
VERSUS_UPDATE_STATE_DIR=/run/versus-update
VERSUS_UPDATE_ENABLED=true
```

```sh
sudo /usr/local/sbin/versus-update --check
sudo docker compose up -d --no-build
```

Setting `VERSUS_UPDATE_STATE_DIR` before `admission.lock` exists makes the
app refuse every write (fail closed). Open **Update application** as a
superuser: it lists any remaining setup problem instead of releases.

### Using it

1. Pick a release; the page shows the current and selected versions.
2. Confirm with your password. Failed confirmations count toward the normal
   login lockout.
3. You are sent to `/_update/`, served by Caddy even while the app is down.
   Phases: `accepted`, `preparing`, `building`, `testing` (old app still
   serving), `quiescing`, `backing_up`, `replacing`, `starting`, `checking`,
   then `complete`, `failed` or `recovery_required`. Elapsed time and last
   update are shown, not percentages.
4. The page returns to the site only when the same operation is complete and
   the **new** version reports ready.

During downtime, new visitors see the maintenance page; pages already open
get a 503 with `Retry-After` when they submit, and refresh into the status
page. Logging in is a write, so nobody (including admins) can log in until the
update finishes or maintenance is resolved on the NAS; the browser cannot
unlock it.

Alerts are inline on the status page only, and only while it is open: a stale
warning after 60 s without a host update, a prolonged warning after 10
minutes, and offline guidance when the phone loses connection. There is no
email or push notification and no cancel button. Closing the page, losing
signal or a browser timer firing does **not** cancel or affect the NAS job;
reopen `/_update/` to see it. Clicking again while a job runs is refused
(`busy`); the same submission retried is not started twice.

| Result / code | Meaning | What to do |
| --- | --- | --- |
| `failed` + `fetch_failed`, `release_mismatch`, `build_failed`, `tests_failed` | Failed before downtime; old app untouched | Read the private log; fix the release |
| `failed` + `app_busy` | Background work did not drain in 30 s; nothing stopped | Retry after jobs finish |
| `failed` + `stop_failed`, `backup_failed` | Old version restarted (verified) | Read the log; check disk space |
| `failed` + `interrupted` | Job died before touching the app, or `--recover` restored the old version | Retry |
| `recovery_required` | Schema state uncertain or old version could not be verified | [Recovery](#recovery) |
| `github_unavailable`, `release_not_found`, `release_invalid`, `config_error`, `launch_failed` | Not started | Check token/network/`--check` |

Public status contains only operation id, phase, timestamps and a generic
code. Details are in `/opt/versus-update/private/logs/<operation>.log`
(root-only, last 20 kept, 2 MiB each, tokens redacted).

### Operating a managed install

- Each update builds a unique local tag
  `versus-update:<commit>-<operation id without dashes>` and records the
  image id it resolved to (`sha256:...`). A tag is mutable, so the helper
  checks that the tag still resolves to that id before starting the
  candidate, that the running container's image id equals it, and again
  before writing the env file. After a healthy update it sets
  `VERSUS_APP_IMAGE=<that tag>` in `/opt/versus-deploy/.env` (the id is in
  the private operation record and backup manifest). The helper only accepts
  an empty value, a `versus-update:` helper or `rollback-` tag, or a bare
  `sha256:` id written by earlier helper versions; registry references are
  refused. Never retag or remove the tag in `VERSUS_APP_IMAGE`; `--recover`
  re-verifies tag, id and running container. From then on start
  or recreate with **`sudo docker compose up -d --no-build`** only. Never run
  `docker compose build` or the [ordinary Updating](#updating-ordinary-manual-setup)
  commands on a managed install: they would build the old checkout and fight
  the pinned image, which can downgrade code against a migrated database.
- To return to manual updates deliberately, take a backup, set
  `VERSUS_APP_IMAGE=` empty, and only then use the ordinary steps.
- Do not edit or replace files in `/opt/versus-deploy`, `/opt/versus-update`
  or the helper while an update runs. Do not run independent writers on the NAS
  during an update. `import_music`, `enrich_library` and `enrich_notes` refuse
  to run during maintenance; Django's built-in commands (`changepassword`,
  `createsuperuser`, `axes_reset*`) are **not** gated, so do not run them until
  the update is complete or recovery is resolved.
- **Disk.** Each update builds an image `versus-update:<commit>-<operation>` and keeps
  build cache; neither is pruned automatically, and the helper does not check
  free space. Check before updating and clean up occasionally, keeping the
  image in `VERSUS_APP_IMAGE` and any image a recent backup manifest names:

  ```sh
  df -h /opt /var/lib/docker 2>/dev/null; sudo docker system df
  sudo docker image ls versus-update
  sudo docker image rm versus-update:<old-commit>-<old-operation>
  sudo docker builder prune                           # build cache only; next build is slower
  ```
- **Backups.** Before replacing the app the helper takes a verified SQLite
  backup (database only; caches and static files are rebuildable) into
  `/opt/versus-update/private/backups/<UTC time>-<operation>/` with
  `manifest.json` (checksum, previous container/image id, previous
  `VERSUS_APP_IMAGE`, target commit, tag and image id). The newest 5 are kept
  (`backup_retention`). They are on the NAS: also keep the full backups from
  [Backup and restore](#backup-and-restore) elsewhere.

### Recovery

Nothing runs at boot. Recovery is a manual root command and is idempotent:

```sh
sudo /usr/local/sbin/versus-update --recover
```

- `no recovery required`: nothing to do.
- `previous version restored and running`: the job was interrupted **before**
  any new version started; the helper verified the old container and image and
  restarted it, then cleared the gate.
- `maintenance flag cleared; committed version is running`: a healthy update
  could not lift the gate; now lifted.
- Anything else prints the operation, backup directory, previous/candidate
  images and the marker and flag paths, and leaves maintenance on. After a new
  version has started, migrations may have run, so the helper **never**
  automatically starts the old image or restores the backup.

Manual resolution, in this order. Either fix forward (deploy a fixed release
manually) or roll back:

```sh
B=/opt/versus-update/private/backups/<UTC time>-<operation>
cd /opt/versus-deploy
sudo cat "$B/manifest.json"; sudo sha256sum "$B/db.sqlite3"     # checksum must match
sudo docker compose stop app
# 1. Keep the current (possibly migrated) database first.
sudo install -d -o root -g root -m 0700 /opt/versus-update/private/manual
sudo docker run --rm --network none -v versus_app_data:/data:ro -v /opt/versus-update/private/manual:/out alpine \
  tar czf /out/app_data-before-restore-$(date +%Y%m%dT%H%M%S).tgz -C /data .
# 2. Restore the pre-update database.
sudo docker run --rm --network none -v versus_app_data:/data -v "$B":/backup:ro alpine \
  sh -c 'rm -f /data/db.sqlite3-wal /data/db.sqlite3-shm && cp /backup/db.sqlite3 /data/db.sqlite3 && chown 10001:10001 /data/db.sqlite3 && chmod 600 /data/db.sqlite3'
```

3. Give the manifest's `previous_image_id` a fresh local tag (32 lowercase
   hex characters, e.g. from `uuidgen | tr -d - | tr A-F a-f`) and check that
   it resolves to that id:

   ```sh
   ID=<previous_image_id from the manifest, sha256:...>
   T=versus-update:rollback-<32 hex>
   sudo docker image tag "$ID" "$T"
   sudo docker image inspect --format '{{.Id}}' "$T"     # must print $ID
   ```

   With `sudoedit /opt/versus-deploy/.env`, set `VERSUS_APP_IMAGE=$T` (the
   tag, written out), then `sudo docker compose up -d --no-build app`,
   confirm `sudo docker inspect --format '{{.Image}}' "$(sudo docker compose ps -q app)"`
   prints `$ID`, and check
   `sudo docker compose logs app` until it serves. The gateway still shows
   maintenance; check the app with
   `sudo docker compose exec app python manage.py check`.
4. Only when verified, lift the gate:

   ```sh
   sudo rm /opt/versus-update/private/RECOVERY_REQUIRED /opt/versus-update/state/maintenance
   sudo /usr/local/sbin/versus-update --recover        # must print: no recovery required
   ```

A rollback discards anything the new version wrote; nothing else could write
during maintenance. If unsure, leave maintenance on and keep both copies.

### Release compatibility and manual helper upgrades

The button replaces **only** the app image. It never changes `compose.yaml`,
the Caddyfiles, `.env` (except `VERSUS_APP_IMAGE`), music paths, volumes,
the helper, its config, the public assets or the sudo/SSH setup, and it never
runs Compose files from the release. A release is button-compatible only if:

- `deployment/protocol.py` (request, ack, status, target files and phases) is
  unchanged in meaning;
- the app still honours the `maintenance` flag and `admission.lock` gate, and
  provides `python manage.py update_readiness --commit --operation` and the
  `/_update/ready` check;
- the image still builds from the root `Dockerfile`, keeps UID 10001, the
  `/app/db` volume layout and the startup migrate/collectstatic path;
- the helper's `test_labels` (`library`, `versus_site.tests`,
  `versus_site.test_update`) still exist;
- it needs no new Compose, Caddy, mount or environment change.

Any release that changes infrastructure, the protocol, the maintenance assets
or the helper says so in its notes and must be installed by hand: back up,
verify the new checkout as in step 1, re-copy the helper files and public
assets (step 2), update config/`.env` if required, run `--check`, then
`sudo docker compose up -d --no-build` (or a manual build with
`VERSUS_APP_IMAGE=` empty). The installed helper is never overwritten by an
update. Remove any `__pycache__` in the install directory after copying.

### Checks in a development checkout

```sh
python manage.py test                       # full suite; Compose structure tests need PyYAML
python -m unittest deployment.test_host     # host helper (mocked Docker/Git/SSH)
node --test deployment/maintenance.test.js  # status page logic
python -m unittest deployment.test_gateway  # real Caddy routes; skipped without caddy
python manage.py check
docker compose config --quiet               # only where Docker exists; never without --quiet
```

These use mocks; they do not prove the NAS, Docker, SSH or sudo setup. The
gateway test runs the real Caddyfile routes on 127.0.0.1 over plain HTTP with
temporary asset/state directories and a fake app, so it does not cover TLS,
the Compose network or mount permissions.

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
