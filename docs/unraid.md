# Crossfade on Unraid

Flow: **GitHub release (or push to `main` for `:testing`) → GitHub Actions builds the image → Unraid pulls it → updates run automatically at night.**

```
GitHub release v0.2.0 published
        │
        ▼
GitHub Actions: tests & image checks ─► ghcr.io/tg099/crossfade:0.2.0, :0.2, :latest, :testing
        │
        ▼
Unraid (CA Auto Update, 04:00): new :latest? ─► restart container
        │
        ▼
Crossfade starts: database backup ─► migrations ─► running
```

## 1. Create the container

1. **Apps** tab → search for **Crossfade** → **Install**.

   Not in the Apps tab yet? *Settings → Docker* (Advanced View) → *Template repositories* → add
   `https://github.com/tg099/unraid-templates` → *Apply*, then *Docker → Add Container → Template: Crossfade*.
2. Fill in:
   - **Public URL**: `https://crossfade.yourdomain.com`, the address of your reverse proxy (step 2). Leave it empty
     while you only use `http://<server-IP>:8765` on your LAN.
   - **Secret key**: leave it empty and Crossfade creates one in its data folder (`secret.key`). Or generate your
     own once and keep it safe, e.g. in your password manager:
     ```sh
     openssl rand -base64 48
     ```
     Either way, **never change it** afterwards: the stored logins can only be read with it.
3. **Apply.** Data then lives in `/mnt/user/appdata/crossfade` (included in the Appdata Backup plugin).
4. Open the WebUI and create the admin account.

The template lives in [tg099/unraid-templates](https://github.com/tg099/unraid-templates); Unraid updates it
from there.

## 2. Nginx Proxy Manager

*Hosts → Proxy Hosts → Add Proxy Host*

| Field | Value |
|---|---|
| Domain Names | `crossfade.yourdomain.com` |
| Scheme / Forward Hostname / Port | `http` / IP of your Unraid server / `8765` |
| Block Common Exploits | on |
| Websockets Support | not needed |
| SSL | request a Let's Encrypt certificate, **Force SSL**, **HTTP/2**, **HSTS** on |

That's all: Crossfade marks its live progress (server-sent events) with `X-Accel-Buffering: no` itself, and Nginx
respects that. If NPM and Crossfade share a custom Docker network, you can use `Crossfade` as the hostname instead
of the IP.

Services that sign in through a redirect need your public URL in their redirect URI, e.g.
`https://crossfade.yourdomain.com/api/services/<service>/callback`. Which services need this and how to set them up:
[Setting up the services](../README.md#setting-up-the-services).

## 3. Automatic updates

Plugin **CA Auto Update Applications** (from Community Apps) → *Docker Auto Update Settings*:

- *Update Check Frequency*: daily, e.g. 04:00
- *Crossfade*: **Auto Update** on
- *Send notification*: on (so you see when a new version was installed)

Unraid then pulls `:latest` every night after a new release and restarts the container.
Syncs that are running at that moment are aborted and cleanly retried at the next interval.

**Prefer to decide yourself?** Use a fixed version in the template instead of `:latest`, e.g. `:0.2`
(only gets bug-fix releases 0.2.x), or leave Auto Update off for Crossfade and click "Update" in the Docker tab
when you want.

**Want to test new versions early?** Use `:testing` instead of `:latest`. It updates automatically on every
push to `main` as well as on pre-releases (`X.Y.Z-rc.N`) and stable releases, so it never lags behind `:latest`.

## 4. Backups and rolling back

- On **every start**, Crossfade writes a consistent copy of the database to
  `/mnt/user/appdata/crossfade/backups/` (the last 10, schema version in the file name).
- **Back to an older version:** edit the container → set *Repository* to the old version
  (e.g. `ghcr.io/tg099/crossfade:0.1.3`) → *Apply*. If the new version changed the database schema
  (`schemaN` in the file name went up), stop the container first and copy the matching backup back:
  ```sh
  cd /mnt/user/appdata/crossfade
  cp backups/crossfade-<timestamp>-schema<old>.sqlite3 crossfade.sqlite3
  rm -f crossfade.sqlite3-wal crossfade.sqlite3-shm
  ```
