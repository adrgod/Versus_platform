---
name: "admin triggered nas update"
created: "2026-12-01T15:24:43.535Z"
status: pending
---

# Admin-triggered NAS updates

## Approved direction and boundaries

User wants an admin menu button, restricted to the administrator, to select a Git release, replace the NAS application container, migrate the database, and restore service. Show an update-in-progress page, automatically return when ready, and show failure/timeout alerts instead of a blank page.

User explicitly selected **existing NAS SSH** rather than a persistent deployment controller, and **choose a release** rather than automatically deploy latest. No Git polling, scheduled updater, new persistent deployment daemon, or public SSH exposure will be added. The existing NAS SSH service and Caddy gateway must be available; updates cannot run while the whole NAS is asleep. Disk hibernation behaviour must be verified on the device.

Repository remote observed: `https://github.com/adrgod/Versus_platform.git`. `gh` is not authenticated locally, so visibility, default branch and release availability were not verified. Missing access must produce a clear setup message, never invented releases. Use operator-supplied credentials outside Git if the repository is private. Target hardware: Ugreen DXP4800 PLUS, UGOS PRO 1.21.1.0016. NAS SSH details and deployment path are unknown: use explicit configuration and a bootstrap checklist, not guessed paths or credentials.

## Architecture

The normal app has no Docker socket, host shell, or general-purpose SSH credentials. A superuser submits a CSRF-protected request. The app uses a dedicated SSH key with strict host-key checking to invoke one fixed NAS-side deployment entry point. The host accepts only a small structured request for the configured repository/release, validates it independently, records an operation ID, detaches a one-shot deployment job and returns promptly. The job survives termination of the old app container.

The SSH key is still sensitive deployment authority: app compromise could request allowed deployments. Forced-command restrictions reduce exposure but do not make Docker permissions harmless. The NAS account/key must have no unrestricted command execution, interactive shell via that key, forwarding, agent forwarding or PTY. Prefer a restricted account that can execute only a root-owned, fixed deployment helper; verify UGOS supports the required restrictions before enabling the button. Do not add a generic command API or silently grant membership in the Docker group. Never expose SSH or the Docker API on the internet.

The existing Caddy container stays up and serves static maintenance HTML/JS plus a minimal sanitized status JSON from a dedicated read-only mount. A host-owned state directory is authoritative for the deployment; the app may read only the status/admission portion and cannot forge success. Public progress exposes only a phase, operation ID, timestamps and generic error code—not Git tokens, keys, host paths, stack traces or subprocess logs. Private diagnostics and backups remain outside Caddy's document root.

## 1. Admin workflow

- Add an Update application item to Django admin and an admin-only link in the existing app menu. Both UI and endpoints require an authenticated, active **superuser**; staff and Library Editors alone are insufficient.
- Use GET for viewing releases/status and POST with CSRF plus recent password re-confirmation for starting an update. Integrate re-confirmation with existing failed-login protection rather than exposing an unthrottled password oracle.
- Fetch published non-draft/non-prerelease releases on demand with bounded timeouts/pagination. Display current version and selected release; pin the selection to a full commit identity and revalidate it on the host. Reject changed tags, arbitrary repository URLs, branch names, paths, shell metacharacters and caller-provided command options. Define a safe supported release-tag format explicitly.
- Show confirmation that playback will pause and schema migrations may run. Handle unavailable GitHub, no releases, same version, already-running update, missing SSH setup and active jobs before acceptance.
- Disable the feature by default until the NAS helper, host key and release-source access have been configured. Never store credentials in browser payloads or checked-in config.

## 2. NAS host helper and release preparation

- Use a root-owned fixed bootstrap installation outside the mutable release checkout. Configure an absolute deployment root and known Compose project/service/volume names; source these only from trusted host configuration.
- Dedicated SSH authorized-key forced command accepts structured input of bounded size, with a strict schema and independent source/release/commit validation. Invoke subprocesses as argument arrays, not concatenated shell strings. Verify SSH host keys; never use StrictHostKeyChecking=no.
- A host-side atomic deployment lock serializes requests across browser retries and process restarts. Use request/operation IDs for idempotency. Persist atomic status transitions and private bounded logs; stale/interrupted jobs are explicit states, not silently rerun.
- Detach using facilities actually available on the NAS, with closed inherited stdin/stdout and durable status. Provide setup validation; unsupported process/session facilities disable deployment rather than pretending dispatch succeeded.
- Fetch only the configured trusted repository into isolated staging, resolve the chosen release to its pinned commit, and build a uniquely tagged image while the old app is serving. Build/test without production mounts, runtime secrets or NAS SSH credentials. Use ephemeral source-auth credentials/credential helpers outside Docker build context; avoid unsafe archive extraction or validate archive paths if archives are used.
- Do not execute release-provided Compose definitions against the host. Reuse the trusted installed Compose/configuration and swap only the app image through a generated validated override. Keep `.env`, music paths, persistent volumes, deployment helper and gateway untouched. A trusted release's application/Docker build code remains a supply-chain trust boundary; document protected releases and repository access.
- Updater and infrastructure changes are a separate manual bootstrap upgrade, not part of app self-update. A documented release compatibility contract must preserve update/status/maintenance support in future versions.

## 3. Maintenance and data safety

