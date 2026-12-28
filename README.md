# Checking Projector

A checking-account calculator that projects your future daily balances from your current balance, budget, scheduled income and bills, and unplanned expenses. Unlike a basic budget that summarizes spending, it shows when your checking balance may run short, so you can spot overspending and plan when to move money from savings before you risk an overdraft. Projections use the information you enter; the app does not connect to your bank or move money for you.

## What it does

- Create separate accounts with email and password; each user sees only their own records.
- Set or reset the real checking balance whenever you want. The latest saved balance anchors the forecast from its “as of” date; earlier history remains available.
- Add weekly, every-other-week, or monthly deposits and expenses, with an optional inclusive end date for schedules that eventually stop.
- Edit, pause, resume, and delete recurring schedules, and choose an emoji icon for each item using your device’s emoji keyboard. Deleting a schedule stops future projections, voids its pending overrides, and preserves posted transactions in history.
- Mark a recurring item as variable-amount when each occurrence changes. Add each card once with its typical amount; when a statement arrives, open that date’s projected activity and enter the known amount. It replaces only that occurrence, without creating a new one-time item.
- For recurring items marked variable-amount, the typical amount shown in the schedule and used for future projections becomes the average of its posted actual occurrences. Until an actual is recorded, the amount entered for the schedule is used.
- Add one-off planned or actual income/expenses. Mark a planned expense actual when it posts.
- Edit a posted actual transaction from Upcoming activity or History to correct a mistyped amount.
- Save a known future recurring amount as planned, then mark it actual when it posts. Other occurrences in the schedule remain unchanged.
- See daily projected balances for 90 days, 180 days, or 12 months, with labeled chart axes and a date/balance hover readout. Upcoming activity lists all items through the same date next month. The default warning threshold is $1,000 and can be changed per account.
- Browse saved balance checks and transactions, including canceled planned entries, or export the complete history as CSV.

An entered balance is treated as the actual end-of-day balance for its date. Transactions and recurring items on or before that date are kept in history but do not get applied again to the forecast. Forecasts begin on the next day. Existing financial records are not imported automatically; set your current balance and add the schedules you want to project. On the Overview, click an activity count in the daily balance table to see every item on that date and update an occurrence amount.

## Run with Docker

Build the image and start a persistent container:

```sh
docker build -t checking-projector:latest .
docker run -d --name checking-projector --restart unless-stopped \
  -p 8080:8080 \
  -e CHECKING_DB=/data/checking.db \
  -v checking-projector-data:/data \
  checking-projector:latest
```

Open `http://localhost:8080`. Docker keeps the SQLite database in the named `checking-projector-data` volume. To use another host port, change the left side of `-p` (for example, `-p 8180:8080`).

If the Docker Compose plugin is installed, `docker compose up -d --build` is also supported; it stores data in its `checking-data` volume. For HTTPS behind a TLS-terminating reverse proxy, set `COOKIE_SECURE=1` in the container environment so browsers only send the login cookie over HTTPS. Do not expose the plain-HTTP app directly to an untrusted network.

## Install on k3s

The manifests install into the existing `home-apps` namespace, create a single app replica and a `ReadWriteOnce` persistent volume claim, and route `http://192.168.1.160/` through the cluster’s Traefik ingress. The PVC uses the cluster’s default storage class. This IP-based route is plain HTTP for the trusted home LAN; do not expose it to untrusted networks. If you configure HTTPS ingress instead, set `COOKIE_SECURE=1`.

Build and import the image on the k3s host:

```sh
docker build -t checking-projector:latest .
docker save checking-projector:latest | sudo k3s ctr images import -
kubectl apply -f k8s/deployment.yaml
kubectl apply -f k8s/ingressroute.yaml
kubectl rollout status deployment/checking-projector
```

The included Traefik route serves the app at `http://192.168.1.160/`. For a local-only connection instead, run `kubectl -n home-apps port-forward svc/checking-projector 8080:80` and open `http://localhost:8080`.

The database lives at `/data/checking.db` on the persistent volume. Back up that file/PVC as part of your cluster’s normal backup routine. Keep a single replica: SQLite is intentionally used as a lightweight, durable per-install store and is not shared across multiple app replicas.

## Run tests

```sh
python3 -m unittest discover -s tests -v
```

The app uses only the Python standard library and does not send account data to third-party services.
