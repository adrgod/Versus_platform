---
name: "secure nas browser access"
created: "2026-12-01T12:36:46.572Z"
status: pending
---

# Secure browser access for Versus on the NAS

## Goal and known constraints

Run the existing Django music app on a Ugreen DXP4800 PLUS running UGOS PRO 1.21.1.0016. Remote users should open an HTTPS website and log in without installing a VPN. The NAS stores and serves the music; the home PC is not required.

The user has no domain yet and does not know whether the home connection supports inbound access. No router, DNS, certificate, NAS access, or paid-service changes will be made during local implementation. Exact UGOS capabilities and menu paths are unverified. Docker was unavailable locally during the earlier implementation and will be rechecked; unexecuted image tests will be clearly reported.

## Approach

Prepare a secure, proxy-ready app plus a Docker Compose deployment with a dedicated HTTPS reverse proxy (proposed: Caddy). Keep the Django service off published host ports; only the gateway is eligible for external access. This is the direct-access deployment candidate, not an assumption that port forwarding is available. If network checks reveal CGNAT or unavailable inbound access, select a suitable tunnel/gateway later after verifying audio-streaming terms, limits, cost, and trust boundaries.

### 1. Authentication and authorization

- Protect artist-detail and artist-photo routes, which currently have no login decorator (`library/views.py:449`, `:460`). Audit all library routes for equivalent gaps.
- Introduce an explicit Django permission for managing the shared catalogue and a reusable server-side permission check. Use a Library Editors group to assign it; active superusers retain access. Group setup must be idempotent and respect Django permission creation order.
- New ordinary accounts are listeners. Do not silently elevate existing ordinary users. Document granting the owner/editor permission before cutover.
- Restrict source-folder selection/browsing, imports, enrichment controls, external-ID changes, AI document inclusion, photo removal, tag edits, and batch-write controls to editors. Protect GET editor forms/status screens as well as POST actions.
- Preserve listeners' playback, browsing, personal ratings, reviews, history, and preferences. Account administration remains governed by existing Django admin permissions, not the editor role.
- Hide editor-only navigation and actions using the same permission as the backend. Hiding controls is not the authorization boundary. Load HTML-authoring guidance before editing templates.

### 2. Login and HTTPS safeguards

- Integrate a maintained Django-compatible failed-login protection package after checking compatibility with the project's Django/Python versions. Cover both normal and admin login; persist enforcement state, use bounded cooldowns, generic failure messages, and document administrator recovery. Test that reverse-proxy headers cannot trivially bypass limits or incorrectly identify every user as one client.
- Add an explicit HTTPS deployment mode with secure session/CSRF cookies, HTTPS redirect behavior, and strict host/origin settings. Refuse missing/insecure secret configuration in production mode while preserving deliberate local development.
- Trust forwarded protocol/client metadata only within the documented proxy boundary. Configure the gateway to overwrite untrusted forwarded headers; do not expose a bypass route to Gunicorn.
- Stage HSTS conservatively after HTTPS works; do not preload or include unrelated subdomains by default. Verify login, logout and CSRF-protected forms behind the proxy.
- No self-registration or public anonymous music access will be introduced. Password reset email/SSO/MFA are not silently assumed to exist; document any remaining public-deployment security considerations.

### 3. Container deployment

- Add a Compose setup for the app and HTTPS proxy, with persistent app database/cache storage and separate persistent certificate storage, restart policies and bounded logs.
- Keep non-root app execution, one Gunicorn worker and one app replica because job state and locks are process-local. Multiple threads remain available for playback and requests.
- Mount only the selected NAS music directory at `/music`, read-only by default. Document explicitly enabling writes for tag editing, with narrowly scoped NAS ACLs for UID/GID 10001; never privileged mode, host filesystem mounting, or Docker socket access.
- Provide placeholder-only environment configuration for hostname, NAS music path, and a strong secret; exclude private environment files from source/build contexts. Do not place existing private config credentials in new files.
- Keep SQLite on NAS-local storage, not an SMB/NFS client mount. Preserve original data and provide backup/restore and fresh-volume instructions.
- Forward protected audio requests through Django, preserving byte ranges and seeking. Do not create an unauthenticated static alias for music.

### 4. Verification

- Add anonymous/listener/editor/superuser tests for protected routes, unauthorized mutations and template controls. Verify denial happens before filesystem, catalogue, or background-job side effects.
- Retain ordinary-user tests for personal features; grant editor permissions only to tests that exercise editor behavior.
- Test failed-login protection, cooldown/reset behavior, admin login, production configuration failures, secure cookies, proxy scheme handling and CSRF.
- Expand audio tests for authenticated access, allowed-root enforcement, bounded/open-ended/suffix ranges, malformed ranges and missing files. Fix concrete streaming bugs uncovered by those checks without redesigning the player.
- Run focused tests, the full regression suite, Django deployment checks under HTTPS settings, and isolated fresh-database migration/static-asset smoke tests.
- If Docker is available, validate Compose, build the image, and test login/static assets/audio through the gateway without enabling public exposure. Otherwise report this as unverified, not passed.

### 5. NAS setup and network readiness

Update the README with a novice-friendly sequence:

1. Deploy and test privately on the NAS; create owner and listener accounts.
2. Check router access, router WAN addressing versus public addressing, possible CGNAT/double NAT, ISP restrictions and port conflicts with existing NAS services. Do not request credentials or publish the user's addresses.
3. Choose a hostname/domain or suitable supported DNS option and handle dynamic addressing if needed. Purchase nothing automatically.
4. If direct access is possible, arrange DNS and forward only the gateway's required web ports; never expose NAS administration or Gunicorn directly. If not, stop and select a tunnel/gateway appropriate for music streaming.
5. Obtain trusted HTTPS, verify authentication and seeking from mobile data, and check that NAS administration remains inaccessible through the music hostname.
6. Document updates, consistent backups, stopping jobs before restart, account revocation and rollback by removing exposure first.

## Completion boundary

Local completion means reviewed code/configuration, passing available tests, and actionable NAS instructions. It does not mean the NAS is deployed or the website is live. Domain/network selection and real NAS/mobile playback verification remain explicit prerequisites before public launch. Employer policies may still block streaming websites; this setup does not bypass those controls.

## Out of scope

Music transcoding, native mobile apps, Chromecast/DLNA integration, multi-replica scaling, domain purchases, router/DNS changes, and signing up for a tunnel provider.
