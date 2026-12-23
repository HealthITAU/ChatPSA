# Backup and Restore

ChatPSA stores all data in SQLite databases on the `cw-data` Docker volume, mounted at `/data` in all containers:

| File | Contents |
|------|----------|
| `cw_data.db` | Synced records (ConnectWise, CIPP, Duo, Huntress, ThreatLocker), permissions, pins, admin log |
| `app_settings.db` | Application settings and integration credentials |
| `agent_memories.db` | Saved agent memories |
| `conversations.db` | Chat history, usage log, page views |

Back up **every** `.db` file on the volume. The scripts below do this.

> **Volume name:** Docker prefixes the volume with your project folder name — `chatpsa_cw-data` if you cloned to `~/chatpsa`. Check yours with `docker volume ls`.

---

## Automated daily backups

A simple script that creates a rotating daily backup, keeping the last 7 days:

### 1. Create the backup script

```bash
cat > ~/chatpsa/backup.sh << 'SCRIPT'
#!/bin/bash
set -e
cd ~/chatpsa
dow=$(date +%A)
mkdir -p ~/chatpsabackups
# SQLite's backup API takes a consistent copy of each database even while the
# app and sync containers are writing (a plain cp of a live WAL database may
# not). Runs as appuser so it creates no root-owned files on the volume.
docker compose exec -T -u appuser chatpsa python - << 'PY'
import glob, os, shutil, sqlite3
out = "/data/backup"
shutil.rmtree(out, ignore_errors=True)
os.makedirs(out)
for src in sorted(glob.glob("/data/*.db")):
    s = sqlite3.connect(src)
    dst = sqlite3.connect(os.path.join(out, os.path.basename(src)))
    s.backup(dst)
    dst.close()
    s.close()
    print("backed up", os.path.basename(src))
PY
rm -rf ~/chatpsabackups/${dow}
docker cp psa-app:/data/backup ~/chatpsabackups/${dow}
docker compose exec -T -u appuser chatpsa rm -rf /data/backup
echo "$(date) — backup complete: ~/chatpsabackups/${dow}"
SCRIPT
chmod +x ~/chatpsa/backup.sh
```

### 2. Schedule with cron

```bash
crontab -e
```

Add this line to run the backup daily at 2 AM:

```
0 2 * * * ~/chatpsa/backup.sh >> ~/chatpsabackups/backup.log 2>&1
```

### 3. Verify

Run the script manually to confirm it works:

```bash
mkdir -p ~/chatpsabackups
~/chatpsa/backup.sh
ls -lh ~/chatpsabackups/
```

You should see a folder like `Monday/` holding one copy of each database. The day-of-week naming means each day's backup overwrites the same day from the previous week, so you always have the last 7 days without accumulating old files.

The log file at `~/chatpsabackups/backup.log` records each run. If a backup fails, `set -e` stops the script immediately rather than silently continuing.

**Disk space:** The rotating backups keep up to 7 additional copies of the databases. Check their size before enabling automated backups and ensure you have at least 8× that amount free (7 backups + the live copy):

```bash
docker compose exec chatpsa sh -c 'ls -lh /data/*.db'
```

---

> **Security note:** `app_settings.db` contains plaintext credentials (Azure, CIPP, Duo, Huntress, ThreatLocker). Installs upgraded from before settings moved to their own file also keep an older copy in the `app_settings` table of `cw_data.db`. Treat backup files with the same care as your `.env` file — do not commit them to version control or store them on shared/public storage.

## Manual backup

To take a one-off backup at any time, run the backup script above. It writes to `~/chatpsabackups/<weekday>/`, replacing that weekday's previous copy.

---

## Restoring from backup

`docker compose down` removes the containers, so restore through a temporary container attached to the volume (replace `chatpsa_cw-data` with your volume name and `Monday` with the backup you want):

```bash
cd ~/chatpsa
docker compose down
docker run --rm -v chatpsa_cw-data:/data -v ~/chatpsabackups/Monday:/backup:ro alpine \
  sh -c 'rm -f /data/*.db-wal /data/*.db-shm && cp /backup/*.db /data/'
docker compose up -d
```

The app container fixes file ownership on startup and picks up the restored databases — no migration or import step needed.

---

## Resetting the database

To start completely fresh (re-syncs all data from ConnectWise):

```bash
cd ~/chatpsa
docker compose down
docker volume rm chatpsa_cw-data
docker compose up -d
```

This deletes all synced data, conversation history, agent memories, and user permissions. The first user to sign in will become admin again.

---

## See also

- [Maintenance Guide](maintenance.md) — updating, rollbacks, and container management
- [Administration Guide](administration.md) — managin