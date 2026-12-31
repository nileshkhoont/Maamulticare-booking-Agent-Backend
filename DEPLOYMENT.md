# VPS Deployment Guide — AI Calling Agent Backend

This guide deploys the **AI Calling Agent Backend** (FastAPI + MongoDB/Beanie + Celery) on a
Linux VPS running **Ubuntu 22.04 LTS / 24.04 LTS**, using the project's own `Dockerfile` and
`docker-compose.prod.yml` — not a hand-rolled process setup — so what you run in production is
exactly what's already defined and version-controlled in this repo.

MongoDB itself is **self-hosted on this same VPS** (as a Docker container, with authentication
enabled — not MongoDB Atlas or any other managed service), so this guide covers creating and
initializing that database end-to-end, not just pointing the app at an existing one. The app also
delegates all actual calling to the hosted **Edesy AI Voice Agent** platform, which calls back
into this backend over the public internet (`agent_tools` + webhooks). That last part means:
**this app cannot run usefully behind `localhost` or a NAT-only address in production** — Edesy's
servers must be able to reach it, so you need a real public IP/domain and (strongly recommended)
HTTPS.

---

## 1. Prerequisites

Before starting, have these ready:
* A VPS (Ubuntu 22.04/24.04) with a public IP.
* A domain name pointed at that IP (an A record), if you want HTTPS via Let's Encrypt — recommended,
  not strictly required (Edesy will accept a plain HTTP `PUBLIC_BASE_URL`, but HTTPS is safer and
  some platforms increasingly require it).
* Your Edesy account's API key, webhook secret, and agent id (once the agent exists — see Step 8).

Nothing MongoDB-specific needed up front — credentials for it are generated as part of this guide
(Step 3.5), not something you need to already have.

---

## 2. Server Hardware Recommendations

This app itself is lighter than a browser-automation service (no Chromium, no Playwright) — an
async I/O-bound API plus a couple of Celery workers polling a queue. Running MongoDB on the same
box is the more significant resource cost here, so size for that rather than the app:
* **Recommended RAM**: **2 GB minimum**, **4 GB comfortable** — MongoDB alone reasonably wants
  ~1 GB to itself even for a small dataset (it grows its cache to use available memory), on top of
  the API container, 1–2 Celery worker processes, Celery beat, and Redis all sharing the same box.
  On a 1 GB box, expect to lean on swap constantly rather than occasionally.
* **Swap Space**: Add a swap file regardless of RAM tier — **2 GB minimum**, more if you're on the
  smaller end. Same reasoning as any small VPS, but with MongoDB in the mix the OOM killer taking
  out the database container mid-write is a worse failure mode than it killing a stateless API
  container that just restarts clean.
* **Disk**: This now matters in a way it didn't with Atlas — actual database files live in the
  `mongo_data` Docker volume on this box and grow over time with real appointment/call data.
  20–30 GB is a reasonable starting point for a single-clinic deployment; keep an eye on
  `df -h` as the dataset grows, and see the backup section (Step 3.5) for keeping data safe
  independent of this box's own disk.

---

## 3. Step-by-Step Deployment

### Step 3.1: Update System Packages
SSH into your VPS and run:
```bash
sudo apt update && sudo apt upgrade -y
```

### Step 3.2: Install Docker and Docker Compose
The app, Celery worker, and Celery beat all run as containers built from this repo's own
`Dockerfile` — install Docker Engine and the Compose plugin:
```bash
sudo apt install -y ca-certificates curl gnupg
sudo install -m 0755 -d /etc/apt/keyrings
curl -fsSL https://download.docker.com/linux/ubuntu/gpg | sudo gpg --dearmor -o /etc/apt/keyrings/docker.gpg
sudo chmod a+r /etc/apt/keyrings/docker.gpg

echo \
  "deb [arch=$(dpkg --print-architecture) signed-by=/etc/apt/keyrings/docker.gpg] https://download.docker.com/linux/ubuntu \
  $(. /etc/os-release && echo "$VERSION_CODENAME") stable" | \
  sudo tee /etc/apt/sources.list.d/docker.list > /dev/null

sudo apt update
sudo apt install -y docker-ce docker-ce-cli containerd.io docker-compose-plugin

# Run docker without sudo (log out/in once after this for it to take effect)
sudo usermod -aG docker $USER

# So Docker (and this app) survives a VPS reboot
sudo systemctl enable docker
```

