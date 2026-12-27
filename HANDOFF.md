# Checking Projector Handoff

## Project

Checking Projector is a multi-user web app for forecasting daily checking balances. It supports recurring and one-time activity, variable recurring amounts for changing statement balances, actual balance snapshots, transaction history, CSV export, and a configurable low-balance warning (default $1,000). A balance snapshot is the actual end-of-day balance; projections start the following day. Existing spreadsheet data is not imported.

## Code map

- `app.py` — standard-library Python HTTP server, SQLite schema/migrations, authentication, API, recurring occurrence generation, and projections.
- `static/index.html`, `static/styles.css`, `static/app.js` — single-page interface. Global UI scaling is 120%; chart tooltip text is 16.5px (50% larger than its former 11px size).
- `tests/test_projection.py` — backend unit tests for projection, statement overrides, recurring schedules, history, and schema migrations.
- `Dockerfile`, `compose.yaml` — container and local Compose setup.
- `k8s/` — deployment, persistent claim, service, and Traefik route for the existing cluster.
- `README.md` — user-facing feature and installation instructions.

## Development and checks

The app uses only Python's standard library. Run tests from the repository root:

```sh
python3 -m unittest discover -s tests -v
```

There is no Node.js build step; the frontend is plain JavaScript, CSS, and HTML.

## Current deployment

- Repository: `/opt/checking-projector`, branch `main`.
- App URL: `http://192.168.1.160/` on the trusted home LAN.
- Cluster: k3s, ARM64 node `raspi-1`, namespace `home-apps`.
- Deployment: `checking-projector`, one replica, image `checking-projector:latest` with `imagePullPolicy: Never`.
- Persistent data: `/data/checking.db` on PVC `checking-projector-data` (1 GiB). The PVC was Bound at last verification.

For an app-code change, rebuild and import the image on the k3s host, then restart and verify the rollout:

```sh
docker build --platform linux/arm64 -t checking-projector:latest .
docker save checking-projector:latest | sudo k3s ctr images import -
kubectl -n home-apps rollout restart deployment/checking-projector
kubectl -n home-apps rollout status deployment/checking-projector
kubectl -n home-apps get pvc checking-projector-data
```

Keep one replica: SQLite is stored on a `ReadWriteOnce` volume and is not shared across replicas. Back up the database/PVC. Do not delete or recreate the PVC when updating the app. The current ingress uses plain HTTP; do not expose it to untrusted networks. If switching to HTTPS, set `COOKIE_SECURE=1`.

## Product constraints

- Users' schedules and records are isolated by account.
- Recurring schedules can have an optional inclusive end date; recurring forecasts and planned occurrence overrides stop after it.
- Updating the actual balance re-anchors the forecast but retains prior history.
- Posted actual transactions can be corrected from Upcoming activity or History; their status remains actual.
- A known statement amount overrides only its matching recurring occurrence.
- Recurring schedule deletion stops future projections while preserving posted history.
- Workbook data is not preloaded; users enter their starting balance and schedules themselves.