- Build and isolated preflight checks before downtime. Failed fetch/build/test leaves the old app available.
- At replacement time, atomically freeze mutation admission and check active scan/enrichment/tag-write jobs. Refuse/defer safely when busy; never kill tag writers to update. Cover synchronous writes and background task lifetime, including races between admission checks and thread launch. Do not rely on the database or one snapshot of three unrelated locks alone.
- Use shared maintenance state plus a common in-process admission mechanism appropriate to the existing single-worker design. Drain admitted requests before backup/stop. Gate new HTTP writes (including session/auth/personal-data writes) and cooperative management commands; document that independent NAS operators must not run out-of-band writers during deployment.
- Route visitors to gateway maintenance while the app is stopped. Only after quiescence stop the app gracefully and take a consistent, verified database backup with bounded retention. Stop/copy the known volume or use a verified SQLite backup mechanism, never copy a live changing database blindly.
- Preserve previous image identity and configuration alongside backup metadata. Launch the new image with the unchanged persistent storage and existing startup migration/collectstatic path. Ensure migrations execute once per candidate startup and startup failures do not cause an uncontrolled retry loop.
- Pre-migration failures may resume the old version when safe. If migration has begun or schema state is uncertain, remain in maintenance with recovery instructions. Do not automatically boot old code against a possibly migrated DB or silently restore a backup and discard data. Restoration requires explicit operator action.

## 4. Progress page, alerts and readiness

- Load HTML-authoring guidance before template/static HTML changes. Keep the current design language and accessible, mobile-friendly controls.
- Serve maintenance content and status from Caddy independently of Django; keep the gateway running with app-only recreation. Minimal public status is acceptable because ordinary visitors also need an explanation; all start/control/private diagnostics remain superuser-only.
- Status phases: accepted, preparing release, building/testing, awaiting quiescence, backing up, replacing, migrating/starting, checking health, complete, failed, recovery required. Display elapsed time and last update rather than fabricated percentages.
- Poll status only while a browser is viewing the progress page. This is not a scheduled NAS Git/registry check. Use no-store headers and bounded polling/backoff; keep the already-loaded page usable through temporary network errors.
- New visitors during downtime receive the gateway page; existing pages that submit during maintenance receive an appropriate 503/Retry-After or structured response rather than a confusing blank page. A normal page already open cannot magically change without a request; document this behaviour.
- Auto-return only when the same operation is complete and the **expected new version** passes health checks, not merely any HTTP200 or the old login page. Readiness should verify DB connectivity, applied migrations and a collected static asset without leaking internal version details publicly beyond what is needed for the handoff.
- Show clear inline/accessible alerts for failed jobs, stale heartbeat, lost connection, or excessive duration (configurable, e.g. warning after 10 minutes). A browser timeout does not mean the host job was cancelled. Do not stop migrations merely because the phone lost connectivity or a UI timer expired; maintain safe recovery state and allow retrying status without launching another update.
- No email/push delivery promised: the browser page can alert only while active. A returning user can reopen the status page. Caddy failure/network outage cannot be hidden by an app update page; show offline guidance in an already-loaded page and document the limit.

## 5. Deployment wiring

- Extend existing Compose/Caddy files with stable maintenance assets, read-only status mount and separate secrets. No additional persistent service. Bootstrap public assets must be independent of the application image being replaced.
- Add optional SSH client support to the app image and validated configuration for the known host, port, key path, known\_hosts and enabled flag; secrets read-only and readable only by the necessary UID.
- Keep one app worker, no public app port, strict proxy-header handling, restricted music mounts and current HTTPS security controls.
- Implement a narrowly authenticated host-to-app prepare/readiness contract if necessary; it must be inaccessible through public Caddy routing and must not use the general Django secret as a deployment API token. Prefer shared state/one-shot execution where it avoids adding inbound endpoints.
- Add image/version metadata and startup status reporting consistent with host-owned authority. Verify shared filesystem permissions and named-volume paths from configuration, not assumptions about `/var/lib/docker`.

## 6. Tests and verification

- Anonymous/listener/editor/staff/inactive-superuser denied; active superuser allowed; CSRF and password re-confirmation required. No GET side effects.
- Reject malformed release IDs/commands, arbitrary repos, changed tags, missing creds/host keys, simultaneous submissions and replay. Check secret redaction and file/path permissions.
- Mock SSH/Git/Docker for deterministic state-machine tests: success, fetch/build/preflight failure, busy jobs, backup failure, detach failure, migration failure, health mismatch, startup timeout, controller crash and recovery.
- Race tests for freeze versus scan/enrichment/tag-write starts and in-flight writes; assertions that backup cannot overlap admitted writers.
- Gateway route/status invariants, public/private separation, no Docker socket exposure, no-cache responses, and preservation of mounts/configuration.
- Browser tests of progress, downtime, reconnect, operation/version matching, accessible failure alerts and bounded timers when supported.
- Run focused and full regression tests, migrations checks and shell/structured-config checks. If Docker/Caddy become available, exercise real app recreation, maintenance routing, backup/migrations and failure recovery with disposable volumes only. No live NAS deployment, real migrations or forced service restart without the configured environment and user authorization.

## 7. Documentation and rollout

Update the existing README with one-time NAS SSH bootstrap, forced-command installation and ownership, host-key verification, secrets, trusted releases, persistence, backup recovery and status troubleshooting. Explicitly state that the first deployment containing this feature must be installed manually; later compatible releases can use the button.

Local implementation is not proof the NAS setup works. Missing GitHub access and unavailable NAS/Docker/Caddy integration tests must be reported. No commits, pushes, releases, domain/router changes, package purchases or public exposure are authorized by this plan.