Install Nginx too, for the reverse proxy set up later:
```bash
sudo apt install -y nginx
```

### Step 3.3: Clone the Repository
```bash
sudo mkdir -p /var/www/maa-multicare-hospital/backend
sudo chown -R $USER:$USER /var/www/maa-multicare-hospital/backend
git clone https://github.com/nileshkhoont/Maamulticare-booking-Agent-Backend.git /var/www/maa-multicare-hospital/backend
cd /var/www/maa-multicare-hospital/backend
```

### Step 3.4: Configure Environment Variables
Copy the example file and fill in real, production values:
```bash
cp .env.example .env
nano .env
```

Set these deliberately (don't just leave the `.env.example` defaults):

| Variable | Production value |
|---|---|
| `ENVIRONMENT` | `production` — this is not cosmetic: it turns off a permissive CORS rule meant only for local-network dev testing, and switches logs from pretty-console to structured JSON. |
| `PORT` | `5000` (matches the Dockerfile; only change both together) |
| `CORS_ORIGINS` | The real admin-frontend origin(s), e.g. `["https://your-frontend-domain.com"]` — **not** `localhost` |
| `PUBLIC_BASE_URL` | Your real public URL, e.g. `https://api.yourdomain.com` — this is what gets registered with Edesy in Step 8; `localhost`/a private IP will not work |
| `MONGODB_URI`, `MONGO_INITDB_ROOT_USERNAME`, `MONGO_INITDB_ROOT_PASSWORD` | Leave blank for now — **Step 3.5 walks through generating and setting these correctly**, in the right order (the database needs to exist and have its app user created before `MONGODB_URI` can point at it). |
| `JWT_SECRET_KEY` | A long random string — generate one, don't hand-type it: `openssl rand -hex 32` |
| `AGENT_TOOL_SECRET` | Same — `openssl rand -hex 32` — this is the shared secret Edesy sends back on every tool call |
| `EDESY_API_KEY`, `EDESY_WEBHOOK_SECRET`, `EDESY_AGENT_ID` | From your Edesy dashboard (Step 8 if the agent doesn't exist yet) |
| `REDIS_URL`, `CELERY_BROKER_URL`, `CELERY_RESULT_BACKEND` | Leave as the `.env.example` defaults (`redis://127.0.0.1:6379/...`) — **do not** change the host part; see the important note in Step 3.6 about why these values are misleading once containers are involved, and how the run command in this guide handles it correctly regardless of what's written in `.env`. |

**Never commit `.env`** — confirm `.gitignore` already excludes it (it does, in this repo) before doing anything else.

### Step 3.5: Create and Initialize MongoDB on This VPS

This section is the full path from "no database exists yet" to a working, authenticated
`MONGODB_URI` in `.env` — do it in this order; each part depends on the one before it.

#### 3.5.1 — Generate root credentials and start the database container
The official Mongo image bootstraps a root/admin account automatically the first time it starts
against an empty data volume, from two environment variables. Generate a real password and put
both in `.env` now:
```bash
openssl rand -hex 10          # -> username, e.g. use as-is or prefix "root_"
openssl rand -hex 20          # -> password
```
Edit `.env` and fill in:
```ini
MONGO_INITDB_ROOT_USERNAME=<paste generated username>
MONGO_INITDB_ROOT_PASSWORD=<paste generated password>
```
Now start **only** the database container (nothing else needs to be up yet):
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build mongo
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps mongo   # should show "Up"
```

#### 3.5.2 — Create the app's own database user (not root)
The running API should never authenticate as the root/admin account — create a dedicated user
scoped to only the `ai_calling_agent` database — `readWrite` for normal data access, plus
`dbAdmin` (also scoped to just this one database, not global) because the app runs
`collMod`-based JSON schema validators against several collections on every startup
(`src/app/db/init_db.py`), which `readWrite` alone doesn't cover — without `dbAdmin` too, the API
container connects fine but then crash-loops on startup with `OperationFailure: not authorized...
collMod`. Generate its password too:
```bash
openssl rand -hex 20          # -> app user's password
```
Then create the user, authenticating as root to do so (replace both placeholder passwords with
your real generated values — the root password you just set, and the new app-user password you
just generated):
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec mongo mongosh \
  -u "<MONGO_INITDB_ROOT_USERNAME value>" -p "<MONGO_INITDB_ROOT_PASSWORD value>" \
  --authenticationDatabase admin --eval '
    db = db.getSiblingDB("ai_calling_agent");
    db.createUser({
      user: "ai_calling_agent_app",
      pwd: "<app-user password you just generated>",
      roles: [
        { role: "readWrite", db: "ai_calling_agent" },
        { role: "dbAdmin", db: "ai_calling_agent" }
      ]
    });
  '
```
A `{ ok: 1 }`-shaped response means it worked. This only needs to run once — re-running it against
a user that already exists will error (harmlessly) rather than duplicate anything.

#### 3.5.3 — Point the app at it
Edit `.env` one more time and set the real connection string, using the **app user**, not root:
```ini
MONGODB_URI=mongodb://ai_calling_agent_app:<app-user password>@mongo:27017/ai_calling_agent?authSource=ai_calling_agent
```
Two details that are easy to get wrong here:
- The host is `mongo` (the Docker Compose service name), **not** `127.0.0.1` or `localhost` —
  same reasoning as `REDIS_URL` in Step 3.6: `127.0.0.1` inside a container means "this
  container," so the API would try to connect to Mongo *inside its own container* and fail.
- `authSource=ai_calling_agent` (not `admin`) — this user was created *in* that database, not in
  `admin`, so authenticating against the wrong source database will fail even with the right
  password.
- If your generated password happens to contain `@`, `:`, `/`, or `%`, it must be percent-encoded
  in the URI (this is a real, common gotcha with real Mongo/Atlas connection strings) — the
  `openssl rand -hex ...` commands above produce plain hex, so this never comes up if you used
  them as given.

#### 3.5.4 — Verify it actually works end to end
Don't just trust it — confirm the API can really reach the database before moving on:
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build api
sleep 3
curl http://127.0.0.1:5000/health
```
If this hangs or errors, check `docker compose -f docker-compose.yml -f docker-compose.prod.yml logs api`
for a Mongo authentication/connection error before continuing to Step 3.6 — every later step
assumes this actually works.

#### 3.5.5 — Set Up Automatic Daily Backups
This repo includes `scripts/backup_mongo.sh` — a ready-to-use backup script, not a one-off
command — that dumps `ai_calling_agent` to a timestamped, gzipped file outside the container,
prunes anything older than 14 days, and logs each run. Run it via cron so it happens automatically
every day without you needing to remember.

**Set it up:**
```bash
chmod +x /var/www/maa-multicare-hospital/backend/scripts/backup_mongo.sh

# Run it once by hand first, to confirm it actually works before trusting cron with it
/var/www/maa-multicare-hospital/backend/scripts/backup_mongo.sh
cat /var/backups/booking-agent-mongo/backup.log     # should show one "OK" line
ls -lh /var/backups/booking-agent-mongo/             # should show one .gz file with a real size
```

**Schedule it** (daily at 3 AM):
```bash
crontab -e
# add this line:
0 3 * * * /var/www/maa-multicare-hospital/backend/scripts/backup_mongo.sh
```
The script writes its own log (`/var/backups/booking-agent-mongo/backup.log`), so you don't need
to redirect cron's output separately — check that file periodically (or `tail -f` it right after
3 AM once) to confirm it's actually still running days/weeks later, not just on the day you set it
up.

**One real limitation to know about:** this writes backups to this same VPS's own disk. That
protects you from *data corruption* or *"someone ran the wrong command against the database"* —
it does **not** protect you from *this VPS dying entirely* (disk failure, provider issue, account
lock), since the backups would go down with it. For that, periodically copy the backup directory
off this box — `scp` it to your laptop, or push it to S3/Backblaze/etc. — how often depends on how
much data loss you could tolerate; this is a real gap in a local-only backup setup, not a
hypothetical one, so treat it as a genuine next step rather than a someday-maybe.

**Restoring from a backup** (so you know this actually works before you ever need it for real —
an untested backup is not a real backup):
```bash
# Copy the .gz file into the mongo container first
docker compose -f docker-compose.yml -f docker-compose.prod.yml cp \
  /var/backups/booking-agent-mongo/ai_calling_agent-2026-09-29_030000.gz mongo:/tmp/restore.gz

# Restore it (--drop replaces the existing ai_calling_agent database with the backup's contents —
# omit --drop to merge instead, which is rarely what you actually want for a full restore)
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec mongo \
  mongorestore --username "<root username>" --password "<root password>" --authenticationDatabase admin \
  --gzip --archive=/tmp/restore.gz --drop
```

### Step 3.6: Start Everything Together
This repo has **two** Compose files that are meant to be combined, not run separately:
- `docker-compose.yml` — defines the `mongo` and `redis` containers (both already running from
  Step 3.5), with `api`/`celery_worker`/`celery_beat`/`flower` already wired to point at them by
  Docker network name.
- `docker-compose.prod.yml` — layers production settings on top: `restart: unless-stopped`,
  the built image tag, and worker concurrency.

**Important correctness note, so this doesn't bite you silently:** `.env`'s `REDIS_URL=redis://127.0.0.1:6379/0`
is correct for running the app directly on your laptop, but **wrong once the app runs inside a
Docker container** — `127.0.0.1` inside a container means "this container," not "the host" or
"the other container," so Redis would appear unreachable. The base `docker-compose.yml` file
already fixes this correctly (it overrides `REDIS_URL`/`CELERY_BROKER_URL`/`CELERY_RESULT_BACKEND`
to `redis://redis:6379/...`, the Redis container's service name, for exactly this reason) — which
is why the command below combines **both** files rather than running `docker-compose.prod.yml`
alone. Running only the prod file would start the API and workers with no working Redis
connection, and outbound calls would silently never get dispatched. (MongoDB doesn't have the same
implicit-`.env`-default trap — Step 3.5 already had you write the correct `mongo`-hostname URI
directly into `.env`, so there's no separate override needed for it here.)

Build and start everything (`mongo` and `api` are already up from Step 3.5 — re-listing them here
is harmless/idempotent, and keeps this one command the complete, correct set to run after a reboot
or update):
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build mongo redis api celery_worker celery_beat
```

Check everything actually started:
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml ps
```
All five should show `Up` (or `running`). If `api` is restarting in a loop, jump to
[Section 8](#8-monitoring-and-troubleshooting) before continuing.

`docker-compose.prod.yml` intentionally runs a single `api` container, not multiple — a published
host port (`API_HOST_PORT`) can only ever be bound by one container at a time, so a second
instance trying to bind the same port fails outright with "port is already allocated" rather than
load-balancing or queuing. (An earlier version of this file had a `deploy: replicas: 2` line,
under the assumption that plain `docker compose up` — not Docker Swarm — would silently ignore it;
that assumption turned out to be wrong on at least some Compose versions, which do honor it outside
Swarm and will genuinely try to start a second container, then fail exactly as described above.
It's been removed rather than left in as a footgun.) A single FastAPI/Uvicorn process handles
significant concurrent load fine given this app's async I/O — real horizontal scaling would need
either Docker Swarm/Kubernetes, or removing the fixed host port and load-balancing across instances
at the Nginx layer, both beyond this guide's scope.

### Step 3.7: Run First-Time Setup Scripts
These only need to run once, before the app is used for real (they create MongoDB indexes, seed
placeholder business hours, and create your first admin login). Run them **inside** the `api`
container so they use the exact same code/dependencies/network path as the running app:
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec api python scripts/create_indexes.py
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec api python scripts/seed_business_config.py
docker compose -f docker-compose.yml -f docker-compose.prod.yml exec api python scripts/seed_admin.py --email you@yourdomain.com --password "a-real-password-not-this-one"
```
`seed_business_config.py` seeds **placeholder** hours — log in afterward and correct them for the
real clinic/business before relying on `check_slot_availability`/`list_available_slots` for real
bookings.

---

## 4. Nginx Reverse Proxy

Nginx sits on port 80/443 (public) and forwards to the API container on `127.0.0.1:5000` — or
whatever you set `API_HOST_PORT` to in `.env` ([Section 10](#10-deploying-additional-hospitals-on-the-same-vps)
covers this for a second hospital sharing this VPS; for this first/only one, `5000`, the default,
is correct as written below).

1. Create the site config:
   ```bash
   sudo nano /etc/nginx/sites-available/maa-multicare-hospital
   ```

2. Paste, replacing `api.yourdomain.com`:
   ```nginx
   server {
       listen 80;
       server_name api.yourdomain.com;

       client_max_body_size 5M;

       location / {
           proxy_pass http://127.0.0.1:5000;
           proxy_set_header Host $host;
           proxy_set_header X-Real-IP $remote_addr;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_set_header X-Forwarded-Proto $scheme;

           # Edesy's webhook/tool calls are plain request/response, not long-lived streams — a
           # slightly generous timeout here is just cheap insurance against a slow moment
           # anywhere in the chain, not a workaround for anything specific.
           proxy_read_timeout 30s;
       }
   }
   ```

3. Enable it and reload:
   ```bash
   sudo ln -s /etc/nginx/sites-available/maa-multicare-hospital /etc/nginx/sites-enabled/
   sudo rm -f /etc/nginx/sites-enabled/default
   sudo nginx -t
   sudo systemctl restart nginx
   ```

---

## 5. Firewall

```bash
sudo ufw allow OpenSSH
sudo ufw allow 'Nginx Full'
sudo ufw enable
```

**Deliberately do not** add a rule for port `5000` (the API), `27017` (MongoDB), `6379` (Redis),
or `5555` (Flower, if you're running it) — none of these should ever be reachable directly from
the public internet. Nginx is the only intended public entry point.

You'll notice these four aren't even published to every interface in the first place — each one's
`ports:` entry in `docker-compose.yml`/`docker-compose.prod.yml` is written as
`"127.0.0.1:<port>:<port>"`, not a bare `"<port>:<port>"`. That's deliberate, and not redundant
with the firewall rules above: Docker manages its own `iptables` rules for published ports, and on
some Ubuntu/`ufw` setups those Docker-inserted rules take effect *before* `ufw`'s own rules ever
get evaluated — meaning a bare `"27017:27017"` can end up reachable from the public internet even
with `ufw` fully enabled and never told to allow it. Binding to `127.0.0.1` avoids that failure
mode entirely, at the Docker level, rather than depending on `ufw` alone to catch it. MongoDB with
no exposed port is safe by default either way, but it's now safe for two independent reasons
instead of one.

---

## 6. SSL (HTTPS) with Let's Encrypt

```bash
sudo apt install -y certbot python3-certbot-nginx
sudo certbot --nginx -d api.yourdomain.com
```
Follow the prompts (Certbot rewrites the Nginx config to redirect HTTP → HTTPS and auto-renews).
After this, your `PUBLIC_BASE_URL` in `.env` should be the `https://` version — if you filled it
in before getting the certificate, update `.env` now and restart the `api` container:
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml restart api
```

---

## 7. Wiring Up Edesy

The agent itself, its prompt, and its voice settings are all configured in the Edesy dashboard,
not in this codebase — but Edesy needs to know where *this backend* lives:

1. Confirm `PUBLIC_BASE_URL` in `.env` is the real `https://api.yourdomain.com` (Step 6).
2. In the Edesy dashboard, register each of the 5 endpoints in
   `src/app/api/v1/endpoints/agent_tools.py` as a Custom Function:
   `POST {PUBLIC_BASE_URL}/api/v1/agent-tools/<name>`, with header
   `X-Tool-Secret: <your AGENT_TOOL_SECRET>`.
3. Copy the agent's id from the dashboard into `EDESY_AGENT_ID` in `.env`.
4. Configure a **signed webhook subscription** (not the one-off `callbackUrl` field) pointing at
   `POST {PUBLIC_BASE_URL}/api/v1/webhooks/edesy`, using `EDESY_WEBHOOK_SECRET`.
5. If you changed `.env` in this step, restart: `docker compose -f docker-compose.yml -f docker-compose.prod.yml restart api`.

None of the outbound calling / inbound webhook flow works until this step is done — the API can
be perfectly healthy and this part still silently non-functional if `PUBLIC_BASE_URL` or the
secrets are wrong, so verify with a real test call afterward, not just `/health`.

---

## 8. Monitoring and Troubleshooting

**Verify the API is actually up:**
```bash
curl http://127.0.0.1:5000/health
# or, once DNS + SSL are live:
curl https://api.yourdomain.com/health
```

**View logs** (add `-f` to follow live, drop it to just dump recent history):
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f api
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f celery_worker
docker compose -f docker-compose.yml -f docker-compose.prod.yml logs -f celery_beat
```

**Nginx logs:**
```bash
sudo tail -f /var/log/nginx/access.log
sudo tail -f /var/log/nginx/error.log
```

**Restart a single service** (e.g. after an `.env` change):
```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml restart api
```

**Optional: Flower queue dashboard** — `docker-compose.yml` also defines a `flower` service
(the Celery queue dashboard, port 5555). It has **no built-in authentication**, so if you add it
in production (`... up -d --build mongo redis api celery_worker celery_beat flower`), do not expose
port 5555 publicly — access it only via SSH port-forwarding (`ssh -L 5555:localhost:5555 you@vps`)
rather than opening it in `ufw` or proxying it through Nginx.

---

## 9. Deploying an Update

```bash
cd /var/www/maa-multicare-hospital/backend
git pull
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d --build mongo redis api celery_worker celery_beat
```
`--build` rebuilds the image from the latest code before restarting; containers with unchanged
config (like `mongo` and `redis`) are left running untouched rather than restarted unnecessarily —
your data is not affected by this command.

---

## 10. Deploying Additional Hospitals on the Same VPS

Everything in this guide works for running more than one hospital's backend on one VPS — a
completely separate deployment per hospital, each with its own directory, its own database, its
own secrets, its own domain — as long as a handful of values are made unique per deployment.
Nothing below requires re-reading the whole guide; it's the same steps as Sections 3–9, with these
specific differences called out.

**1. A new directory, cloned from that hospital's own repo.** Each hospital has its own separate
Git repository (not the same `Bokking-Agent-Backend` repo reused) — repeat Step 3.3 with *that*
hospital's repo URL, into a *different* path:
```bash
sudo mkdir -p /var/www/<new-hospital-slug>/backend
sudo chown -R $USER:$USER /var/www/<new-hospital-slug>/backend
git clone <this hospital's own repo URL> /var/www/<new-hospital-slug>/backend
cd /var/www/<new-hospital-slug>/backend
```
Everything from here on (steps 2–5 below) applies the same way regardless of which repo it came
from — the isolation mechanism (`COMPOSE_PROJECT_NAME`, the `*_HOST_PORT` variables) lives in
`docker-compose.yml`/`docker-compose.prod.yml`, so if a hospital's repo is a genuinely independent
copy of this codebase rather than a fork that stays in sync, make sure those two files carry the
same `${VAR:-default}` pattern this repo now uses — otherwise that hospital's containers won't
know how to avoid colliding with another one already running on this VPS.

**2. A fresh `.env` — never copy one deployment's `.env` into another.** Every secret
(`JWT_SECRET_KEY`, `AGENT_TOOL_SECRET`, `MONGO_INITDB_ROOT_USERNAME`/`PASSWORD`, the Mongo app
user's password) should be freshly generated per hospital, same as Step 3.4 — two hospitals
sharing a JWT signing secret, for instance, would mean a valid login token for one hospital's
admin panel also works against the other's. In addition to a fresh `.env`, set these to values
**not already used by another deployment on this same VPS**:

| Variable | What to set it to |
|---|---|
| `COMPOSE_PROJECT_NAME` | A short, unique slug for this hospital, e.g. `maa-multicare-hospital` — this is the one variable that keeps this deployment's containers, Docker network, named volume, and built image tag completely separate from any other deployment's, even though the `docker-compose.yml` file itself is identical across all of them. |
| `API_HOST_PORT` | Unique per deployment — e.g. `5000` for the first hospital, `5001` for the second, `5002` for the third. Reused across deployments = the second one's containers fail to start with a "port already in use" error. |
| `MONGO_HOST_PORT`, `REDIS_HOST_PORT`, `FLOWER_HOST_PORT` | Same idea — e.g. `27018`/`6380`/`5556` for a second deployment. These are only reachable from `127.0.0.1` anyway (Section 5), so the actual numbers don't matter beyond "not already taken" — check what's in use with `docker compose -f docker-compose.yml -f docker-compose.prod.yml ps` across each existing deployment's directory if unsure. |
| `MONGODB_DB_NAME` | This hospital's own database name, e.g. `maa_multicare_hospital` — each deployment already gets its own fully separate Mongo *container*, so this isn't strictly required for isolation, but it keeps `mongodump` output, backup filenames, and `mongosh` sessions unambiguous about whose data you're looking at. |
| `PUBLIC_BASE_URL` | This hospital's own subdomain, e.g. `https://api-maa-multicare.yourdomain.com` — this is also what you'll register with *this hospital's own, separate* Edesy agent in Step 7. |

**3. Run Step 3.5 again, fresh, for this deployment.** A new `mongo` container means a genuinely
empty database — go through 3.5.1–3.5.4 again in this new directory (generate new root creds,
start `mongo`, create a new app user scoped to *this* `MONGODB_DB_NAME`, verify `/health`). Nothing
carries over from the first hospital's database, by design.

**4. A separate Nginx site, on its own subdomain, pointing at this deployment's `API_HOST_PORT`.**
Repeat Section 4 with a different filename and a different `server_name`:
```nginx
server {
    listen 80;
    server_name api-<new-hospital-slug>.yourdomain.com;
    client_max_body_size 5M;
    location / {
        proxy_pass http://127.0.0.1:<this deployment's API_HOST_PORT>;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_read_timeout 30s;
    }
}
```
Then repeat Step 6 (`certbot --nginx -d api-<new-hospital-slug>.yourdomain.com`) for its own SSL
certificate.

**5. Backups need no extra setup.** `scripts/backup_mongo.sh` (Step 3.5.5) is portable by
design — it reads its own project directory, database name, and backup destination from wherever
it's actually running, so simply adding a second `crontab` line pointing at this new deployment's
own copy of the script is enough; the two deployments' backups automatically land in separate
directories (derived from each one's own `MONGODB_DB_NAME`) and never mix:
```bash
crontab -e
# add a second line, alongside the first hospital's:
0 3 * * * /var/www/<new-hospital-slug>/backend/scripts/backup_mongo.sh
```

**6. Everything else — firewall (Section 5), Docker/Nginx install (Step 3.2, already done once
for the VPS as a whole), monitoring (Section 8) — applies per-VPS, not per-hospital, and doesn't
need repeating.**

If a change touched `scripts/` in a way that needs re-running (a new migration/backfill script),
run it the same way as Step 3.7, `exec`'d into the freshly-updated `api` container.
